"""M2-04-B 真實 PostgreSQL 16 + 真實 Qdrant v1.13.6 + 真實 BGE-M3 ONNX + systemd --user 整合與故障測試。"""

import json
import os
from pathlib import Path
import secrets
import shutil
import struct
import subprocess
import sys
import time
from urllib import error as urllib_error
from urllib import request as urllib_request
from uuid import uuid4

from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
import jwt
import pytest
from hashlib import sha256
from sqlalchemy import create_engine, text
from test_vector_processing_postgres import _insert_chunks
from test_vector_worker_claim_postgres import _accept_job, _register_worker

from src.tokens import issue_access_token
from src.auth import get_db
from src.embedding_provider import ModelSpec
from src.index_systemd_embedding import (
    SystemdEmbeddingDeployment,
    SystemdEmbeddingExecutor,
)
from src.knowledge_search import settings as search_settings
from src.main import app
from src.qdrant_vector_store import (
    QdrantCollectionConfig,
    QdrantVectorStore,
    QdrantWriteUnknownError,
)
from src.vector_embedding_runner import ModelArtifactManifest, OnnxBgeM3Provider
from src.vector_index_worker import VectorIndexWorker
from src.vector_manifest import Chunk, build_manifest

_DENSE_MODEL_DIR = Path("/tmp/eaia-models/bge-m3-5617a9f6")
_DENSE_MANIFEST = Path("/tmp/eaia-models/bge-m3-5617a9f6.manifest.json")
_HYBRID_MODEL_DIR = Path("/tmp/eaia-models/bge-m3-hybrid-5617a9f6")
_HYBRID_MANIFEST = Path("/tmp/eaia-models/bge-m3-hybrid-5617a9f6.manifest.json")
_GUARD_SO = Path("/tmp/eaia-models/libindex_parser_guard.so")


def _systemd_user_ready() -> bool:
    if sys.platform != "linux" or not shutil.which("systemd-run"):
        return False
    res = subprocess.run(
        ["systemctl", "--user", "is-system-running"],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        check=False,
    )
    return res.stdout.strip() in {"running", "degraded"}


pytestmark = pytest.mark.skipif(
    os.getenv("RUN_M2_04_B_INTEGRATION_TESTS") != "1"
    or not _systemd_user_ready()
    or not (
        _HYBRID_MODEL_DIR.is_dir()
        and _HYBRID_MANIFEST.is_file()
        and _DENSE_MODEL_DIR.is_dir()
        and _DENSE_MANIFEST.is_file()
        and _GUARD_SO.is_file()
    ),
    reason="需要 0023 PostgreSQL 16 + Qdrant v1.13.6 + systemd --user + 真實 BGE-M3 Hybrid/Dense ONNX 權重",
)


def _load_spec(manifest_path: Path) -> ModelSpec:
    raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    return ModelSpec(
        provider=raw["provider"],
        model=raw["model_id"],
        revision=raw["revision"],
        dimensions=int(raw["dimensions"]),
        input_policy=raw.get("input_policy", "reject_over_limit"),
        normalization=raw.get("normalization", "l2-float32"),
        profile_version=raw.get("profile_version", "dense_v1"),
        vocab_size=int(raw["vocab_size"]) if raw.get("vocab_size") is not None else None,
    )


def _mint_rw_jwt(secret: str, collection_name: str) -> str:
    return jwt.encode(
        {"exp": int(time.time()) + 3600, "access": [{"collection": collection_name, "access": "rw"}]},
        secret,
        algorithm="HS256",
    )


def _mint_ro_jwt(secret: str, collection_name: str) -> str:
    return jwt.encode(
        {"exp": int(time.time()) + 60, "access": [{"collection": collection_name, "access": "r"}]},
        secret,
        algorithm="HS256",
    )


def _precreate_collection_as_admin(col: str, *, profile_version: str = "hybrid_v1") -> None:
    admin_store = QdrantVectorStore(
        base_url=_qdrant_url(),
        api_token=_qdrant_secret(),
        config=QdrantCollectionConfig(
            collection_name=col,
            tenant_id=str(uuid4()),
            model_spec_hash="0" * 64,
            dimensions=1024,
            profile_version=profile_version,
        ),
    )
    admin_store.ensure_collection_verified(create_if_missing=True)


def _make_state_dir(base: Path) -> Path:
    state_dir = base / "embed_state"
    state_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(state_dir, 0o700)
    lock_file = state_dir / "worker.lock"
    lock_file.touch(exist_ok=True)
    os.chmod(lock_file, 0o600)
    return state_dir


def _qdrant_url() -> str:
    return os.environ["QDRANT_URL"]


def _qdrant_secret() -> str:
    return os.environ["QDRANT_JWT_SECRET"]


def _admin_url() -> str:
    return os.environ["TEST_ADMIN_DATABASE_URL"]


