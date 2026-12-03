"""單租戶向量索引 Worker 編排器：強制綁定 DB 身分／模型／Qdrant 集合、systemd 隔離執行、不可變完整 Manifest 持久化與重啟對帳。"""

from dataclasses import dataclass
from datetime import datetime, timezone
import json
import logging
import os
import time
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import DBAPIError, InterfaceError, OperationalError

from .document_index_broker import StageStartupExpired
from .document_index_worker import UnsafeWorkerConfiguration
from .embedding_provider import ModelSpec
from .index_systemd_embedding import (
    EmbeddingCleanupUnconfirmed,
    SystemdEmbeddingDeployment,
    systemd_embedding_launcher,
)
from .qdrant_vector_store import (
    QdrantAuthorizationError,
    QdrantCollectionMismatchError,
    QdrantStoreError,
    QdrantVectorStore,
    QdrantWriteUnknownError,
)
from .vector_embedding_runner import MAX_BATCH_CHUNKS
from .vector_manifest import (
    Chunk,
    Manifest,
    PersistedChunk,
    build_manifest,
    rebuild_manifest_from_persisted,
)


_TRANSIENT_SQLSTATES = frozenset({"40001", "40P01", "55P03", "57014", "57P01", "57P02", "57P03"})


def _extract_sqlstate(exc: BaseException) -> str | None:
    """從 SQLAlchemy、驅動例外或有界因果鏈中萃取 PostgreSQL SQLSTATE。"""
    curr: BaseException | None = exc
    visited: set[int] = set()
    for _ in range(8):
        if curr is None or id(curr) in visited:
            break
        visited.add(id(curr))
        orig = getattr(curr, "orig", None)
        state = getattr(orig, "sqlstate", None) or getattr(orig, "pgcode", None) or getattr(curr, "sqlstate", None)
        if state:
            return str(state)
        curr = getattr(curr, "__cause__", None) or getattr(curr, "__context__", None)
    return None


def _classify_worker_exception(exc: BaseException) -> str:
    """依安全契約將 Worker 執行期間的例外分類，嚴禁將撤權或資料錯誤誤判為暫時性錯誤。"""
    if isinstance(exc, EmbeddingCleanupUnconfirmed):
        return "cleanup_unconfirmed"
    sqlstate = _extract_sqlstate(exc)
    if sqlstate == "42501" or isinstance(exc, PermissionError):
        return "authorization_revoked"
    if isinstance(exc, (TimeoutError, StageStartupExpired)):
        return "watchdog_timeout"
    if isinstance(exc, UnsafeWorkerConfiguration):
        return "unsafe_config"
    if isinstance(exc, (OperationalError, InterfaceError)) and (
        sqlstate is None or sqlstate[:2] in {"08", "53"} or sqlstate in _TRANSIENT_SQLSTATES
    ):
        return "transient_db"
    if isinstance(exc, QdrantWriteUnknownError) and not isinstance(
        exc, (QdrantCollectionMismatchError, QdrantAuthorizationError)
    ):
        return "transient_external"
    return "permanent"


@dataclass(frozen=True)
class VectorJobResult:
    """單次向量工作執行結果。"""

    job_id: UUID
    build_id: UUID
    status: str
    head_version: int | None
    manifest_hash: str | None


