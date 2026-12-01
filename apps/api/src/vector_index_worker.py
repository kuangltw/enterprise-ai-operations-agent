"""單租戶向量索引 Worker 編排器：串接 0019 領用、0020 階段許可／區塊讀取／清單／對帳與 Qdrant 寫入。"""

from contextlib import nullcontext
from dataclasses import dataclass
from datetime import datetime, timezone
import logging
import time
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import DBAPIError, InterfaceError, OperationalError

from .embedding_provider import EmbeddingProvider, ModelSpec
from .document_index_broker import StageStartupExpired
from .index_systemd_embedding import (
    EmbeddingCleanupUnconfirmed,
    SystemdEmbeddingDeployment,
    systemd_embedding_launcher,
)
from .qdrant_vector_store import QdrantVectorStore, QdrantWriteUnknownError
from .vector_embedding_runner import FencedEmbeddingRunner, MAX_BATCH_CHUNKS
from .vector_manifest import Chunk, build_manifest


@dataclass(frozen=True)
class VectorJobResult:
    """單次向量工作執行結果。"""

    job_id: UUID
    build_id: UUID
    status: str
    head_version: int | None
    manifest_hash: str | None


def _assert_safe_engine(db_engine: Engine) -> None:
    """驗證 SQLAlchemy Engine 已停用 SQL 參數與查詢日誌，防止 Chunk 明文外洩。"""
    if getattr(db_engine, "echo", False):
        raise ValueError("vector worker db_engine must have echo=False")
    if not getattr(db_engine, "hide_parameters", False):
        raise ValueError("vector worker db_engine must set hide_parameters=True")
    if (
        logging.getLogger("sqlalchemy.engine").getEffectiveLevel() <= logging.DEBUG
        or logging.getLogger("sqlalchemy.engine.Engine").getEffectiveLevel() <= logging.DEBUG
        or db_engine.logger.isEnabledFor(logging.DEBUG)
    ):
        raise ValueError("sqlalchemy.engine logger must not be DEBUG for vector worker")