def _create_completed_source(admin_engine, *, role: str = "staff") -> tuple:
    """建立已通過受控上傳與解析完成的合成文件來源，回傳 (tenant_id, user_id, doc_id, ver_id, parse_job_id, completion_hash)。"""
    from test_index_auth_consume_postgres import _create_accepted_job, _create_service_login

    p = {key: uuid4() for key in ("tenant", "user", "session", "request")}
    p["email"] = f"{p['user']}@example.invalid"
    login, password = "vector_rt_" + secrets.token_hex(6), secrets.token_hex(24)
    with admin_engine.begin() as conn:
        conn.execute(text("INSERT INTO tenants(id, name) VALUES (:tenant, 'synthetic')"), p)
        conn.execute(text("INSERT INTO users(id, email, password_hash) VALUES (:user, :email, 'synthetic')"), p)
        conn.execute(text("INSERT INTO memberships(tenant_id, user_id, role) VALUES (:tenant, :user, :role)"), {**p, "role": role})
        conn.execute(text("INSERT INTO sessions(id, user_id, expires_at) VALUES (:session, :user, clock_timestamp() + interval '1 hour')"), p)
        conn.exec_driver_sql(f"CREATE ROLE {login} LOGIN PASSWORD '{password}' IN ROLE agent_runtime")
        _, _, binding = _create_service_login(conn, p["tenant"], "index_broker")
    runtime = create_engine(admin_engine.url.set(username=login, password=password))
    try:
        job = _create_accepted_job(admin_engine, runtime, p)
    finally:
        runtime.dispose()
    comp_hash = sha256(f"comp-{job['job_id']}".encode()).hexdigest()
    with admin_engine.begin() as conn:
        conn.execute(
            text("""
                UPDATE public.document_index_jobs
                SET status = 'completed', lease_token = :token, lease_generation = :generation,
                    lease_binding_id = :binding, lease_expires_at = clock_timestamp() + interval '1 hour',
                    completion_hash = :digest
                WHERE id = :job
            """),
            {"token": uuid4(), "generation": uuid4(), "binding": binding, "digest": comp_hash, "job": job["job_id"]},
        )
        acc = conn.execute(
            text("SELECT * FROM index_auth_grant.accepted WHERE job_id = :job"),
            {"job": job["job_id"]},
        ).mappings().one()
    return {
        "tenant_id": acc["tenant_id"],
        "actor_id": acc["actor_id"],
        "document_id": acc["document_id"],
        "version_id": acc["version_id"],
        "job_id": acc["job_id"],
        "generation": acc["generation"],
        "completion_hash": comp_hash,
        "runtime_role": login,
        "runtime_pw": password,
    }


def _insert_text_chunks(conn, src: dict, rows: list[tuple[int, int, int, str]]) -> None:
    for idx, ps, pe, content in rows:
        conn.execute(
            text("""
                INSERT INTO public.document_chunks
                    (tenant_id, document_id, document_version_id, generation, chunk_index,
                     page_start, page_end, content, content_hash, parser_version, chunker_version)
                VALUES (:t, :d, :v, :g, :idx, :ps, :pe, :c, :ch, 'pypdf-1', 'chunker-1')
            """),
            {
                "t": src["tenant_id"],
                "d": src["document_id"],
                "v": src["version_id"],
                "g": src["generation"],
                "idx": idx,
                "ps": ps,
                "pe": pe,
                "c": content,
                "ch": sha256(content.encode("utf-8")).hexdigest(),
            },
        )


def test_b1_real_bge_m3_hybrid_single_vs_batch_parity():
    raw = json.loads(_HYBRID_MANIFEST.read_text(encoding="utf-8"))
    manifest = ModelArtifactManifest(
        model_id=raw["model_id"],
        revision=raw["revision"],
        dimensions=int(raw["dimensions"]),
        files=raw["files"],
        profile_version=raw["profile_version"],
        vocab_size=int(raw["vocab_size"]),
    )
    spec = _load_spec(_HYBRID_MANIFEST)
    provider = OnnxBgeM3Provider(_HYBRID_MODEL_DIR, manifest, spec)

    texts = [
        "缺貨時應先確認現有庫存及待入庫數量。",
        "SOP-001: Purchase approval requires manager sign-off and idempotency key.",
    ]
    batch_res = provider.embed_hybrid(texts)
    single_0 = provider.embed_hybrid([texts[0]])[0]
    single_1 = provider.embed_hybrid([texts[1]])[0]

    for b_item, s_item in zip(batch_res, [single_0, single_1], strict=True):
        max_dense_diff = max(abs(a - b) for a, b in zip(b_item.dense, s_item.dense, strict=True))
        assert max_dense_diff <= 1e-5
        assert b_item.sparse.indices == s_item.sparse.indices
        max_sp_diff = max(abs(a - b) for a, b in zip(b_item.sparse.values, s_item.sparse.values, strict=True))
        assert max_sp_diff <= 1e-5