def _assert_safe_engine(db_engine: Engine) -> None:
    """驗證 SQLAlchemy Engine 已停用 SQL 參數與查詢日誌，防止 Chunk 明文與向量位元組外洩。"""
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
    """以受控單租戶 DB 連線與強制 systemd 隔離執行完整向量索引與崩潰重啟對帳流程。"""

    def __init__(
        self,
        *,
        db_engine: Engine,
        qdrant_store: QdrantVectorStore,
        model_spec: ModelSpec,
        systemd_deployment: SystemdEmbeddingDeployment | None = None,
        allow_user_mode_for_tests: bool = False,
        parser_version: str = "pypdf-1",
        chunker_version: str = "chunker-1",
        embed_batch_size: int = 8,
    ) -> None:
        _assert_safe_engine(db_engine)
        if not 1 <= embed_batch_size <= MAX_BATCH_CHUNKS:
            raise ValueError("invalid embed_batch_size")
        deployment = systemd_deployment if systemd_deployment is not None else SystemdEmbeddingDeployment(mode="system")
        if not isinstance(deployment, SystemdEmbeddingDeployment):
            raise UnsafeWorkerConfiguration("systemd_deployment must be SystemdEmbeddingDeployment")
        if deployment.mode != "system" and not (deployment.allow_user_mode_for_tests and allow_user_mode_for_tests):
            raise UnsafeWorkerConfiguration("non-system deployment requires dual explicit test flags")
        if qdrant_store.config.distance != "Dot":
            raise UnsafeWorkerConfiguration("qdrant_store must use Dot distance")

        self.db_engine = db_engine
        self.qdrant_store = qdrant_store
        self.model_spec = model_spec
        self.systemd_deployment = deployment
        self.parser_version = parser_version
        self.chunker_version = chunker_version
        self.embed_batch_size = embed_batch_size

        self._verify_runtime_binding()

    def _verify_local_manifest_matches_spec(self, expected_spec: ModelSpec) -> None:
        try:
            manifest_path = self.systemd_deployment.resolved_host_manifest_path()
            fd = os.open(manifest_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
            try:
                with os.fdopen(fd, "r", encoding="utf-8") as fh:
                    raw = json.load(fh)
            except Exception:
                raise
            local_spec = ModelSpec(
                provider=raw["provider"],
                model=raw["model_id"],
                revision=raw["revision"],
                dimensions=int(raw["dimensions"]),
                input_policy=raw.get("input_policy", "reject_over_limit"),
                normalization=raw.get("normalization", "l2-float32"),
                profile_version=raw.get("profile_version", "dense_v1"),
                vocab_size=int(raw["vocab_size"]) if raw.get("vocab_size") is not None else None,
            )
        except Exception as exc:
            raise UnsafeWorkerConfiguration(f"unable to verify local sandbox manifest: {exc}") from exc
        if local_spec.spec_hash != expected_spec.spec_hash:
            raise UnsafeWorkerConfiguration("local sandbox manifest does not match DB registered model_spec")

    def _verify_runtime_binding(self) -> Any:
        """向 DB 查詢可信租戶身分、模型登錄與權威 Qdrant collection 名稱並交叉比對組態。"""
        _assert_safe_engine(self.db_engine)
        try:
            with self.db_engine.connect() as db:
                binding = db.execute(
                    text("SELECT * FROM vector_index.worker_runtime_binding(:mh)"),
                    {"mh": self.model_spec.spec_hash},
                ).one()
        except DBAPIError as exc:
            raise UnsafeWorkerConfiguration("DB worker_runtime_binding verification failed") from exc

        if (
            self.model_spec.provider != binding.provider
            or self.model_spec.model != binding.model_id
            or self.model_spec.revision != binding.revision
            or self.model_spec.dimensions != binding.dimensions
            or self.model_spec.input_policy != binding.input_policy
            or self.model_spec.normalization != binding.normalization
            or self.model_spec.profile_version != binding.profile_version
            or self.model_spec.vocab_size != binding.vocab_size
        ):
            raise UnsafeWorkerConfiguration("model_spec does not match DB model_registry")

        if (
            self.qdrant_store.config.tenant_id != str(binding.tenant_id)
            or self.qdrant_store.config.collection_name != binding.expected_collection_name
            or self.qdrant_store.config.model_spec_hash != binding.model_spec_hash
            or self.qdrant_store.config.dimensions != binding.dimensions
            or self.qdrant_store.config.profile_version != binding.profile_version
        ):
            raise UnsafeWorkerConfiguration("qdrant_store config does not match DB tenant/model/collection binding")

        self._verify_local_manifest_matches_spec(self.model_spec)
        return binding

    def _cancel_lease_best_effort(self, *, job_id: UUID, lease_token: UUID, build_id: UUID, source_generation: UUID, binding_id: UUID, exc: BaseException) -> None:
        """授權撤銷或逾時時以符合 0019/0020 契約的原因呼叫 cancel_lease，避免工作懸置於 processing。"""
        kind = _classify_worker_exception(exc)
        if kind == "authorization_revoked":
            reason = "authorization_revoked"
        elif kind == "watchdog_timeout":
            reason = "watchdog_timeout"
        else:
            reason = "cancelled"
        try:
            with self.db_engine.begin() as db:
                db.execute(
                    text("SELECT * FROM vector_index.cancel_lease(:j, :tok, :bld, :gen, :bind, :r)"),
                    {
                        "j": job_id,
                        "tok": lease_token,
                        "bld": build_id,
                        "gen": source_generation,
                        "bind": binding_id,
                        "r": reason,
                    },
                )
        except DBAPIError:
            pass

    def _retry_job_best_effort(
        self,
        *,
        job_id: UUID,
        lease_token: UUID,
        build_id: UUID,
        source_generation: UUID,
        reason: str,
    ) -> None:
        """以 best-effort 呼叫 retry_job 收斂暫時或永久失敗；DB 失敗時絕不 fallback 取消租約為 revoked。"""
        try:
            with self.db_engine.begin() as db:
                db.execute(
                    text("SELECT * FROM vector_index.retry_job(:j, :tok, :bld, :gen, :r)"),
                    {
                        "j": job_id,
                        "tok": lease_token,
                        "bld": build_id,
                        "gen": source_generation,
                        "r": reason,
                    },
                )
        except DBAPIError:
            pass

    def _handle_worker_exception(
        self,
        *,
        job_id: UUID,
        lease_token: UUID,
        build_id: UUID,
        source_generation: UUID,
        binding_id: UUID,
        exc: BaseException,
        external_write_started: bool,
    ) -> None:
        """依例外類別與是否已進入外部 Qdrant 寫入階段，決定撤權、保留對帳、重試或永久失敗。"""
        kind = _classify_worker_exception(exc)
        if kind == "cleanup_unconfirmed":
            return
        if kind in {"authorization_revoked", "watchdog_timeout"}:
            self._cancel_lease_best_effort(
                job_id=job_id,
                lease_token=lease_token,
                build_id=build_id,
                source_generation=source_generation,
                binding_id=binding_id,
                exc=exc,
            )
            return
        if kind in {"transient_db", "transient_external"}:
            if not external_write_started:
                self._retry_job_best_effort(
                    job_id=job_id,
                    lease_token=lease_token,
                    build_id=build_id,
                    source_generation=source_generation,
                    reason="transient_error",
                )
            return
        self._retry_job_best_effort(
            job_id=job_id,
            lease_token=lease_token,
            build_id=build_id,
            source_generation=source_generation,
            reason="permanent_error",
        )

    def _run_embedding_batches(self, claimed: Any, executor: Any) -> tuple[list[Chunk], int]:
        manifest_chunks: list[Chunk] = []
        next_idx = 0
        total_chunks: int | None = None
        lease_expires_at = claimed.expires_at
        while total_chunks is None or next_idx < total_chunks:
            max_end = min((total_chunks - 1) if total_chunks is not None else 999, 999)
            batch_end = min(next_idx + self.embed_batch_size - 1, max_end)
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
            overall_deadline = time.monotonic() + min(lease_rem_start, self.systemd_deployment.startup_timeout_seconds + 30.0)
            try:
                vectors = executor.run_batch(
                    job_id=str(claimed.job_id),
                    model_spec_hash=self.model_spec.spec_hash,
                    dimensions=self.model_spec.dimensions,
                    deadline=overall_deadline,
                    permit_hook=_issue_permit,
                    release_texts_hook=_release_texts,
                    profile_version=self.model_spec.profile_version,
                    vocab_size=self.model_spec.vocab_size,
                )
            except EmbeddingCleanupUnconfirmed as exc:
                unit_name = exc.unit_name or unit_holder[0] or f"unassigned-{claimed.build_id}"
                try:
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
                except DBAPIError:
                    pass
                raise
            permit = permit_holder[0]
            rows = rows_holder
            total_chunks = permit.total_chunk_count

            is_hybrid = self.model_spec.profile_version == "hybrid_v1"
            for row, vec in zip(rows, vectors, strict=True):
                if is_hybrid:
                    manifest_chunks.append(
                        Chunk(
                            index=row.chunk_index,
                            page_start=row.page_start,
                            page_end=row.page_end,
                            content_hash=row.content_hash,
                            vector=vec.dense,
                            sparse_indices=vec.sparse.indices,
                            sparse_values=vec.sparse.values,
                        )
                    )
                else:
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

    def _persist_full_manifest(self, claimed: Any, manifest: Manifest) -> None:
        """於單一交易內將完整 Manifest 與所有 float32 區塊持久化至 DB（不含明文）。"""
        _assert_safe_engine(self.db_engine)
        is_hybrid = manifest.profile_version == "hybrid_v1"
        sparse_counts: list[int] | None = None
        sparse_indices_flat: list[int] | None = None
        sparse_values_f32: list[bytes] | None = None
        if is_hybrid:
            sparse_counts = []
            sparse_indices_flat = []
            sparse_values_f32 = []
            for chunk in manifest.chunks:
                if chunk.sparse_indices is None or chunk.sparse_values_bytes is None:
                    raise ValueError("hybrid_v1 manifest chunk missing sparse data")
                sparse_counts.append(len(chunk.sparse_indices))
                sparse_indices_flat.extend(chunk.sparse_indices)
                sparse_values_f32.append(chunk.sparse_values_bytes)
        with self.db_engine.begin() as db:
            db.execute(
                text(
                    "SELECT * FROM vector_index.record_manifest_with_chunks("
                    ":j, :tok, :bld, :gen, :mh, :cnt, :pv, :cv, "
                    ":idxs, :ps, :pe, :chs, :pids, :vecs, :scnts, :sidxs, :svals)"
                ),
                {
                    "j": claimed.job_id,
                    "tok": claimed.lease_token,
                    "bld": claimed.build_id,
                    "gen": claimed.source_generation,
                    "mh": manifest.manifest_hash,
                    "cnt": len(manifest.chunks),
                    "pv": manifest.parser_version,
                    "cv": manifest.chunker_version,
                    "idxs": [c.index for c in manifest.chunks],
                    "ps": [c.page_start for c in manifest.chunks],
                    "pe": [c.page_end for c in manifest.chunks],
                    "chs": [c.content_hash for c in manifest.chunks],
                    "pids": [c.point_id for c in manifest.chunks],
                    "vecs": [c.vector_bytes for c in manifest.chunks],
                    "scnts": sparse_counts,
                    "sidxs": sparse_indices_flat,
                    "svals": sparse_values_f32,
                },
            ).one()

    def _prepare_qdrant_operation(
        self,
        *,
        job_id: UUID,
        lease_token: UUID,
        build_id: UUID,
        source_generation: UUID,
        manifest: Manifest,
        existing_permit_id: UUID | None = None,
        batch_start: int = 0,
        batch_end: int | None = None,
    ) -> tuple[UUID, UUID, int]:
        """在外部寫入前取得／重用 Qdrant 寫入許可、建立 operation 並標記 submitted。"""
        total_chunks = len(manifest.chunks)
        resolved_end = total_chunks - 1 if batch_end is None else batch_end
        with self.db_engine.begin() as db:
            if existing_permit_id is not None:
                q_permit_id = existing_permit_id
            else:
                q_permit = db.execute(
                    text(
                        "SELECT * FROM vector_index.issue_stage_permit(:j, :tok, :bld, :gen, 'qdrant_write', :bs, :be, 30)"
                    ),
                    {
                        "j": job_id,
                        "tok": lease_token,
                        "bld": build_id,
                        "gen": source_generation,
                        "bs": batch_start,
                        "be": resolved_end,
                    },
                ).one()
                q_permit_id = q_permit.permit_id
            op = db.execute(
                text(
                    "SELECT * FROM vector_index.begin_qdrant_operation(:j, :tok, :bld, :gen, :pid, :ok, :col, :mh, :bs, :be)"
                ),
                {
                    "j": job_id,
                    "tok": lease_token,
                    "bld": build_id,
                    "gen": source_generation,
                    "pid": q_permit_id,
                    "ok": uuid4(),
                    "col": self.qdrant_store.config.collection_name,
                    "mh": manifest.manifest_hash,
                    "bs": batch_start,
                    "be": resolved_end,
                },
            ).one()
            db.execute(
                text("SELECT * FROM vector_index.reconcile_qdrant_operation(:j, :tok, :bld, :gen, :oid, 'submitted')"),
                {
                    "j": job_id,
                    "tok": lease_token,
                    "bld": build_id,
                    "gen": source_generation,
                    "oid": op.operation_id,
                },
            )
        return q_permit_id, op.operation_id, resolved_end

    def _record_qdrant_op_outcome(
        self,
        *,
        job_id: UUID,
        lease_token: UUID,
        build_id: UUID,
        source_generation: UUID,
        operation_id: UUID,
        state: str,
        outcome: str | None,
        verified_count: int | None,
        verification_hash: str | None,
        retry_error_kind: str | None = None,
    ) -> None:
        """在單一 DB 交易中記錄 Qdrant operation 對帳結果，並依需要呼叫 retry_job。"""
        with self.db_engine.begin() as db:
            db.execute(
                text(
                    "SELECT * FROM vector_index.reconcile_qdrant_operation(:j, :tok, :bld, :gen, :oid, :st, :ro, :vc, :vh)"
                ),
                {
                    "j": job_id,
                    "tok": lease_token,
                    "bld": build_id,
                    "gen": source_generation,
                    "oid": operation_id,
                    "st": state,
                    "ro": outcome,
                    "vc": verified_count,
                    "vh": verification_hash,
                },
            )
            if retry_error_kind is not None:
                db.execute(
                    text("SELECT * FROM vector_index.retry_job(:j, :tok, :bld, :gen, :ek)"),
                    {
                        "j": job_id,
                        "tok": lease_token,
                        "bld": build_id,
                        "gen": source_generation,
                        "ek": retry_error_kind,
                    },
                )

    def _execute_prepared_qdrant_write(
        self,
        *,
        job_id: UUID,
        lease_token: UUID,
        build_id: UUID,
        source_generation: UUID,
        manifest: Manifest,
        q_permit_id: UUID,
        operation_id: UUID,
        batch_start: int,
        resolved_end: int,
    ) -> tuple[UUID, str]:
        """於已建立之 operation 上執行外部 Qdrant 寫入與全量讀回對帳。"""
        try:
            self.qdrant_store.upsert_manifest_batch(manifest, batch_start, resolved_end)
        except QdrantWriteUnknownError:
            pass
        except QdrantCollectionMismatchError:
            self._record_qdrant_op_outcome(
                job_id=job_id,
                lease_token=lease_token,
                build_id=build_id,
                source_generation=source_generation,
                operation_id=operation_id,
                state="mismatch",
                outcome="collection_mismatch",
                verified_count=None,
                verification_hash=None,
                retry_error_kind="permanent_error",
            )
            raise
        except QdrantStoreError:
            self._record_qdrant_op_outcome(
                job_id=job_id,
                lease_token=lease_token,
                build_id=build_id,
                source_generation=source_generation,
                operation_id=operation_id,
                state="unknown",
                outcome="read_failed",
                verified_count=None,
                verification_hash=None,
                retry_error_kind="permanent_error",
            )
            raise

        try:
            rec = self.qdrant_store.reconcile_manifest_batch(manifest, batch_start, resolved_end)
        except QdrantStoreError:
            self._record_qdrant_op_outcome(
                job_id=job_id,
                lease_token=lease_token,
                build_id=build_id,
                source_generation=source_generation,
                operation_id=operation_id,
                state="unknown",
                outcome="read_failed",
                verified_count=None,
                verification_hash=None,
                retry_error_kind="permanent_error",
            )
            raise

        if rec.next_state == "reconciled":
            retry_kind = None
        elif rec.next_state == "mismatch":
            retry_kind = "permanent_error"
        elif rec.readback_outcome == "read_failed":
            # 對帳讀回暫時失敗時，只標記 unknown(read_failed) 並拋出 QdrantWriteUnknownError，
            # 保留 processing + frozen 與原 operation_id 供後續對帳，不可提前放棄 build。
            retry_kind = None
        else:
            retry_kind = "transient_error"

        self._record_qdrant_op_outcome(
            job_id=job_id,
            lease_token=lease_token,
            build_id=build_id,
            source_generation=source_generation,
            operation_id=operation_id,
            state=rec.next_state,
            outcome=rec.readback_outcome,
            verified_count=rec.verified_point_count,
            verification_hash=rec.verification_hash,
            retry_error_kind=retry_kind,
        )
        if rec.next_state == "unknown" and rec.readback_outcome == "read_failed":
            raise QdrantWriteUnknownError("Qdrant readback failed during reconciliation")
        return q_permit_id, rec.next_state

    def _execute_qdrant_write_and_reconcile(
        self,
        *,
        job_id: UUID,
        lease_token: UUID,
        build_id: UUID,
        source_generation: UUID,
        manifest: Manifest,
        existing_permit_id: UUID | None = None,
        batch_start: int = 0,
        batch_end: int | None = None,
    ) -> tuple[UUID, str]:
        """取得／重用 Qdrant 寫入許可、建立或延續 operation、寫入並讀回對帳。回傳 `(q_permit_id, next_state)`。"""
        q_permit_id, operation_id, resolved_end = self._prepare_qdrant_operation(
            job_id=job_id,
            lease_token=lease_token,
            build_id=build_id,
            source_generation=source_generation,
            manifest=manifest,
            existing_permit_id=existing_permit_id,
            batch_start=batch_start,
            batch_end=batch_end,
        )
        return self._execute_prepared_qdrant_write(
            job_id=job_id,
            lease_token=lease_token,
            build_id=build_id,
            source_generation=source_generation,
            manifest=manifest,
            q_permit_id=q_permit_id,
            operation_id=operation_id,
            batch_start=batch_start,
            resolved_end=resolved_end,
        )

    def _complete_build_with_reconcile(
        self,
        *,
        job_id: UUID,
        lease_token: UUID,
        build_id: UUID,
        source_generation: UUID,
        binding_id: UUID,
        q_permit_id: UUID,
        manifest_hash: str,
    ) -> VectorJobResult:
        """執行 complete_build；僅當為白名單暫時性 DB 錯誤（非 42501/55000）時以新連線對帳。"""
        try:
            with self.db_engine.begin() as db:
                done = db.execute(
                    text("SELECT * FROM vector_index.complete_build(:j, :tok, :bld, :gen, :pid, :mh)"),
                    {
                        "j": job_id,
                        "tok": lease_token,
                        "bld": build_id,
                        "gen": source_generation,
                        "pid": q_permit_id,
                        "mh": manifest_hash,
                    },
                ).one()
                return VectorJobResult(
                    job_id=done.job_id,
                    build_id=done.build_id,
                    status=done.job_status,
                    head_version=done.head_version,
                    manifest_hash=done.manifest_hash,
                )
        except Exception as exc:
            kind = _classify_worker_exception(exc)
            if kind in {"authorization_revoked", "watchdog_timeout"}:
                self._cancel_lease_best_effort(
                    job_id=job_id,
                    lease_token=lease_token,
                    build_id=build_id,
                    source_generation=source_generation,
                    binding_id=binding_id,
                    exc=exc,
                )
                raise
            if kind != "transient_db":
                self._retry_job_best_effort(
                    job_id=job_id,
                    lease_token=lease_token,
                    build_id=build_id,
                    source_generation=source_generation,
                    reason="permanent_error",
                )
                raise

            try:
                with self.db_engine.connect() as fresh_db:
                    reconciled = fresh_db.execute(
                        text("SELECT * FROM vector_index.reconcile_build(:j, :tok, :bld, :gen)"),
                        {
                            "j": job_id,
                            "tok": lease_token,
                            "bld": build_id,
                            "gen": source_generation,
                        },
                    ).one()
            except Exception as rec_exc:
                rec_kind = _classify_worker_exception(rec_exc)
                if rec_kind in {"authorization_revoked", "watchdog_timeout"}:
                    self._cancel_lease_best_effort(
                        job_id=job_id,
                        lease_token=lease_token,
                        build_id=build_id,
                        source_generation=source_generation,
                        binding_id=binding_id,
                        exc=rec_exc,
                    )
                raise

            if (
                reconciled.lease_found
                and reconciled.job_status == "completed"
                and reconciled.build_state == "verified"
                and reconciled.manifest_hash == manifest_hash
                and reconciled.completed_build_id == build_id
                and not reconciled.is_blocked
                and reconciled.unresolved_op_count == 0
            ):
                return VectorJobResult(
                    job_id=job_id,
                    build_id=build_id,
                    status=reconciled.job_status,
                    head_version=None,
                    manifest_hash=reconciled.manifest_hash,
                )
            if not reconciled.is_blocked and reconciled.job_status == "processing":
                self._retry_job_best_effort(
                    job_id=job_id,
                    lease_token=lease_token,
                    build_id=build_id,
                    source_generation=source_generation,
                    reason="transient_error",
                )
            raise RuntimeError(
                f"complete_build reconciliation failed: status={reconciled.job_status}, state={reconciled.build_state}"
            )

    def process_job(
        self,
        job_id: UUID,
        *,
        lease_ttl_seconds: int = 120,
        claim_nonce: UUID | None = None,
    ) -> VectorJobResult | None:
        """領用單一向量工作並依序完成強制 systemd 隔離 Embedding、完整 Manifest 持久化、Qdrant 寫入與全量讀回對帳。

        執行前會核對 DB 可信租戶／模型／collection 綁定及本機不可變 fence；
        僅接受符合本 Worker `model_spec` 的工作（不誤殺其他核准模型工作）。
        """
        binding = self._verify_runtime_binding()
        effective_nonce = claim_nonce or uuid4()
        with systemd_embedding_launcher(self.systemd_deployment) as executor:
            with self.db_engine.begin() as db:
                claimed = db.execute(
                    text("SELECT * FROM vector_index.claim(:j, :n, :ttl, :mh)"),
                    {
                        "j": job_id,
                        "n": effective_nonce,
                        "ttl": lease_ttl_seconds,
                        "mh": self.model_spec.spec_hash,
                    },
                ).one_or_none()
            if claimed is None:
                return None
            if claimed.binding_id != binding.binding_id or claimed.model_spec_hash != binding.model_spec_hash:
                raise UnsafeWorkerConfiguration("claimed job binding or model_spec_hash mismatch")

            # 1. 分批執行強制 systemd 隔離 Embedding
            try:
                manifest_chunks, total_chunks = self._run_embedding_batches(claimed, executor)
            except Exception as exc:
                self._handle_worker_exception(
                    job_id=claimed.job_id,
                    lease_token=claimed.lease_token,
                    build_id=claimed.build_id,
                    source_generation=claimed.source_generation,
                    binding_id=claimed.binding_id,
                    exc=exc,
                    external_write_started=False,
                )
                raise

        # 2. 建立並原子持久化完整 Manifest、驗證集合並準備 operation（外部 Qdrant 寫入前）
        try:
            manifest = build_manifest(
                claimed.build_id,
                tenant_id=str(binding.tenant_id),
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
            self._persist_full_manifest(claimed, manifest)
            self.qdrant_store.ensure_collection_verified(create_if_missing=True)
            q_permit_id, operation_id, resolved_end = self._prepare_qdrant_operation(
                job_id=claimed.job_id,
                lease_token=claimed.lease_token,
                build_id=claimed.build_id,
                source_generation=claimed.source_generation,
                manifest=manifest,
            )
        except Exception as exc:
            self._handle_worker_exception(
                job_id=claimed.job_id,
                lease_token=claimed.lease_token,
                build_id=claimed.build_id,
                source_generation=claimed.source_generation,
                binding_id=claimed.binding_id,
                exc=exc,
                external_write_started=False,
            )
            raise

        # 3. 外部 Qdrant 寫入與全量讀回對帳（此階段遇暫時性錯誤絕不放棄 build 或撤銷租約）
        try:
            q_permit_id, next_state = self._execute_prepared_qdrant_write(
                job_id=claimed.job_id,
                lease_token=claimed.lease_token,
                build_id=claimed.build_id,
                source_generation=claimed.source_generation,
                manifest=manifest,
                q_permit_id=q_permit_id,
                operation_id=operation_id,
                batch_start=0,
                resolved_end=resolved_end,
            )
            if next_state != "reconciled":
                return VectorJobResult(
                    claimed.job_id,
                    claimed.build_id,
                    next_state,
                    None,
                    manifest.manifest_hash,
                )
        except Exception as exc:
            self._handle_worker_exception(
                job_id=claimed.job_id,
                lease_token=claimed.lease_token,
                build_id=claimed.build_id,
                source_generation=claimed.source_generation,
                binding_id=claimed.binding_id,
                exc=exc,
                external_write_started=True,
            )
            raise

        # 4. 完成建置；若提交結果不明（連線中斷），以新連線呼叫 reconcile_build 對帳
        return self._complete_build_with_reconcile(
            job_id=claimed.job_id,
            lease_token=claimed.lease_token,
            build_id=claimed.build_id,
            source_generation=claimed.source_generation,
            binding_id=claimed.binding_id,
            q_permit_id=q_permit_id,
            manifest_hash=manifest.manifest_hash,
        )

    def _reconcile_unfinished_body(
        self,
        *,
        binding: Any,
        job_id: UUID,
        lease_token: UUID,
        build_id: UUID,
        source_generation: UUID,
    ) -> tuple[Manifest, UUID] | VectorJobResult:
        with self.db_engine.connect() as db:
            rows = db.execute(
                text("SELECT * FROM vector_index.load_manifest_for_reconcile(:j, :tok, :bld, :gen)"),
                {"j": job_id, "tok": lease_token, "bld": build_id, "gen": source_generation},
            ).all()
            op_rows = db.execute(
                text("SELECT * FROM vector_index.list_build_operations(:j, :tok, :bld, :gen)"),
                {"j": job_id, "tok": lease_token, "bld": build_id, "gen": source_generation},
            ).all()

        if not rows:
            raise RuntimeError("no persisted manifest chunks found for build")
        head = rows[0]
        if head.tenant_id != binding.tenant_id or head.model_spec_hash != binding.model_spec_hash:
            raise UnsafeWorkerConfiguration("persisted manifest tenant or model_spec_hash mismatch")
        manifest = rebuild_manifest_from_persisted(
            head.build_id,
            tenant_id=str(head.tenant_id),
            document_id=str(head.document_id),
            version_id=str(head.version_id),
            storage_generation=str(head.source_generation),
            model_spec=self.model_spec,
            source_completion_hash=head.source_completion_hash,
            parser_version=head.parser_version,
            chunker_version=head.chunker_version,
            expected_point_count=head.expected_point_count,
            expected_manifest_hash=head.manifest_hash,
            chunks=[
                PersistedChunk(
                    index=r.chunk_index,
                    page_start=r.page_start,
                    page_end=r.page_end,
                    content_hash=r.content_hash,
                    point_id=r.point_id,
                    vector_bytes=bytes(r.vector_f32),
                    sparse_indices=tuple(r.sparse_indices) if r.sparse_indices is not None else None,
                    sparse_values_bytes=bytes(r.sparse_values_f32) if r.sparse_values_f32 is not None else None,
                )
                for r in rows
            ],
        )

        active_permit_id = next(
            (r.active_qdrant_permit_id for r in op_rows if r.active_qdrant_permit_id is not None),
            None,
        )
        leaf_ops = [r for r in op_rows if r.operation_id is not None and r.is_leaf]

        if not leaf_ops:
            self.qdrant_store.ensure_collection_verified(create_if_missing=False)
            q_permit_id, next_state = self._execute_qdrant_write_and_reconcile(
                job_id=job_id,
                lease_token=lease_token,
                build_id=build_id,
                source_generation=source_generation,
                manifest=manifest,
                existing_permit_id=active_permit_id,
            )
            if next_state != "reconciled":
                return VectorJobResult(job_id, build_id, next_state, None, manifest.manifest_hash)
        else:
            q_permit_id = active_permit_id
            for op in leaf_ops:
                if op.state == "reconciled":
                    continue
                if op.state == "mismatch":
                    with self.db_engine.begin() as db:
                        db.execute(
                            text("SELECT * FROM vector_index.retry_job(:j, :tok, :bld, :gen, 'permanent_error')"),
                            {"j": job_id, "tok": lease_token, "bld": build_id, "gen": source_generation},
                        )
                    return VectorJobResult(job_id, build_id, "mismatch", None, manifest.manifest_hash)

                try:
                    rec = self.qdrant_store.reconcile_manifest_batch(manifest, op.batch_start, op.batch_end)
                except QdrantStoreError:
                    self._record_qdrant_op_outcome(
                        job_id=job_id,
                        lease_token=lease_token,
                        build_id=build_id,
                        source_generation=source_generation,
                        operation_id=op.operation_id,
                        state="unknown",
                        outcome="read_failed",
                        verified_count=None,
                        verification_hash=None,
                        retry_error_kind="permanent_error",
                    )
                    raise
                if rec.next_state == "reconciled":
                    self._record_qdrant_op_outcome(
                        job_id=job_id,
                        lease_token=lease_token,
                        build_id=build_id,
                        source_generation=source_generation,
                        operation_id=op.operation_id,
                        state=rec.next_state,
                        outcome=rec.readback_outcome,
                        verified_count=rec.verified_point_count,
                        verification_hash=rec.verification_hash,
                    )
                elif rec.next_state == "unknown" and rec.readback_outcome == "missing_points":
                    self._record_qdrant_op_outcome(
                        job_id=job_id,
                        lease_token=lease_token,
                        build_id=build_id,
                        source_generation=source_generation,
                        operation_id=op.operation_id,
                        state="unknown",
                        outcome=rec.readback_outcome,
                        verified_count=rec.verified_point_count,
                        verification_hash=rec.verification_hash,
                    )
                    q_permit_id, next_state = self._execute_qdrant_write_and_reconcile(
                        job_id=job_id,
                        lease_token=lease_token,
                        build_id=build_id,
                        source_generation=source_generation,
                        manifest=manifest,
                        existing_permit_id=active_permit_id,
                        batch_start=op.batch_start,
                        batch_end=op.batch_end,
                    )
                    if next_state != "reconciled":
                        return VectorJobResult(job_id, build_id, next_state, None, manifest.manifest_hash)
                elif rec.next_state == "unknown" and rec.readback_outcome == "read_failed":
                    self._record_qdrant_op_outcome(
                        job_id=job_id,
                        lease_token=lease_token,
                        build_id=build_id,
                        source_generation=source_generation,
                        operation_id=op.operation_id,
                        state="unknown",
                        outcome="read_failed",
                        verified_count=rec.verified_point_count,
                        verification_hash=rec.verification_hash,
                    )
                    raise QdrantWriteUnknownError("Qdrant readback failed during unfinished reconciliation")
                else:
                    self._record_qdrant_op_outcome(
                        job_id=job_id,
                        lease_token=lease_token,
                        build_id=build_id,
                        source_generation=source_generation,
                        operation_id=op.operation_id,
                        state=rec.next_state,
                        outcome=rec.readback_outcome,
                        verified_count=rec.verified_point_count,
                        verification_hash=rec.verification_hash,
                        retry_error_kind="permanent_error" if rec.next_state == "mismatch" else "transient_error",
                    )
                    return VectorJobResult(job_id, build_id, rec.next_state, None, manifest.manifest_hash)

            if q_permit_id is None:
                with self.db_engine.begin() as db:
                    qp = db.execute(
                        text("SELECT * FROM vector_index.issue_stage_permit(:j, :tok, :bld, :gen, 'qdrant_write', 0, :be, 30)"),
                        {"j": job_id, "tok": lease_token, "bld": build_id, "gen": source_generation, "be": len(manifest.chunks) - 1},
                    ).one()
                    q_permit_id = qp.permit_id

        return manifest, q_permit_id

    def reconcile_unfinished_operation(
        self,
        *,
        job_id: UUID,
        lease_token: UUID,
        build_id: UUID,
        source_generation: UUID,
    ) -> VectorJobResult:
        """程序於 Qdrant 階段中斷重啟後，依持久化完整 Manifest 與葉節點操作精確重建並對帳同一 operation。"""
        binding = self._verify_runtime_binding()
        with systemd_embedding_launcher(self.systemd_deployment):
            pass  # 僅於確認本機無殘留 embedding.pending 與未釋放鎖後才續行對帳

        try:
            with self.db_engine.connect() as db:
                rec_b = db.execute(
                    text("SELECT * FROM vector_index.reconcile_build(:j, :tok, :bld, :gen)"),
                    {"j": job_id, "tok": lease_token, "bld": build_id, "gen": source_generation},
                ).one()
        except Exception as exc:
            kind = _classify_worker_exception(exc)
            if kind in {"authorization_revoked", "watchdog_timeout"}:
                self._cancel_lease_best_effort(
                    job_id=job_id,
                    lease_token=lease_token,
                    build_id=build_id,
                    source_generation=source_generation,
                    binding_id=binding.binding_id,
                    exc=exc,
                )
            raise

        if (
            rec_b.lease_found
            and rec_b.job_status == "completed"
            and rec_b.build_state == "verified"
            and rec_b.completed_build_id == build_id
            and not rec_b.is_blocked
            and rec_b.unresolved_op_count == 0
        ):
            return VectorJobResult(job_id, build_id, rec_b.job_status, None, rec_b.manifest_hash)
        if not rec_b.lease_found or rec_b.is_blocked or rec_b.job_status != "processing":
            raise RuntimeError(
                f"build not recoverable: lease_found={rec_b.lease_found}, status={rec_b.job_status}, blocked={rec_b.is_blocked}"
            )

        try:
            outcome = self._reconcile_unfinished_body(
                binding=binding,
                job_id=job_id,
                lease_token=lease_token,
                build_id=build_id,
                source_generation=source_generation,
            )
        except Exception as exc:
            if str(exc) == "no persisted manifest chunks found for build":
                raise
            self._handle_worker_exception(
                job_id=job_id,
                lease_token=lease_token,
                build_id=build_id,
                source_generation=source_generation,
                binding_id=binding.binding_id,
                exc=exc,
                external_write_started=True,
            )
            raise

        if isinstance(outcome, VectorJobResult):
            return outcome
        manifest, q_permit_id = outcome

        return self._complete_build_with_reconcile(
            job_id=job_id,
            lease_token=lease_token,
            build_id=build_id,
            source_generation=source_generation,
            binding_id=binding.binding_id,
            q_permit_id=q_permit_id,
            manifest_hash=manifest.manifest_hash,
        )
