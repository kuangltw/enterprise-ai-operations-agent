"""單租戶向量索引 Worker 編排器：串接 0019 領用、0020 階段許可／區塊讀取／清單／對帳與 Qdrant 寫入。"""

from dataclasses import dataclass
import time
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import text
from sqlalchemy.engine import Engine

from .embedding_provider import EmbeddingProvider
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


class VectorIndexWorker:
    """以受控單租戶 DB 連線執行完整向量索引流程（不碰觸文件發布欄位）。"""

    def __init__(
        self,
        *,
        db_engine: Engine,
        provider: EmbeddingProvider,
        runner: FencedEmbeddingRunner,
        qdrant_store: QdrantVectorStore,
        parser_version: str = "pypdf-1",
        chunker_version: str = "chunker-1",
        embed_batch_size: int = 8,
    ) -> None:
        if not 1 <= embed_batch_size <= MAX_BATCH_CHUNKS:
            raise ValueError("invalid embed_batch_size")
        if (
            qdrant_store.config.model_spec_hash != provider.spec.spec_hash
            or qdrant_store.config.dimensions != provider.spec.dimensions
        ):
            raise ValueError("qdrant_store config does not match provider spec")
        self.db_engine = db_engine
        self.provider = provider
        self.runner = runner
        self.qdrant_store = qdrant_store
        self.parser_version = parser_version
        self.chunker_version = chunker_version
        self.embed_batch_size = embed_batch_size

    def process_job(self, job_id: UUID, *, lease_ttl_seconds: int = 120) -> VectorJobResult | None:
        if self.runner.fence_store.is_blocked():
            raise RuntimeError("embedding runner blocked by unreconciled fence")
        claim_nonce = uuid4()
        with self.db_engine.begin() as db:
            claimed = db.execute(
                text("SELECT * FROM vector_index.claim(:j, :n, :ttl)"),
                {"j": job_id, "n": claim_nonce, "ttl": lease_ttl_seconds},
            ).one_or_none()
        if claimed is None:
            return None
        if claimed.model_spec_hash != self.provider.spec.spec_hash:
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

        # 1. 分批申請 embed permit -> 讀取 Chunk -> 本機模型推論
        manifest_chunks: list[Chunk] = []
        next_idx = 0
        total_chunks: int | None = None
        while total_chunks is None or next_idx < total_chunks:
            batch_end = next_idx + self.embed_batch_size - 1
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

            try:
                vectors = self.runner.run_batch(
                    job_id=str(claimed.job_id),
                    build_id=str(claimed.build_id),
                    batch_start=permit.batch_start,
                    batch_end=permit.batch_end,
                    unit_name=f"vec-{claimed.build_id}-{permit.batch_start}",
                    texts=[r.content for r in rows],
                    hard_deadline_monotonic=time.monotonic() + max(1.0, (permit.expires_at - permit.issued_at).total_seconds() - 2.0),
                    reverify_before_release=lambda: True,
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

        # 2. 建立並凍結不可變 Manifest
        assert total_chunks is not None
        manifest = build_manifest(
            claimed.build_id,
            tenant_id=str(self.qdrant_store.config.tenant_id),
            document_id=str(claimed.document_id),
            version_id=str(claimed.version_id),
            storage_generation=str(claimed.source_generation),
            model_spec=self.provider.spec,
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
                if rec.next_state == "mismatch":
                    db.execute(
                        text("SELECT * FROM vector_index.retry_job(:j, :tok, :bld, :gen, 'permanent_error')"),
                        {
                            "j": claimed.job_id,
                            "tok": claimed.lease_token,
                            "bld": claimed.build_id,
                            "gen": claimed.source_generation,
                        },
                    )
                return VectorJobResult(claimed.job_id, claimed.build_id, rec.next_state, None, manifest.manifest_hash)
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