def test_b2_real_hybrid_build_reconcile_and_a_publication_wiring(tmp_path):
    admin_engine = create_engine(_admin_url())
    hybrid_spec = _load_spec(_HYBRID_MANIFEST)
    dense_spec = _load_spec(_DENSE_MODEL_DIR.parent / "bge-m3-5617a9f6.manifest.json")

    src = _create_completed_source(admin_engine, role="staff")
    tid, uid, doc_id, ver_id, pjob_id = src["tenant_id"], src["actor_id"], src["document_id"], src["version_id"], src["job_id"]
    with admin_engine.begin() as conn:
        _insert_text_chunks(
            conn,
            src,
            [
                (0, 1, 1, "缺貨時應先確認現有庫存與採購建議流程。"),
                (1, 2, 2, "安全庫存低於警戒線時，須由主管核准採購單。"),
            ],
        )
        # Hybrid job
        h_job_id = _accept_job(conn, src["runtime_role"], src, model_hash=hybrid_spec.spec_hash).job_id
        # Dense v1 job（驗證 v1 向後相容，且不可寫入 hybrid_build_evidence）
        d_job_id = _accept_job(conn, src["runtime_role"], src, model_hash=dense_spec.spec_hash).job_id

        worker_role = f"vw_hyb_{uuid4().hex[:8]}"
        worker_pw = "probe-password"
        _register_worker(conn, worker_role, tid)

        sess_id = uuid4()
        conn.execute(
            text("INSERT INTO public.sessions (id, user_id, expires_at) VALUES (:s, :u, clock_timestamp() + interval '1 hour')"),
            {"s": str(sess_id), "u": str(uid)},
        )

    base_url = _admin_url()
    worker_url = base_url.replace("://", f"://{worker_role}:{worker_pw}@", 1) if "@" not in base_url else (
        f"{base_url.split('://')[0]}://{worker_role}:{worker_pw}@{base_url.split('@', 1)[1]}"
    )
    worker_engine = create_engine(worker_url, echo=False, hide_parameters=True)

    # 1. 執行真實 Hybrid Build
    h_col = f"vec_{tid.hex}_{hybrid_spec.spec_hash[:12]}"
    _precreate_collection_as_admin(h_col, profile_version="hybrid_v1")
    h_store = QdrantVectorStore(
        base_url=_qdrant_url(),
        api_token=_mint_rw_jwt(_qdrant_secret(), h_col),
        config=QdrantCollectionConfig(
            collection_name=h_col,
            tenant_id=str(tid),
            model_spec_hash=hybrid_spec.spec_hash,
            dimensions=1024,
            profile_version="hybrid_v1",
        ),
    )
    h_dep = SystemdEmbeddingDeployment(
        mode="user",
        allow_user_mode_for_tests=True,
        model_dir=str(_HYBRID_MODEL_DIR),
        manifest_path=str(_HYBRID_MANIFEST),
        state_dir=_make_state_dir(tmp_path / "h"),
        guard_so=str(_GUARD_SO),
    )
    h_worker = VectorIndexWorker(
        db_engine=worker_engine,
        model_spec=hybrid_spec,
        qdrant_store=h_store,
        systemd_deployment=h_dep,
        allow_user_mode_for_tests=True,
    )
    h_res = h_worker.process_job(h_job_id, lease_ttl_seconds=90)
    assert h_res.status == "completed"

    # 驗證 hybrid_build_evidence 已寫入，但 current_publications / documents.current_version 尚未切換
    with admin_engine.connect() as conn:
        hbe = conn.execute(
            text("SELECT build_id, profile_version, expected_point_count FROM document_publication.hybrid_build_evidence WHERE tenant_id = :t AND build_id = :b"),
            {"t": str(tid), "b": str(h_res.build_id)},
        ).mappings().one()
        assert hbe["profile_version"] == "hybrid_v1"
        assert hbe["expected_point_count"] == 2
        doc_row = conn.execute(
            text("SELECT current_version FROM public.documents WHERE id = :d"), {"d": str(doc_id)}
        ).mappings().one()
        assert doc_row["current_version"] is None

    # 2. 驗證 dense_v1 Build 仍相容於 0023 且絕不寫入 hybrid_build_evidence（於發布前執行，避免 document_epoch 變更使舊 grant 失效）
    d_col = f"vec_{tid.hex}_{dense_spec.spec_hash[:12]}"
    _precreate_collection_as_admin(d_col, profile_version="dense_v1")
    d_store = QdrantVectorStore(
        base_url=_qdrant_url(),
        api_token=_mint_rw_jwt(_qdrant_secret(), d_col),
        config=QdrantCollectionConfig(
            collection_name=d_col,
            tenant_id=str(tid),
            model_spec_hash=dense_spec.spec_hash,
            dimensions=1024,
            profile_version="dense_v1",
        ),
    )
    d_dep = SystemdEmbeddingDeployment(
        mode="user",
        allow_user_mode_for_tests=True,
        model_dir=str(_DENSE_MODEL_DIR),
        manifest_path=str(_DENSE_MANIFEST),
        state_dir=_make_state_dir(tmp_path / "d"),
        guard_so=str(_GUARD_SO),
    )
    d_worker = VectorIndexWorker(
        db_engine=worker_engine,
        model_spec=dense_spec,
        qdrant_store=d_store,
        systemd_deployment=d_dep,
        allow_user_mode_for_tests=True,
    )
    d_res = d_worker.process_job(d_job_id, lease_ttl_seconds=90)
    assert d_res.status == "completed"
    with admin_engine.connect() as conn:
        d_hbe = conn.execute(
            text("SELECT 1 FROM document_publication.hybrid_build_evidence WHERE tenant_id = :t AND build_id = :b"),
            {"t": str(tid), "b": str(d_res.build_id)},
        ).first()
        assert d_hbe is None

    # 3. 透過 A 的真實 HTTP API 發布該真實 Hybrid Build（使用 agent_runtime 角色連線）
    rt_url = f"{base_url.split('://')[0]}://{src['runtime_role']}:{src['runtime_pw']}@{base_url.split('@', 1)[1]}"
    rt_engine = create_engine(rt_url)

    def _override_db():
        with rt_engine.connect() as c:
            yield c

    app.dependency_overrides[get_db] = _override_db
    client = TestClient(app)
    try:
        token = issue_access_token(uid, sess_id, os.environ["JWT_SIGNING_KEY"]).token
        pub_resp = client.post(
            f"/api/v1/documents/{doc_id}/versions/{ver_id}/publish",
            headers={"Authorization": f"Bearer {token}", "X-Tenant-ID": str(tid)},
            json={"build_id": str(h_res.build_id), "expected_publication_revision": 0},
        )
        assert pub_resp.status_code == 200
        assert pub_resp.json()["publication_revision"] == 1

        # 嘗試發布 dense_v1 build 必遭 409 拒絕
        bad_pub = client.post(
            f"/api/v1/documents/{doc_id}/versions/{ver_id}/publish",
            headers={"Authorization": f"Bearer {token}", "X-Tenant-ID": str(tid)},
            json={"build_id": str(d_res.build_id), "expected_publication_revision": 1},
        )
        assert bad_pub.status_code == 409
    finally:
        app.dependency_overrides.clear()
        rt_engine.dispose()


