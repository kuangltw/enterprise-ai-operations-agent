"""真實 PostgreSQL (0020) + 真實 Qdrant v1.13.6 (scoped prw JWT) 端對端整合測試（含 Initial 與 Rebuild）。"""
import os
from pathlib import Path
import secrets
import time
from urllib import error as urllib_error
from urllib import request as urllib_request
from uuid import uuid4

import jwt
import pytest
from sqlalchemy import create_engine, text
from test_vector_metadata_postgres import completed_source
from test_vector_processing_postgres import _insert_chunks
from test_vector_worker_claim_postgres import _accept_job, _register_worker

from src.embedding_provider import FakeEmbeddingProvider, ModelSpec
from src.qdrant_vector_store import QdrantCollectionConfig, QdrantStoreError, QdrantVectorStore
from src.vector_embedding_runner import FencedEmbeddingRunner, PersistentEmbeddingFenceStore
from src.vector_index_worker import VectorIndexWorker

pytestmark = pytest.mark.skipif(
    os.getenv("RUN_VECTOR_E2E_ISOLATED_TESTS") != "1",
    reason="需要一次性 0020 PostgreSQL + Qdrant v1.13.6 容器環境",
)


def _mint_scoped_jwt(secret: str, collection_name: str) -> str:
    return jwt.encode(
        {
            "exp": int(time.time()) + 3600,
            "access": [{"collection": collection_name, "access": "rw"}],
        },
        secret,
        algorithm="HS256",
    )


def test_vector_worker_initial_and_rebuild_e2e_with_real_qdrant(completed_source, tmp_path: Path):
    db_url = os.environ["DATABASE_URL"]
    qdrant_url = os.environ["QDRANT_URL"].rstrip("/")
    qdrant_admin_key = os.environ["QDRANT_ADMIN_KEY"]

    admin = create_engine(db_url)
    spec = ModelSpec(provider="fake", model="bge-m3-synthetic-1024", revision="rev-e2e-1", dimensions=1024)
    col_a = f"vec_{str(completed_source['tenant_id']).replace('-', '')}_{spec.spec_hash[:12]}"
    col_b = f"vec_{uuid4().hex}_{spec.spec_hash[:12]}"
    jwt_a = _mint_scoped_jwt(qdrant_admin_key, col_a)

    # 先以 admin key 建立兩租戶各自獨立 collection（模擬受控佈建）
    for col in (col_a, col_b):
        admin_store = QdrantVectorStore(
            base_url=qdrant_url,
            api_token=qdrant_admin_key,
            config=QdrantCollectionConfig(col, str(completed_source["tenant_id"]), spec.spec_hash, 1024, "Dot"),
        )
        admin_store.ensure_collection_verified(create_if_missing=True)

    rt_role = f"rt_e2e_{secrets.token_hex(4)}"
    vw_role = f"vw_e2e_{secrets.token_hex(4)}"
    with admin.begin() as db:
        assert db.scalar(text("SELECT version_num FROM alembic_version")) == "0020_vector_processing"
        _insert_chunks(db, completed_source, 4)
        db.exec_driver_sql(f"CREATE ROLE {rt_role} LOGIN IN ROLE agent_runtime")
        _register_worker(db, vw_role, completed_source["tenant_id"])
        _, job_initial, outcome_1, _ = _accept_job(
            db, rt_role, completed_source, kind="initial", model_hash=spec.spec_hash
        )
        assert outcome_1 == "accepted"

    worker_engine = create_engine(
        admin.url.set(username=vw_role, password="probe-password"),
        hide_parameters=True,
    )
    provider = FakeEmbeddingProvider(spec)
    fence = PersistentEmbeddingFenceStore(tmp_path / "fence")
    runner = FencedEmbeddingRunner(provider, fence)
    store_a = QdrantVectorStore(
        base_url=qdrant_url,
        api_token=jwt_a,
        config=QdrantCollectionConfig(col_a, str(completed_source["tenant_id"]), spec.spec_hash, 1024, "Dot"),
    )
    worker = VectorIndexWorker(
        db_engine=worker_engine,
        provider=provider,
        runner=runner,
        qdrant_store=store_a,
        embed_batch_size=2,
    )

    # 1. Initial 完整流程：2 批 embed -> manifest -> Qdrant write -> 逐點 float32 讀回對帳 -> complete_build
    res_initial = worker.process_job(job_initial)
    assert res_initial is not None
    assert res_initial.status == "completed"
    assert res_initial.head_version == 1

    # 2. 驗證 collection-scoped prw JWT 隔離：不可讀寫 col_b，也不可刪除 col_a
    req_b = urllib_request.Request(f"{qdrant_url}/collections/{col_b}", headers={"api-key": jwt_a}, method="GET")
    with pytest.raises(urllib_error.HTTPError) as exc_b:
        urllib_request.urlopen(req_b, timeout=5)
    assert exc_b.value.code == 403

    req_del = urllib_request.Request(f"{qdrant_url}/collections/{col_a}", headers={"api-key": jwt_a}, method="DELETE")
    with pytest.raises(urllib_error.HTTPError) as exc_del:
        urllib_request.urlopen(req_del, timeout=5)
    assert exc_del.value.code == 403

    # 3. 驗證發布隔離：documents.current_version 与 document_versions.indexing_status 維持未發布
    with admin.connect() as db:
        assert db.scalar(text("SELECT current_version FROM public.documents WHERE id=:d"), {"d": completed_source["document_id"]}) is None
        assert db.scalar(text("SELECT indexing_status FROM public.document_versions WHERE id=:v"), {"v": completed_source["version_id"]}) != "ready"

    # 4. Rebuild 流程：授權世代異動 -> 新 Session accept_rebuild -> 新 build_id -> head_version=2（不刪舊點）
    sess = uuid4()
    with admin.begin() as db:
        db.execute(
            text("UPDATE public.memberships SET role='viewer' WHERE tenant_id=:t AND user_id=:u"),
            {"t": completed_source["tenant_id"], "u": completed_source["actor_id"]},
        )
        db.execute(
            text("UPDATE public.memberships SET role='manager' WHERE tenant_id=:t AND user_id=:u"),
            {"t": completed_source["tenant_id"], "u": completed_source["actor_id"]},
        )
        db.execute(
            text("INSERT INTO public.sessions(id, user_id, expires_at) VALUES (:s, :u, clock_timestamp() + interval '1 hour')"),
            {"s": sess, "u": completed_source["actor_id"]},
        )
        _, job_rebuild, outcome_2, _ = _accept_job(
            db, rt_role, completed_source, kind="rebuild", model_hash=spec.spec_hash, session=sess
        )
        assert outcome_2 == "accepted"

    res_rebuild = worker.process_job(job_rebuild)
    assert res_rebuild is not None
    assert res_rebuild.status == "completed"
    assert res_rebuild.head_version == 2
    assert res_rebuild.build_id != res_initial.build_id

    # 確認 Qdrant col_a 同時保留 initial (4 points) 與 rebuild (4 points) 共 8 points（孤兒不自動刪除）
    info = store_a._request("GET", f"/collections/{col_a}")
    assert info["result"]["points_count"] == 8

    worker_engine.dispose()
    admin.dispose()