class VectorIndexWorker:
    """以受控單租戶 DB 連線執行完整向量索引流程（不碰觸文件發布欄位）。"""

    def __init__(
        self,
        *,
        db_engine: Engine,
        qdrant_store: QdrantVectorStore,
        provider: EmbeddingProvider | None = None,
        runner: FencedEmbeddingRunner | None = None,
        systemd_deployment: SystemdEmbeddingDeployment | None = None,
        model_spec: ModelSpec | None = None,
        parser_version: str = "pypdf-1",
        chunker_version: str = "chunker-1",
        embed_batch_size: int = 8,
    ) -> None:
        _assert_safe_engine(db_engine)
        if not 1 <= embed_batch_size <= MAX_BATCH_CHUNKS:
            raise ValueError("invalid embed_batch_size")
        if systemd_deployment is None and (provider is None or runner is None):
            raise ValueError("provider and runner are required when systemd_deployment is not set")
        resolved_spec = provider.spec if provider is not None else model_spec
        if resolved_spec is None:
            raise ValueError("model_spec or provider is required")
        if model_spec is not None and provider is not None and model_spec.spec_hash != provider.spec.spec_hash:
            raise ValueError("model_spec does not match provider.spec")
        if (
            qdrant_store.config.model_spec_hash != resolved_spec.spec_hash
            or qdrant_store.config.dimensions != resolved_spec.dimensions
        ):
            raise ValueError("qdrant_store config does not match model_spec")
        self.db_engine = db_engine
        self.qdrant_store = qdrant_store
        self.provider = provider
        self.runner = runner
        self.systemd_deployment = systemd_deployment
        self.model_spec = resolved_spec
        self.parser_version = parser_version
        self.chunker_version = chunker_version
        self.embed_batch_size = embed_batch_size

    def _cancel_lease_best_effort(self, claimed: Any, exc: BaseException) -> None:
        """失敗或撤權時以符合 0019 契約的原因呼叫 cancel_lease，避免工作懸置於 processing。"""
        orig = getattr(exc, "orig", None)
        sqlstate = getattr(orig, "sqlstate", None)
        if sqlstate == "42501" or isinstance(exc, PermissionError):
            reason = "authorization_revoked"
        elif isinstance(exc, (TimeoutError,)):
            reason = "watchdog_timeout"
        else:
            reason = "cancelled"
        try:
            with self.db_engine.begin() as db:
                db.execute(
                    text("SELECT * FROM vector_index.cancel_lease(:j, :tok, :bld, :gen, :bind, :r)"),
                    {
                        "j": claimed.job_id,
                        "tok": claimed.lease_token,
                        "bld": claimed.build_id,
                        "gen": claimed.source_generation,
                        "bind": claimed.binding_id,
                        "r": reason,
                    },
                )
        except DBAPIError:
            pass

    def _run_embedding_batches(self, claimed: Any, executor: Any | None) -> tuple[list[Chunk], int]:
        manifest_chunks: list[Chunk] = []
        next_idx = 0
        total_chunks: int | None = None
        lease_expires_at = claimed.expires_at
        while total_chunks is None or next_idx < total_chunks:
            max_end = min((total_chunks - 1) if total_chunks is not None else 999, 999)
            batch_end = min(next_idx + self.embed_batch_size - 1, max_end)
            if executor is not None:
                permit_holder: list[Any] = []
                rows_holder: list[Any] = []
                unit_holder: list[str] = [""]

                def _issue_permit(unit: str, _invocation: str) -> float:
                    unit_holder[0] = unit
                    before_rpc_mono = time.monotonic()
                    before_rpc_utc = datetime.now(timezone.utc)
                    with self.db_engine.begin() as db:
                        permit = db.execute(
                            text(
                                "SELECT * FROM vector_index.issue_stage_permit(:j, :tok, :bld, :gen, 'embed', :bs, :be, 30)"
                            ),
                            {
                                "j": claimed.job_id,
                                "tok": claimed.lease_token,
                                "bld": claimed.build_id,
                                "gen": claimed.source_generation,
                                "bs": next_idx,
                                "be": batch_end,
                            },
                        ).one()
                    permit_holder.append(permit)
                    permit_rem = (permit.expires_at - permit.issued_at).total_seconds()
                    lease_rem = (lease_expires_at - before_rpc_utc).total_seconds()
                    bounded_rem = min(permit_rem, lease_rem) - 2.0
                    if bounded_rem <= 0.5:
                        raise StageStartupExpired("insufficient remaining lease or permit time")
                    return before_rpc_mono + bounded_rem

                def _release_texts() -> list[str]:
                    _assert_safe_engine(self.db_engine)
                    permit = permit_holder[0]
                    with self.db_engine.begin() as db:
                        rows = db.execute(
                            text("SELECT * FROM vector_index.read_chunk_batch(:j, :tok, :bld, :gen, :pid)"),
                            {
                                "j": claimed.job_id,
                                "tok": claimed.lease_token,
                                "bld": claimed.build_id,
                                "gen": claimed.source_generation,
                                "pid": permit.permit_id,
                            },
                        ).all()
                    rows_holder.extend(rows)
                    return [r.content for r in rows]

                lease_rem_start = (lease_expires_at - datetime.now(timezone.utc)).total_seconds() - 2.0
                if lease_rem_start <= 0.5:
                    raise StageStartupExpired("insufficient remaining lease time to start embedding unit")
                startup_budget = self.systemd_deployment.startup_timeout_seconds if self.systemd_deployment else 45.0
                overall_deadline = time.monotonic() + min(lease_rem_start, startup_budget + 30.0)
                try:
                    vectors = executor.run_batch(
                        job_id=str(claimed.job_id),
                        model_spec_hash=self.model_spec.spec_hash,
                        dimensions=self.model_spec.dimensions,
                        deadline=overall_deadline,
                        permit_hook=_issue_permit,
                        release_texts_hook=_release_texts,
                    )
                except EmbeddingCleanupUnconfirmed as exc:
                    unit_name = exc.unit_name or unit_holder[0] or f"unassigned-{claimed.build_id}"
                    with self.db_engine.begin() as db:
                        db.execute(
                            text(
                                "SELECT * FROM vector_index.block_execution(:j, :bld, :gen, :tok, 'resource', 'embedding_runner', 'cleanup_unknown', :u)"
                            ),
                            {
                                "j": claimed.job_id,
                                "bld": claimed.build_id,
                                "gen": claimed.source_generation,
                                "tok": claimed.lease_token,
                                "u": unit_name,
                            },
                        )
                    raise
                permit = permit_holder[0]
                rows = rows_holder
                total_chunks = permit.total_chunk_count
            else:
                assert self.runner is not None
                _assert_safe_engine(self.db_engine)
                before_rpc_mono = time.monotonic()
                before_rpc_utc = datetime.now(timezone.utc)
                with self.db_engine.begin() as db:
                    permit = db.execute(
                        text(
                            "SELECT * FROM vector_index.issue_stage_permit(:j, :tok, :bld, :gen, 'embed', :bs, :be, 30)"
                        ),
                        {
                            "j": claimed.job_id,
                            "tok": claimed.lease_token,
                            "bld": claimed.build_id,
                            "gen": claimed.source_generation,
                            "bs": next_idx,
                            "be": batch_end,
                        },
                    ).one()
                    total_chunks = permit.total_chunk_count
                    rows = db.execute(
                        text("SELECT * FROM vector_index.read_chunk_batch(:j, :tok, :bld, :gen, :pid)"),
                        {
                            "j": claimed.job_id,
                            "tok": claimed.lease_token,
                            "bld": claimed.build_id,
                            "gen": claimed.source_generation,
                            "pid": permit.permit_id,
                        },
                    ).all()

                bounded_rem = min(
                    (permit.expires_at - permit.issued_at).total_seconds(),
                    (lease_expires_at - before_rpc_utc).total_seconds(),
                ) - 2.0
                if bounded_rem <= 0.5:
                    raise StageStartupExpired("insufficient remaining lease or permit time")
                hard_deadline = before_rpc_mono + bounded_rem

                def _reverify_db_and_clock() -> bool:
                    if time.monotonic() >= hard_deadline:
                        return False
                    with self.db_engine.connect() as conn:
                        conn.execute(text("SELECT 1"))
                    return True

                try:
                    vectors = self.runner.run_batch(
                        job_id=str(claimed.job_id),
                        build_id=str(claimed.build_id),
                        batch_start=permit.batch_start,
                        batch_end=permit.batch_end,
                        unit_name=f"vec-{claimed.build_id}-{permit.batch_start}",
                        texts=[r.content for r in rows],
                        hard_deadline_monotonic=hard_deadline,
                        reverify_before_release=_reverify_db_and_clock,
                    )
                except Exception:
                    if self.runner.fence_store.is_blocked():
                        with self.db_engine.begin() as db:
                            db.execute(
                                text(
                                    "SELECT * FROM vector_index.block_execution(:j, :bld, :gen, :tok, 'resource', 'embedding_runner', 'cleanup_unknown', :u)"
                                ),
                                {
                                    "j": claimed.job_id,
                                    "bld": claimed.build_id,
                                    "gen": claimed.source_generation,
                                    "tok": claimed.lease_token,
                                    "u": f"vec-{claimed.build_id}-{permit.batch_start}",
                                },
                            )
                    raise

            for row, vec in zip(rows, vectors, strict=True):
                manifest_chunks.append(
                    Chunk(
                        index=row.chunk_index,
                        page_start=row.page_start,
                        page_end=row.page_end,
                        content_hash=row.content_hash,
                        vector=vec,
                    )
                )
            next_idx = permit.batch_end + 1

        assert total_chunks is not None
        return manifest_chunks, total_chunks

    def process_job(self, job_id: UUID, *, lease_ttl_seconds: int = 120) -> VectorJobResult | None:
        """領用單一向量工作並依序完成隔離 Embedding、Manifest 凍結、Qdrant 寫入與全量讀回對帳。

        若本機持久封鎖標記 (`embedding.pending`) 未清除則於領用前立即拒絕執行；
        若在執行期間發生撤權或逾時，除 `EmbeddingCleanupUnconfirmed` 須保留 DB 持久封鎖外，
        均會嘗試收斂租約狀態，並在 `complete_build` 提交結果不明時以新連線呼叫 `reconcile_build` 對帳。
        """
        if self.runner is not None and self.runner.fence_store.is_blocked():
            raise RuntimeError("embedding runner blocked by unreconciled fence")
        launcher_ctx = (
            systemd_embedding_launcher(self.systemd_deployment)
            if self.systemd_deployment is not None
            else nullcontext(None)
        )
        with launcher_ctx as executor:
            claim_nonce = uuid4()
            with self.db_engine.begin() as db:
                claimed = db.execute(
                    text("SELECT * FROM vector_index.claim(:j, :n, :ttl)"),
                    {"j": job_id, "n": claim_nonce, "ttl": lease_ttl_seconds},
                ).one_or_none()
            if claimed is None:
                return None
            if claimed.model_spec_hash != self.model_spec.spec_hash:
                with self.db_engine.begin() as db:
                    db.execute(
                        text("SELECT * FROM vector_index.retry_job(:j, :tok, :bld, :gen, 'permanent_error')"),
                        {
                            "j": claimed.job_id,
                            "tok": claimed.lease_token,
                            "bld": claimed.build_id,
                            "gen": claimed.source_generation,
                        },
                    )
                raise ValueError("model_spec_hash mismatch for claimed job")

            # 1. 分批執行 Embedding（systemd 模式下為 PREPARED -> permit -> ARM -> READY -> read_chunk_batch 原子放行）
            try:
                manifest_chunks, total_chunks = self._run_embedding_batches(claimed, executor)
            except EmbeddingCleanupUnconfirmed:
                raise
            except Exception as exc:
                self._cancel_lease_best_effort(claimed, exc)
                raise

        # 2. 建立並凍結不可變 Manifest
        try:
            manifest = build_manifest(
                claimed.build_id,
                tenant_id=str(self.qdrant_store.config.tenant_id),
                document_id=str(claimed.document_id),
                version_id=str(claimed.version_id),
                storage_generation=str(claimed.source_generation),
                model_spec=self.model_spec,
                source_completion_hash=claimed.source_completion_hash,
                parser_version=self.parser_version,
                chunker_version=self.chunker_version,
                expected_indices=list(range(total_chunks)),
                chunks=manifest_chunks,
            )
            with self.db_engine.begin() as db:
                db.execute(
                    text("SELECT * FROM vector_index.record_manifest(:j, :tok, :bld, :gen, :mh, :cnt)"),
                    {
                        "j": claimed.job_id,
                        "tok": claimed.lease_token,
                        "bld": claimed.build_id,
                        "gen": claimed.source_generation,
                        "mh": manifest.manifest_hash,
                        "cnt": total_chunks,
                    },
                ).one()

            # 3. 確認 Qdrant collection 設定，寫入並全量讀回對帳
            self.qdrant_store.ensure_collection_verified(create_if_missing=True)
            with self.db_engine.begin() as db:
                q_permit = db.execute(
                    text(
                        "SELECT * FROM vector_index.issue_stage_permit(:j, :tok, :bld, :gen, 'qdrant_write', 0, :be, 30)"
                    ),
                    {
                        "j": claimed.job_id,
                        "tok": claimed.lease_token,
                        "bld": claimed.build_id,
                        "gen": claimed.source_generation,
                        "be": total_chunks - 1,
                    },
                ).one()
                op = db.execute(
                    text(
                        "SELECT * FROM vector_index.begin_qdrant_operation(:j, :tok, :bld, :gen, :pid, :ok, :col, :mh, 0, :be)"
                    ),
                    {
                        "j": claimed.job_id,
                        "tok": claimed.lease_token,
                        "bld": claimed.build_id,
                        "gen": claimed.source_generation,
                        "pid": q_permit.permit_id,
                        "ok": uuid4(),
                        "col": self.qdrant_store.config.collection_name,
                        "mh": manifest.manifest_hash,
                        "be": total_chunks - 1,
                    },
                ).one()
                db.execute(
                    text("SELECT * FROM vector_index.reconcile_qdrant_operation(:j, :tok, :bld, :gen, :oid, 'submitted')"),
                    {
                        "j": claimed.job_id,
                        "tok": claimed.lease_token,
                        "bld": claimed.build_id,
                        "gen": claimed.source_generation,
                        "oid": op.operation_id,
                    },
                )

            try:
                self.qdrant_store.upsert_manifest_batch(manifest, 0, total_chunks - 1)
            except QdrantWriteUnknownError:
                # 回覆不明時，先執行全量讀回對帳而非盲目重送
                pass

            rec = self.qdrant_store.reconcile_manifest_batch(manifest, 0, total_chunks - 1)
            # 獨立提交 Qdrant 對帳結果，避免後續 complete_build 失敗時連帶回滾對帳證據
            with self.db_engine.begin() as db:
                db.execute(
                    text(
                        "SELECT * FROM vector_index.reconcile_qdrant_operation(:j, :tok, :bld, :gen, :oid, :st, :ro, :vc, :vh)"
                    ),
                    {
                        "j": claimed.job_id,
                        "tok": claimed.lease_token,
                        "bld": claimed.build_id,
                        "gen": claimed.source_generation,
                        "oid": op.operation_id,
                        "st": rec.next_state,
                        "ro": rec.readback_outcome,
                        "vc": rec.verified_point_count,
                        "vh": rec.verification_hash,
                    },
                )
                if rec.next_state != "reconciled":
                    err_kind = "permanent_error" if rec.next_state == "mismatch" else "transient_error"
                    db.execute(
                        text("SELECT * FROM vector_index.retry_job(:j, :tok, :bld, :gen, :ek)"),
                        {
                            "j": claimed.job_id,
                            "tok": claimed.lease_token,
                            "bld": claimed.build_id,
                            "gen": claimed.source_generation,
                            "ek": err_kind,
                        },
                    )
                    return VectorJobResult(
                        claimed.job_id,
                        claimed.build_id,
                        rec.next_state,
                        None,
                        manifest.manifest_hash,
                    )
        except Exception as exc:
            self._cancel_lease_best_effort(claimed, exc)
            raise

        # 4. 完成建置；若提交結果不明（連線中斷），以新連線呼叫 reconcile_build 對帳
        try:
            with self.db_engine.begin() as db:
                done = db.execute(
                    text("SELECT * FROM vector_index.complete_build(:j, :tok, :bld, :gen, :pid, :mh)"),
                    {
                        "j": claimed.job_id,
                        "tok": claimed.lease_token,
                        "bld": claimed.build_id,
                        "gen": claimed.source_generation,
                        "pid": q_permit.permit_id,
                        "mh": manifest.manifest_hash,
                    },
                ).one()
                return VectorJobResult(
                    job_id=done.job_id,
                    build_id=done.build_id,
                    status=done.job_status,
                    head_version=done.head_version,
                    manifest_hash=done.manifest_hash,
                )
        except (OperationalError, InterfaceError):
            with self.db_engine.connect() as fresh_db:
                reconciled = fresh_db.execute(
                    text("SELECT * FROM vector_index.reconcile_build(:j, :tok, :bld, :gen)"),
                    {
                        "j": claimed.job_id,
                        "tok": claimed.lease_token,
                        "bld": claimed.build_id,
                        "gen": claimed.source_generation,
                    },
                ).one()
            if (
                reconciled.lease_found
                and reconciled.job_status == "completed"
                and reconciled.build_state == "verified"
                and reconciled.manifest_hash == manifest.manifest_hash
                and reconciled.candidate_head_build_id == claimed.build_id
                and not reconciled.is_blocked
            ):
                return VectorJobResult(
                    job_id=claimed.job_id,
                    build_id=claimed.build_id,
                    status=reconciled.job_status,
                    head_version=None,
                    manifest_hash=reconciled.manifest_hash,
                )
            if not reconciled.is_blocked and reconciled.job_status == "processing":
                self._cancel_lease_best_effort(claimed, RuntimeError("complete_build_uncommitted"))
            raise RuntimeError(
                f"complete_build reconciliation failed: status={reconciled.job_status}, state={reconciled.build_state}"
            )
        except Exception as exc:
            self._cancel_lease_best_effort(claimed, exc)
            raise