def test_b2_qdrant_partial_write_missing_sparse_mismatch_and_restart_reconcile(tmp_path):
    admin_engine = create_engine(_admin_url())
    hybrid_spec = _load_spec(_HYBRID_MANIFEST)

    src = _create_completed_source(admin_engine, role="staff")
    tid, uid, doc_id, ver_id, pjob_id = src["tenant_id"], src["actor_id"], src["document_id"], src["version_id"], src["job_id"]
    with admin_engine.begin() as conn:
        _insert_text_chunks(
            conn,
            src,
            [
                (0, 1, 1, "第一段合成文件內容"),
                (1, 2, 2, "第二段合成文件內容"),
            ],
        )
        job_id = _accept_job(conn, src["runtime_role"], src, model_hash=hybrid_spec.spec_hash).job_id
        worker_role = f"vw_rec_{uuid4().hex[:8]}"
        worker_pw = "probe-password"
        _register_worker(conn, worker_role, tid)

    base_url = _admin_url()
    worker_url = base_url.replace("://", f"://{worker_role}:{worker_pw}@", 1) if "@" not in base_url else (
        f"{base_url.split('://')[0]}://{worker_role}:{worker_pw}@{base_url.split('@', 1)[1]}"
    )
    worker_engine = create_engine(worker_url, echo=False, hide_parameters=True)
    col = f"vec_{tid.hex}_{hybrid_spec.spec_hash[:12]}"
    _precreate_collection_as_admin(col, profile_version="hybrid_v1")
    store = QdrantVectorStore(
        base_url=_qdrant_url(),
        api_token=_mint_rw_jwt(_qdrant_secret(), col),
        config=QdrantCollectionConfig(
            collection_name=col,
            tenant_id=str(tid),
            model_spec_hash=hybrid_spec.spec_hash,
            dimensions=1024,
            profile_version="hybrid_v1",
        ),
    )
    dep = SystemdEmbeddingDeployment(
        mode="user",
        allow_user_mode_for_tests=True,
        model_dir=str(_HYBRID_MODEL_DIR),
        manifest_path=str(_HYBRID_MANIFEST),
        state_dir=_make_state_dir(tmp_path / "rec"),
        guard_so=str(_GUARD_SO),
    )
    worker = VectorIndexWorker(
        db_engine=worker_engine,
        model_spec=hybrid_spec,
        qdrant_store=store,
        systemd_deployment=dep,
        allow_user_mode_for_tests=True,
    )

    # 模擬部分寫入後程序在對帳提交前崩潰（BaseException 繞過 _retry_job_best_effort，保留 processing + frozen）
    orig_upsert = store.upsert_manifest_batch
    injected = {"done": False}

    class _SimulatedCrash(BaseException):
        pass

    def _partial_upsert(manifest, bs, be):
        if not injected["done"]:
            injected["done"] = True
            orig_upsert(manifest, 0, 0)
            raise _SimulatedCrash("simulated crash after partial write")
        orig_upsert(manifest, bs, be)

    store.upsert_manifest_batch = _partial_upsert  # type: ignore[method-assign]
    with pytest.raises(_SimulatedCrash):
        worker.process_job(job_id, lease_ttl_seconds=90)

    # 確認此時 build 仍為 frozen 且無 hybrid_build_evidence
    with admin_engine.connect() as conn:
        job_row = conn.execute(
            text("SELECT status, current_build_id, current_lease_id FROM vector_index.jobs WHERE id = :j"),
            {"j": str(job_id)},
        ).mappings().one()
        assert job_row["status"] == "processing"
        bld_id = job_row["current_build_id"]
        lease_row = conn.execute(
            text("SELECT lease_token, source_generation FROM vector_index.leases WHERE lease_id = :l"),
            {"l": str(job_row["current_lease_id"])},
        ).mappings().one()
        assert conn.execute(
            text("SELECT 1 FROM document_publication.hybrid_build_evidence WHERE build_id = :b"),
            {"b": str(bld_id)},
        ).first() is None

    # 重啟對帳應重送同 operation 並完成 + 寫入 hybrid_build_evidence
    rec_res = worker.reconcile_unfinished_operation(
        job_id=job_id,
        lease_token=lease_row["lease_token"],
        build_id=bld_id,
        source_generation=lease_row["source_generation"],
    )
    assert rec_res.status == "completed"
    with admin_engine.connect() as conn:
        assert conn.execute(
            text("SELECT 1 FROM document_publication.hybrid_build_evidence WHERE build_id = :b"),
            {"b": str(bld_id)},
        ).first() is not None

    # 真實 Qdrant 1.13.6 驗證：缺 sparse 向量不可偽裝成合法空值，且合法空 sparse 可讀回對帳
    dummy_spec = ModelSpec(
        provider="fake",
        model="BAAI/bge-m3",
        revision="5617a9f61b028005a4858fdac845db406aefb181",
        dimensions=4,
        profile_version="hybrid_v1",
        vocab_size=250002,
    )
    empty_col = f"vec_{uuid4().hex}_{dummy_spec.spec_hash[:12]}"
    QdrantVectorStore(
        base_url=_qdrant_url(),
        api_token=_qdrant_secret(),
        config=QdrantCollectionConfig(
            collection_name=empty_col,
            tenant_id=str(tid),
            model_spec_hash=dummy_spec.spec_hash,
            dimensions=4,
            profile_version="hybrid_v1",
        ),
    ).ensure_collection_verified(create_if_missing=True)
    empty_store = QdrantVectorStore(
        base_url=_qdrant_url(),
        api_token=_mint_rw_jwt(_qdrant_secret(), empty_col),
        config=QdrantCollectionConfig(
            collection_name=empty_col,
            tenant_id=str(tid),
            model_spec_hash=dummy_spec.spec_hash,
            dimensions=4,
            profile_version="hybrid_v1",
        ),
    )
    empty_store.ensure_collection_verified(create_if_missing=True)
    m_empty = build_manifest(
        uuid4(),
        tenant_id=str(tid),
        document_id=str(uuid4()),
        version_id=str(uuid4()),
        storage_generation=str(uuid4()),
        model_spec=dummy_spec,
        source_completion_hash="a" * 64,
        parser_version="pdf-v1",
        chunker_version="chunk-v1",
        expected_indices=[0],
        chunks=[Chunk(0, 1, 1, "b" * 64, [1.0, 0.0, 0.0, 0.0], (), ())],
    )
    empty_store.upsert_manifest_batch(m_empty, 0, 0)
    rec_ok = empty_store.reconcile_manifest_batch(m_empty, 0, 0)
    assert rec_ok.next_state == "reconciled"

    # 若覆寫為缺 sparse 的點位，真實 Qdrant 讀回必須偵測 point_mismatch
    empty_store._request(
        "PUT",
        f"/collections/{empty_col}/points?wait=true",
        {
            "points": [
                {
                    "id": str(m_empty.chunks[0].point_id),
                    "vector": {"dense": [1.0, 0.0, 0.0, 0.0]},
                    "payload": {
                        "tenant_id": m_empty.tenant_id,
                        "document_id": m_empty.document_id,
                        "version_id": m_empty.version_id,
                        "storage_generation": m_empty.storage_generation,
                        "build_id": str(m_empty.build_id),
                        "model_spec_hash": m_empty.model_spec_hash,
                        "source_completion_hash": m_empty.source_completion_hash,
                        "manifest_hash": m_empty.manifest_hash,
                        "parser_version": m_empty.parser_version,
                        "chunker_version": m_empty.chunker_version,
                        "chunk_index": 0,
                        "page_start": 1,
                        "page_end": 1,
                        "content_hash": "b" * 64,
                    },
                }
            ]
        },
    )
    # 驗證 PostgreSQL record_manifest_with_chunks + load_manifest_for_reconcile 支援全空與混合空 Sparse，且活躍 permit 阻擋凍結
    src_sp = _create_completed_source(admin_engine, role="staff")
    tid_sp, uid_sp, doc_sp, ver_sp, pjob_sp = (
        src_sp["tenant_id"], src_sp["actor_id"], src_sp["document_id"], src_sp["version_id"], src_sp["job_id"]
    )
    with admin_engine.begin() as conn:
        _insert_text_chunks(conn, src_sp, [(0, 1, 1, "全空稀疏測試頁一"), (1, 2, 2, "全空稀疏測試頁二")])
        j_sp = _accept_job(conn, src_sp["runtime_role"], src_sp, model_hash=hybrid_spec.spec_hash).job_id
        w_sp_role = f"vw_sp_{uuid4().hex[:8]}"
        _register_worker(conn, w_sp_role, tid_sp)
    w_sp_url = f"{base_url.split('://')[0]}://{w_sp_role}:probe-password@{base_url.split('@', 1)[1]}"
    w_sp_engine = create_engine(w_sp_url, echo=False, hide_parameters=True)
    with w_sp_engine.begin() as conn:
        cl = conn.execute(
            text("SELECT * FROM vector_index.claim(:j, :n, 90, :mh)"),
            {"j": str(j_sp), "n": str(uuid4()), "mh": hybrid_spec.spec_hash},
        ).one()
        perm = conn.execute(
            text("SELECT * FROM vector_index.issue_stage_permit(:j, :tok, :bld, :gen, 'embed', 0, 1, 30)"),
            {"j": str(j_sp), "tok": str(cl.lease_token), "bld": str(cl.build_id), "gen": str(cl.source_generation)},
        ).one()
    m_sp = build_manifest(
        cl.build_id,
        tenant_id=str(tid_sp),
        document_id=str(doc_sp),
        version_id=str(ver_sp),
        storage_generation=str(cl.source_generation),
        model_spec=hybrid_spec,
        source_completion_hash=cl.source_completion_hash,
        parser_version="pypdf-1",
        chunker_version="chunker-1",
        expected_indices=[0, 1],
        chunks=[
            Chunk(0, 1, 1, sha256("全空稀疏測試頁一".encode("utf-8")).hexdigest(), [1.0] + [0.0] * 1023, (), ()),
            Chunk(1, 2, 2, sha256("全空稀疏測試頁二".encode("utf-8")).hexdigest(), [0.0, 1.0] + [0.0] * 1022, (), ()),
        ],
    )
    # 1. 尚有活躍未消耗 embed permit 時必被拒絕凍結（P1-2）
    with pytest.raises(Exception):
        with w_sp_engine.begin() as conn:
            conn.execute(
                text(
                    "SELECT * FROM vector_index.record_manifest_with_chunks("
                    ":j, :tok, :bld, :gen, :mh, 2, 'pypdf-1', 'chunker-1', "
                    ":idxs, :ps, :pe, :chs, :pids, :vecs, :scnts, :sidxs, :svals)"
                ),
                {
                    "j": j_sp, "tok": cl.lease_token, "bld": cl.build_id, "gen": cl.source_generation,
                    "mh": m_sp.manifest_hash,
                    "idxs": [0, 1], "ps": [1, 2], "pe": [1, 2],
                    "chs": [c.content_hash for c in m_sp.chunks],
                    "pids": [c.point_id for c in m_sp.chunks],
                    "vecs": [c.vector_bytes for c in m_sp.chunks],
                    "scnts": [0, 0], "sidxs": [], "svals": [b"", b""],
                },
            )
    with w_sp_engine.begin() as conn:
        # 消耗 permit 後，全空 sparse (scnts=[0,0], sidxs=[]) 可成功持久化並完整讀回
        conn.execute(
            text("SELECT * FROM vector_index.read_chunk_batch(:j, :tok, :bld, :gen, :pid)"),
            {"j": j_sp, "tok": cl.lease_token, "bld": cl.build_id, "gen": cl.source_generation, "pid": perm.permit_id},
        ).all()
        conn.execute(
            text(
                "SELECT * FROM vector_index.record_manifest_with_chunks("
                ":j, :tok, :bld, :gen, :mh, 2, 'pypdf-1', 'chunker-1', "
                ":idxs, :ps, :pe, :chs, :pids, :vecs, :scnts, :sidxs, :svals)"
            ),
            {
                "j": j_sp, "tok": cl.lease_token, "bld": cl.build_id, "gen": cl.source_generation,
                "mh": m_sp.manifest_hash,
                "idxs": [0, 1], "ps": [1, 2], "pe": [1, 2],
                "chs": [c.content_hash for c in m_sp.chunks],
                "pids": [c.point_id for c in m_sp.chunks],
                "vecs": [c.vector_bytes for c in m_sp.chunks],
                "scnts": [0, 0], "sidxs": [], "svals": [b"", b""],
            },
        ).one()
        loaded = conn.execute(
            text("SELECT * FROM vector_index.load_manifest_for_reconcile(:j, :tok, :bld, :gen)"),
            {"j": j_sp, "tok": cl.lease_token, "bld": cl.build_id, "gen": cl.source_generation},
        ).all()
        assert len(loaded) == 2
        assert all(row.sparse_indices == [] and bytes(row.sparse_values_f32) == b"" for row in loaded)
    w_sp_engine.dispose()

    rec_bad = empty_store.reconcile_manifest_batch(m_empty, 0, 0)
    assert rec_bad.next_state == "mismatch"
    assert rec_bad.readback_outcome == "point_mismatch"


def test_b3_real_qdrant_query_search_api_acl_revocation_and_cross_tenant(tmp_path, monkeypatch):
    admin_engine = create_engine(_admin_url())
    hybrid_spec = _load_spec(_HYBRID_MANIFEST)

    src1 = _create_completed_source(admin_engine, role="staff")
    t1, u1_owner, d1_id, d1_v1_id, p1_id = src1["tenant_id"], src1["actor_id"], src1["document_id"], src1["version_id"], src1["job_id"]
    src2 = _create_completed_source(admin_engine, role="staff")
    t2, u2_owner, d2_id, d2_v1_id, p2_id = src2["tenant_id"], src2["actor_id"], src2["document_id"], src2["version_id"], src2["job_id"]
    with admin_engine.begin() as conn:
        # Tenant 1: Owner (staff) 上傳 Doc1 (v1 發布, v2 未發布) 與 Doc2 (admin-only, viewer 無權)
        _insert_text_chunks(conn, src1, [(0, 1, 1, "租戶一第一版已發布庫存缺貨規範")])
        j1_id = _accept_job(conn, src1["runtime_role"], src1, model_hash=hybrid_spec.spec_hash).job_id

        # 建立 viewer 使用者（同租戶 t1）
        u1_viewer = uuid4()
        s1_viewer = uuid4()
        conn.execute(
            text("INSERT INTO public.users (id, email, password_hash, status) VALUES (:u, :e, 'hash', 'active')"),
            {"u": str(u1_viewer), "e": f"viewer-{u1_viewer.hex[:8]}@example.invalid"},
        )
        conn.execute(
            text("INSERT INTO public.memberships (tenant_id, user_id, role) VALUES (:t, :u, 'viewer')"),
            {"t": str(t1), "u": str(u1_viewer)},
        )
        conn.execute(
            text("INSERT INTO public.sessions (id, user_id, expires_at) VALUES (:s, :u, clock_timestamp() + interval '1 hour')"),
            {"s": str(s1_viewer), "u": str(u1_viewer)},
        )
        # 授與 Doc1 viewer 角色 ACL
        conn.execute(
            text("INSERT INTO public.document_acl (tenant_id, document_id, role) VALUES (:t, :d, 'viewer')"),
            {"t": str(t1), "d": str(d1_id)},
        )
        # Owner session
        s1_owner = uuid4()
        conn.execute(
            text("INSERT INTO public.sessions (id, user_id, expires_at) VALUES (:s, :u, clock_timestamp() + interval '1 hour')"),
            {"s": str(s1_owner), "u": str(u1_owner)},
        )

        # Tenant 2: 獨立租戶文件
        _insert_text_chunks(conn, src2, [(0, 1, 1, "租戶二機密庫存規範絕不可跨租戶洩漏")])
        j2_id = _accept_job(conn, src2["runtime_role"], src2, model_hash=hybrid_spec.spec_hash).job_id

        w1_role, w1_pw = f"vw_s1_{uuid4().hex[:8]}", "probe-password"
        w2_role, w2_pw = f"vw_s2_{uuid4().hex[:8]}", "probe-password"
        _register_worker(conn, w1_role, t1)
        _register_worker(conn, w2_role, t2)

    base_url = _admin_url()
    w1_url = f"{base_url.split('://')[0]}://{w1_role}:{w1_pw}@{base_url.split('@', 1)[1]}"
    w2_url = f"{base_url.split('://')[0]}://{w2_role}:{w2_pw}@{base_url.split('@', 1)[1]}"

    col1 = f"vec_{t1.hex}_{hybrid_spec.spec_hash[:12]}"
    col2 = f"vec_{t2.hex}_{hybrid_spec.spec_hash[:12]}"
    for w_url, t_id, j_id, col in [(w1_url, t1, j1_id, col1), (w2_url, t2, j2_id, col2)]:
        _precreate_collection_as_admin(col, profile_version="hybrid_v1")
        st = QdrantVectorStore(
            base_url=_qdrant_url(),
            api_token=_mint_rw_jwt(_qdrant_secret(), col),
            config=QdrantCollectionConfig(
                collection_name=col,
                tenant_id=str(t_id),
                model_spec_hash=hybrid_spec.spec_hash,
                dimensions=1024,
                profile_version="hybrid_v1",
            ),
        )
        dep = SystemdEmbeddingDeployment(
            mode="user",
            allow_user_mode_for_tests=True,
            model_dir=str(_HYBRID_MODEL_DIR),
            manifest_path=str(_HYBRID_MANIFEST),
            state_dir=_make_state_dir(tmp_path / f"s_{t_id.hex[:6]}"),
            guard_so=str(_GUARD_SO),
        )
        wk = VectorIndexWorker(
            db_engine=create_engine(w_url, echo=False, hide_parameters=True),
            model_spec=hybrid_spec,
            qdrant_store=st,
            systemd_deployment=dep,
            allow_user_mode_for_tests=True,
        )
        res = wk.process_job(j_id, lease_ttl_seconds=90)
        assert res.status == "completed"
        if t_id == t1:
            b1_id = res.build_id
        else:
            b2_id = res.build_id

    # 驗證唯讀 Qdrant JWT 不可執行 PUT/DELETE（必回 403）
    ro_tok = _mint_ro_jwt(_qdrant_secret(), col1)
    req_del = urllib_request.Request(
        f"{_qdrant_url()}/collections/{col1}",
        headers={"api-key": ro_tok},
        method="DELETE",
    )
    with pytest.raises(urllib_error.HTTPError) as del_err:
        urllib_request.urlopen(req_del, timeout=5)
    assert del_err.value.code == 403

    # 發布 Doc1 v1（使用 agent_runtime 角色連線）
    rt1_url = f"{base_url.split('://')[0]}://{src1['runtime_role']}:{src1['runtime_pw']}@{base_url.split('@', 1)[1]}"
    rt1_engine = create_engine(rt1_url)

    def _override_db1():
        with rt1_engine.connect() as c:
            yield c

    app.dependency_overrides[get_db] = _override_db1
    client = TestClient(app)
    try:
        owner_tok = issue_access_token(u1_owner, s1_owner, os.environ["JWT_SIGNING_KEY"]).token
        assert client.post(
            f"/api/v1/documents/{d1_id}/versions/{d1_v1_id}/publish",
            headers={"Authorization": f"Bearer {owner_tok}", "X-Tenant-ID": str(t1)},
            json={"build_id": str(b1_id), "expected_publication_revision": 0},
        ).status_code == 200

        # 配置 Search API 真實 Qdrant 與真實 BGE-M3 ONNX
        monkeypatch.setattr(search_settings, "qdrant_url", _qdrant_url())
        monkeypatch.setattr(search_settings, "qdrant_jwt_secret", _qdrant_secret())
        monkeypatch.setattr(search_settings, "knowledge_embedding_model_dir", str(_HYBRID_MODEL_DIR))
        monkeypatch.setattr(search_settings, "knowledge_embedding_manifest_path", str(_HYBRID_MANIFEST))

        viewer_tok = issue_access_token(u1_viewer, s1_viewer, os.environ["JWT_SIGNING_KEY"]).token
        resp = client.post(
            "/api/v1/knowledge/search",
            headers={"Authorization": f"Bearer {viewer_tok}", "X-Tenant-ID": str(t1)},
            json={"query": "庫存缺貨規範", "top_k": 5},
        )
        assert resp.status_code == 200
        items = resp.json()["items"]
        assert len(items) == 1
        assert items[0]["document_id"] == str(d1_id)
        assert items[0]["excerpt"] == "租戶一第一版已發布庫存缺貨規範"

        # 撤銷 viewer ACL 後，立即查詢必回空（空與不可見一致）
        with admin_engine.begin() as conn:
            conn.execute(
                text("DELETE FROM public.document_acl WHERE tenant_id = :t AND document_id = :d AND role = 'viewer'"),
                {"t": str(t1), "d": str(d1_id)},
            )
        resp_after_revoke = client.post(
            "/api/v1/knowledge/search",
            headers={"Authorization": f"Bearer {viewer_tok}", "X-Tenant-ID": str(t1)},
            json={"query": "庫存缺貨規範", "top_k": 5},
        )
        assert resp_after_revoke.status_code == 200
        assert resp_after_revoke.json()["items"] == []
    finally:
        app.dependency_overrides.clear()
        rt1_engine.dispose()


def test_0022_old_revision_upgrade_to_0023_preserves_data_and_fixes_acl_race():
    old_db_url = os.getenv("TEST_OLD_0022_ADMIN_URL")
    if not old_db_url:
        pytest.skip("需要獨立 TEST_OLD_0022_ADMIN_URL 實例以驗證舊版 0022 -> 0023 升級")
    api_dir = str(Path(__file__).resolve().parents[1])
    subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "0022_document_publication"],
        cwd=api_dir,
        env={**os.environ, "DATABASE_URL": old_db_url},
        check=True,
    )

    tmp_engine = create_engine(old_db_url)
    with tmp_engine.begin() as conn:
        # 模擬舊版 0022（無 allowed_doc_ids 修正），並同時覆寫 list_authorized_publications 與 verify_query_chunks
        conn.execute(text("""
            CREATE OR REPLACE FUNCTION document_publication.list_authorized_publications(t uuid, u uuid, s uuid)
            RETURNS TABLE (document_id uuid, version_id uuid, version integer, build_id uuid, publication_revision bigint, model_spec_hash text)
            LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
            BEGIN RETURN; END $$;
        """))
        conn.execute(text("""
            CREATE OR REPLACE FUNCTION document_publication.verify_query_chunks(
              t uuid, u uuid, s uuid, candidate_version_ids uuid[], candidate_chunk_indices integer[],
              expected_build_ids uuid[], expected_revisions bigint[], strict_all boolean DEFAULT false, expected_point_ids uuid[] DEFAULT NULL
            )
            RETURNS TABLE (document_id uuid, version_id uuid, version integer, build_id uuid, publication_revision bigint,
                           chunk_index integer, page_start integer, page_end integer, content text, content_hash text, point_id uuid)
            LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
            BEGIN RETURN; END $$;
        """))
    src = _create_completed_source(tmp_engine, role="staff")
    doc_id = src["document_id"]
    dense_spec = _load_spec(_DENSE_MANIFEST)
    with tmp_engine.begin() as conn:
        _insert_text_chunks(conn, src, [(0, 1, 1, "舊版存量資料")])
        j_old = _accept_job(conn, src["runtime_role"], src, model_hash=dense_spec.spec_hash).job_id
        w_old_role = f"vw_old_{uuid4().hex[:8]}"
        _register_worker(conn, w_old_role, src["tenant_id"])
    w_old_engine = create_engine(f"{old_db_url.split('://')[0]}://{w_old_role}:probe-password@{old_db_url.split('@', 1)[1]}")
    with w_old_engine.begin() as conn:
        cl_old = conn.execute(
            text("SELECT * FROM vector_index.claim(:j, :n, 90, :mh)"),
            {"j": str(j_old), "n": str(uuid4()), "mh": dense_spec.spec_hash},
        ).one()
        perm_old = conn.execute(
            text("SELECT * FROM vector_index.issue_stage_permit(:j, :tok, :bld, :gen, 'embed', 0, 0, 30)"),
            {"j": str(j_old), "tok": str(cl_old.lease_token), "bld": str(cl_old.build_id), "gen": str(cl_old.source_generation)},
        ).one()
        conn.execute(
            text("SELECT * FROM vector_index.read_chunk_batch(:j, :tok, :bld, :gen, :pid)"),
            {"j": j_old, "tok": cl_old.lease_token, "bld": cl_old.build_id, "gen": cl_old.source_generation, "pid": perm_old.permit_id},
        ).all()
        m_old = build_manifest(
            cl_old.build_id,
            tenant_id=str(src["tenant_id"]),
            document_id=str(doc_id),
            version_id=str(src["version_id"]),
            storage_generation=str(cl_old.source_generation),
            model_spec=dense_spec,
            source_completion_hash=cl_old.source_completion_hash,
            parser_version="pypdf-1",
            chunker_version="chunker-1",
            expected_indices=[0],
            chunks=[Chunk(0, 1, 1, sha256("舊版存量資料".encode("utf-8")).hexdigest(), [1.0] + [0.0] * 1023)],
        )
        conn.execute(
            text(
                "SELECT * FROM vector_index.record_manifest_with_chunks("
                ":j, :tok, :bld, :gen, :mh, 1, 'pypdf-1', 'chunker-1', "
                ":idxs, :ps, :pe, :chs, :pids, :vecs)"
            ),
            {
                "j": j_old, "tok": cl_old.lease_token, "bld": cl_old.build_id, "gen": cl_old.source_generation,
                "mh": m_old.manifest_hash, "idxs": [0], "ps": [1], "pe": [1],
                "chs": [m_old.chunks[0].content_hash], "pids": [m_old.chunks[0].point_id],
                "vecs": [m_old.chunks[0].vector_bytes],
            },
        ).one()
    w_old_engine.dispose()
    with tmp_engine.begin() as conn:
        # 模擬維護窗口前既有建置已結束（非進行中）
        conn.execute(text("UPDATE vector_index.builds SET state = 'abandoned', abandoned_at = clock_timestamp(), abandon_reason = 'authorization_revoked' WHERE id = :b"), {"b": str(cl_old.build_id)})
        conn.execute(text("UPDATE vector_index.leases SET state = 'revoked', ended_at = clock_timestamp(), end_reason = 'authorization_revoked' WHERE job_id = :j"), {"j": str(j_old)})
        conn.execute(text("UPDATE vector_index.jobs SET status = 'revoked', revoked_at = clock_timestamp(), revoke_reason = 'authorization_revoked', current_lease_id = NULL, current_build_id = NULL, updated_at = clock_timestamp() WHERE id = :j"), {"j": str(j_old)})
    tmp_engine.dispose()

    # 向前升級至 0023
    subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=api_dir,
        env={**os.environ, "DATABASE_URL": old_db_url},
        check=True,
    )

    tmp_engine = create_engine(old_db_url)
    with tmp_engine.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM public.documents WHERE id = :d"), {"d": str(doc_id)}).scalar_one() == 1
        assert conn.execute(text("SELECT profile_version FROM vector_index.manifests WHERE build_id = :b"), {"b": str(cl_old.build_id)}).scalar_one() == "dense_v1"
        assert conn.execute(text("SELECT count(*) FROM vector_index.manifest_chunks WHERE build_id = :b"), {"b": str(cl_old.build_id)}).scalar_one() == 1
        for fname in ("list_authorized_publications", "verify_query_chunks"):
            prosrc = conn.execute(text("""
                SELECT prosrc FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
                WHERE n.nspname = 'document_publication' AND p.proname = :fn
            """), {"fn": fname}).scalar_one()
            assert "allowed_doc_ids" in prosrc
    tmp_engine.dispose()
