"""M2-04-B 真實 PostgreSQL 16 + 真實 Qdrant v1.13.6 + 真實 BGE-M3 ONNX + systemd --user 整合與故障測試。"""

from contextlib import contextmanager
import json
import logging
import os
import tempfile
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


def test_b2_qdrant_partial_write_missing_sparse_mismatch_and_same_process_reconcile_after_simulated_crash(tmp_path):
    """B2 同一 Python 行程內的對帳測試（非跨行程重啟）。

    「崩潰」以拋出 BaseException 模擬，繞過 best-effort retry 而保留 processing/frozen 狀態；
    隨後直接在同一個 worker／store 物件上呼叫 `reconcile_unfinished_operation`。
    因此只覆蓋對帳邏輯與 DB／Qdrant 狀態可被接續，不覆蓋真正的行程終止、
    新行程重建 worker 由 `test_b2_new_python_process_reconciles_partial_write_from_persisted_state_only` 覆蓋；lease 逾時回收、SIGKILL 與 systemd 重啟仍未有測試。
    """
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

    # 同行程對帳（非跨行程重啟）應重送同 operation 並完成 + 寫入 hybrid_build_evidence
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


def test_b2_new_python_process_reconciles_partial_write_from_persisted_state_only(tmp_path):
    """B2 跨行程重啟：主行程製造部分寫入崩潰後，全新 Python 子行程只靠持久資料完成對帳。

    主行程在 Qdrant 只寫入第 0 個點後以 BaseException 模擬崩潰（保留 processing + frozen），
    隨即丟棄 worker／store／engine 物件。子行程是新的直譯器，僅取得 DATABASE_URL（Worker 受限角色）、
    QDRANT_URL、單一 collection 的 rw JWT（非主密鑰）與指向未完成 lease 的識別值；
    Manifest 與 operation 內容必須由 PostgreSQL 讀回。

    未涵蓋：真正以訊號終止既有 Worker、lease 逾時回收、systemd 單元重啟（此處僅模擬崩潰）。
    """
    admin_engine = create_engine(_admin_url())
    hybrid_spec = _load_spec(_HYBRID_MANIFEST)
    base_url = _admin_url()

    src = _create_completed_source(admin_engine, role="staff")
    tid, uid, doc_id, ver_id = src["tenant_id"], src["actor_id"], src["document_id"], src["version_id"]
    with admin_engine.begin() as conn:
        _insert_text_chunks(conn, src, [(0, 1, 1, "跨行程對帳第一段合成內容"), (1, 2, 2, "跨行程對帳第二段合成內容")])
        job_id = _accept_job(conn, src["runtime_role"], src, model_hash=hybrid_spec.spec_hash).job_id
        worker_role = f"vw_xp_{uuid4().hex[:8]}"
        _register_worker(conn, worker_role, tid)
        owner_session = uuid4()
        conn.execute(
            text("INSERT INTO public.sessions (id, user_id, expires_at) VALUES (:s, :u, clock_timestamp() + interval '1 hour')"),
            {"s": str(owner_session), "u": str(uid)},
        )

    worker_url = f"{base_url.split('://')[0]}://{worker_role}:probe-password@{base_url.split('@', 1)[1]}"
    worker_engine = create_engine(worker_url, echo=False, hide_parameters=True)
    col = f"vec_{tid.hex}_{hybrid_spec.spec_hash[:12]}"
    _precreate_collection_as_admin(col, profile_version="hybrid_v1")
    rw_token = _mint_rw_jwt(_qdrant_secret(), col)
    store = QdrantVectorStore(
        base_url=_qdrant_url(),
        api_token=rw_token,
        config=QdrantCollectionConfig(
            collection_name=col,
            tenant_id=str(tid),
            model_spec_hash=hybrid_spec.spec_hash,
            dimensions=1024,
            profile_version="hybrid_v1",
        ),
    )
    state_dir = _make_state_dir(tmp_path / "xp")
    worker = VectorIndexWorker(
        db_engine=worker_engine,
        model_spec=hybrid_spec,
        qdrant_store=store,
        systemd_deployment=SystemdEmbeddingDeployment(
            mode="user",
            allow_user_mode_for_tests=True,
            model_dir=str(_HYBRID_MODEL_DIR),
            manifest_path=str(_HYBRID_MANIFEST),
            state_dir=state_dir,
            guard_so=str(_GUARD_SO),
        ),
        allow_user_mode_for_tests=True,
    )

    class _SimulatedCrash(BaseException):
        pass

    orig_upsert = store.upsert_manifest_batch
    crashed = {"done": False}

    def _partial_upsert(manifest, bs, be):
        if not crashed["done"]:
            crashed["done"] = True
            orig_upsert(manifest, 0, 0)
            raise _SimulatedCrash("simulated crash after partial write")
        orig_upsert(manifest, bs, be)

    store.upsert_manifest_batch = _partial_upsert  # type: ignore[method-assign]
    with pytest.raises(_SimulatedCrash):
        worker.process_job(job_id, lease_ttl_seconds=90)

    def _qdrant_point_count() -> int:
        req = urllib_request.Request(
            f"{_qdrant_url()}/collections/{col}/points/count",
            data=json.dumps({"exact": True}).encode(),
            headers={"api-key": _qdrant_secret(), "Content-Type": "application/json"},
            method="POST",
        )
        with urllib_request.urlopen(req, timeout=10) as resp:
            return json.loads(resp.read().decode())["result"]["count"]

    with admin_engine.connect() as conn:
        job_row = conn.execute(
            text("SELECT status, current_build_id, current_lease_id FROM vector_index.jobs WHERE id = :j"),
            {"j": str(job_id)},
        ).mappings().one()
        assert job_row["status"] == "processing"
        build_id = job_row["current_build_id"]
        lease_row = conn.execute(
            text("SELECT lease_token, source_generation FROM vector_index.leases WHERE lease_id = :l"),
            {"l": str(job_row["current_lease_id"])},
        ).mappings().one()
        manifest_before = conn.execute(
            text("SELECT manifest_id, manifest_hash, expected_point_count FROM vector_index.manifests WHERE build_id = :b"),
            {"b": str(build_id)},
        ).mappings().one()
        ops_before = conn.execute(
            text("SELECT operation_id, manifest_hash, state FROM vector_index.operations WHERE job_id = :j ORDER BY batch_start, prepared_at"),
            {"j": str(job_id)},
        ).mappings().all()
        assert manifest_before["expected_point_count"] == 2
        assert ops_before, "崩潰前必須已持久化至少一筆 operation"
        assert all(row["state"] != "reconciled" for row in ops_before)
        assert all(row["manifest_hash"] == manifest_before["manifest_hash"] for row in ops_before)
        assert conn.execute(
            text("SELECT 1 FROM document_publication.hybrid_build_evidence WHERE build_id = :b"),
            {"b": str(build_id)},
        ).first() is None
    assert _qdrant_point_count() == 1, "崩潰時 Qdrant 只應有部分寫入的 1 個點"

    # 丟棄舊物件；之後的對帳不得依賴它們的記憶體狀態
    del worker, store, orig_upsert, _partial_upsert
    worker_engine.dispose()

    rt_engine = create_engine(
        f"{base_url.split('://')[0]}://{src['runtime_role']}:{src['runtime_pw']}@{base_url.split('@', 1)[1]}"
    )

    def _override_db():
        with rt_engine.connect() as c:
            yield c

    app.dependency_overrides[get_db] = _override_db
    try:
        client = TestClient(app)
        owner_tok = issue_access_token(uid, owner_session, os.environ["JWT_SIGNING_KEY"]).token

        def _publish():
            return client.post(
                f"/api/v1/documents/{doc_id}/versions/{ver_id}/publish",
                headers={"Authorization": f"Bearer {owner_tok}", "X-Tenant-ID": str(tid)},
                json={"build_id": str(build_id), "expected_publication_revision": 0},
            )

        # 發布閘門：對帳前未核驗，不得發布
        assert _publish().status_code == 409

        child_env = {
            "PATH": os.environ.get("PATH", ""),
            "HOME": os.environ.get("HOME", ""),
            "PYTHONPATH": str(Path(__file__).resolve().parents[1]),
            "PYTHONDONTWRITEBYTECODE": "1",
            "DATABASE_URL": worker_url,
            "QDRANT_URL": _qdrant_url(),
            "QDRANT_API_TOKEN": rw_token,
            **{k: os.environ[k] for k in ("XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS") if k in os.environ},
        }
        child_req = {
            "manifest_path": str(_HYBRID_MANIFEST),
            "model_dir": str(_HYBRID_MODEL_DIR),
            "guard_so": str(_GUARD_SO),
            "state_dir": str(state_dir),
            "collection": col,
            "tenant_id": str(tid),
            "job_id": str(job_id),
            "lease_token": str(lease_row["lease_token"]),
            "build_id": str(build_id),
            "source_generation": str(lease_row["source_generation"]),
        }
        proc = subprocess.run(
            [sys.executable, "-B", str(Path(__file__).with_name("m2_04_b_subprocess_helpers.py")), "reconcile"],
            input=json.dumps(child_req),
            env=child_env,
            cwd=tmp_path,
            capture_output=True,
            text=True,
            timeout=300,
        )
        assert proc.returncode == 0, f"子行程失敗：{proc.stdout[-400:]}"
        child = json.loads(proc.stdout.strip().splitlines()[-1])

        assert child["pid"] != os.getpid() and child["ppid"] == os.getpid()
        assert child["status"] == "completed"
        assert child["build_id"] == str(build_id)
        assert child["manifest_hash"] == manifest_before["manifest_hash"]

        with admin_engine.connect() as conn:
            manifest_after = conn.execute(
                text("SELECT manifest_id, manifest_hash FROM vector_index.manifests WHERE build_id = :b"),
                {"b": str(build_id)},
            ).mappings().one()
            ops_after = conn.execute(
                text("SELECT operation_id, manifest_hash, state FROM vector_index.operations WHERE job_id = :j"),
                {"j": str(job_id)},
            ).mappings().all()
            evidence = conn.execute(
                text("SELECT manifest_id, manifest_hash, expected_point_count FROM document_publication.hybrid_build_evidence WHERE build_id = :b"),
                {"b": str(build_id)},
            ).mappings().one()
        # Manifest 未被重建成別的內容；原 operation 仍在，且全部雜湊一致
        assert manifest_after["manifest_id"] == manifest_before["manifest_id"]
        assert manifest_after["manifest_hash"] == manifest_before["manifest_hash"]
        assert {r["operation_id"] for r in ops_before} <= {r["operation_id"] for r in ops_after}
        assert all(r["manifest_hash"] == manifest_before["manifest_hash"] for r in ops_after)
        assert any(r["state"] == "reconciled" for r in ops_after)
        assert evidence["manifest_hash"] == manifest_before["manifest_hash"]
        assert evidence["manifest_id"] == manifest_before["manifest_id"]
        assert evidence["expected_point_count"] == 2
        assert _qdrant_point_count() == 2, "對帳後 Qdrant 必須補齊 Manifest 宣告的全部點位"

        # 對帳核驗完成後才可發布
        assert _publish().status_code == 200
    finally:
        app.dependency_overrides.clear()
        rt_engine.dispose()


def test_b2_real_worker_missing_dense_mismatch_and_unknown_write_reconcile_rejects_publish(tmp_path):
    """B2 真實 PostgreSQL + Qdrant + Worker：缺 Dense、向量錯配與寫入回覆遺失對帳與發布拒絕。"""
    admin_engine = create_engine(_admin_url())
    hybrid_spec = _load_spec(_HYBRID_MANIFEST)
    base_url = _admin_url()

    def _run_fault_case(case_name: str, mode: str):
        src = _create_completed_source(admin_engine, role="staff")
        tid, uid, doc_id, ver_id = src["tenant_id"], src["actor_id"], src["document_id"], src["version_id"]
        with admin_engine.begin() as conn:
            _insert_text_chunks(conn, src, [(0, 1, 1, f"B2 故障對帳測試條文 {case_name}")])
            job_id = _accept_job(conn, src["runtime_role"], src, model_hash=hybrid_spec.spec_hash).job_id
            w_role = f"vw_b2_{case_name}_{uuid4().hex[:6]}"
            _register_worker(conn, w_role, tid)
            s_owner = uuid4()
            conn.execute(
                text("INSERT INTO public.sessions (id, user_id, expires_at) VALUES (:s, :u, clock_timestamp() + interval '1 hour')"),
                {"s": str(s_owner), "u": str(uid)},
            )

        w_url = f"{base_url.split('://')[0]}://{w_role}:probe-password@{base_url.split('@', 1)[1]}"
        w_engine = create_engine(w_url, echo=False, hide_parameters=True)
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
            state_dir=_make_state_dir(tmp_path / f"b2_{case_name}"),
            guard_so=str(_GUARD_SO),
        )
        worker = VectorIndexWorker(
            db_engine=w_engine,
            model_spec=hybrid_spec,
            qdrant_store=store,
            systemd_deployment=dep,
            allow_user_mode_for_tests=True,
        )

        orig_upsert = store.upsert_manifest_batch
        upsert_calls = {"count": 0}
        corrupted = {"done": False}

        class _SimulatedUnknownCrash(BaseException):
            pass

        def _wrapped_upsert(manifest, bs, be):
            upsert_calls["count"] += 1
            if mode == "unknown_write":
                orig_upsert(manifest, bs, be)
                raise _SimulatedUnknownCrash("simulated lost HTTP response / crash after write")
            orig_upsert(manifest, bs, be)
            if not corrupted["done"]:
                corrupted["done"] = True
                pt = manifest.chunks[0]
                base_payload = {
                    "tenant_id": manifest.tenant_id,
                    "document_id": manifest.document_id,
                    "version_id": manifest.version_id,
                    "storage_generation": manifest.storage_generation,
                    "build_id": str(manifest.build_id),
                    "model_spec_hash": manifest.model_spec_hash,
                    "source_completion_hash": manifest.source_completion_hash,
                    "manifest_hash": manifest.manifest_hash,
                    "parser_version": manifest.parser_version,
                    "chunker_version": manifest.chunker_version,
                    "chunk_index": pt.index,
                    "page_start": pt.page_start,
                    "page_end": pt.page_end,
                    "content_hash": pt.content_hash,
                }
                sparse_vals = list(struct.unpack(f"<{len(pt.sparse_indices or ())}f", pt.sparse_values_bytes or b""))
                if mode == "missing_dense":
                    # 僅保留 sparse 向量、刻意移除 dense 向量
                    vec_payload = {"sparse": {"indices": list(pt.sparse_indices or ()), "values": sparse_vals}}
                else:
                    # dense 第一維篡改為錯誤數值造成向量錯配
                    bad_dense = list(struct.unpack(f"<{len(pt.vector_bytes) // 4}f", pt.vector_bytes))
                    bad_dense[0] = -bad_dense[0] if bad_dense[0] != 0.0 else 0.5
                    vec_payload = {
                        "dense": bad_dense,
                        "sparse": {"indices": list(pt.sparse_indices or ()), "values": sparse_vals},
                    }
                store._request(
                    "PUT",
                    f"/collections/{col}/points?wait=true",
                    {"points": [{"id": str(pt.point_id), "vector": vec_payload, "payload": base_payload}]},
                )

        store.upsert_manifest_batch = _wrapped_upsert  # type: ignore[method-assign]

        rt_url = f"{base_url.split('://')[0]}://{src['runtime_role']}:{src['runtime_pw']}@{base_url.split('@', 1)[1]}"
        rt_engine = create_engine(rt_url)

        def _override_db():
            with rt_engine.connect() as c:
                yield c

        try:
            if mode == "unknown_write":
                with pytest.raises(_SimulatedUnknownCrash):
                    worker.process_job(job_id, lease_ttl_seconds=90)
            else:
                res = worker.process_job(job_id, lease_ttl_seconds=90)
            with admin_engine.connect() as conn:
                job_row = conn.execute(
                    text("SELECT status, current_build_id, current_lease_id, completed_build_id FROM vector_index.jobs WHERE id = :j"),
                    {"j": str(job_id)},
                ).mappings().one()
                if mode in ("missing_dense", "vector_mismatch"):
                    assert res.status == "mismatch"
                    assert job_row["status"] in ("failed", "retry_wait")
                    assert job_row["completed_build_id"] is None
                    op_row = conn.execute(
                        text("SELECT state, readback_outcome FROM vector_index.operations WHERE job_id = :j ORDER BY batch_start LIMIT 1"),
                        {"j": str(job_id)},
                    ).mappings().one()
                    assert op_row["state"] == "mismatch"
                    assert op_row["readback_outcome"] == "point_mismatch"
                    bld_id = res.build_id
                    assert conn.execute(
                        text("SELECT state FROM vector_index.builds WHERE id = :b"),
                        {"b": str(bld_id)},
                    ).scalar_one() == "abandoned"
                else:
                    # unknown_write 寫入後未收到回覆且尚未對帳 -> 保留 processing + frozen，未完成亦不可發布
                    assert job_row["status"] == "processing"
                    assert job_row["completed_build_id"] is None
                    bld_id = job_row["current_build_id"]
                    lease_row = conn.execute(
                        text("SELECT lease_token, source_generation FROM vector_index.leases WHERE lease_id = :l"),
                        {"l": str(job_row["current_lease_id"])},
                    ).mappings().one()

                # 未核驗／錯配時必無 hybrid_build_evidence 且 publish 必遭 409 拒絕
                assert conn.execute(
                    text("SELECT 1 FROM document_publication.hybrid_build_evidence WHERE build_id = :b"),
                    {"b": str(bld_id)},
                ).first() is None

            app.dependency_overrides[get_db] = _override_db
            client = TestClient(app)
            owner_tok = issue_access_token(uid, s_owner, os.environ["JWT_SIGNING_KEY"]).token
            pub_reject = client.post(
                f"/api/v1/documents/{doc_id}/versions/{ver_id}/publish",
                headers={"Authorization": f"Bearer {owner_tok}", "X-Tenant-ID": str(tid)},
                json={"build_id": str(bld_id), "expected_publication_revision": 0},
            )
            assert pub_reject.status_code == 409

            if mode == "unknown_write":
                # 同行程內接續對帳（非跨行程重啟；跨行程見專用測試）：應讀回原 Manifest 且不重送 upsert，完成後始可發布
                calls_before = upsert_calls["count"]
                rec_res = worker.reconcile_unfinished_operation(
                    job_id=job_id,
                    lease_token=lease_row["lease_token"],
                    build_id=bld_id,
                    source_generation=lease_row["source_generation"],
                )
                assert rec_res.status == "completed"
                assert upsert_calls["count"] == calls_before
                with admin_engine.connect() as conn:
                    assert conn.execute(
                        text("SELECT 1 FROM document_publication.hybrid_build_evidence WHERE build_id = :b"),
                        {"b": str(bld_id)},
                    ).first() is not None
                pub_ok = client.post(
                    f"/api/v1/documents/{doc_id}/versions/{ver_id}/publish",
                    headers={"Authorization": f"Bearer {owner_tok}", "X-Tenant-ID": str(tid)},
                    json={"build_id": str(bld_id), "expected_publication_revision": 0},
                )
                assert pub_ok.status_code == 200
        finally:
            app.dependency_overrides.clear()
            rt_engine.dispose()
            w_engine.dispose()

    _run_fault_case("miss_dense", "missing_dense")
    _run_fault_case("vec_mismatch", "vector_mismatch")
    _run_fault_case("unk_write", "unknown_write")


def _create_completed_doc_or_version_in_tenant(
    admin_engine,
    rt_engine,
    *,
    tenant_id,
    actor_id,
    session_id,
    runtime_role: str,
    runtime_pw: str,
    document_id=None,
) -> dict:
    """於既有租戶內建立新文件或既有文件之新版本，並完成模擬解析工作供 Hybrid Worker 領用。"""
    from io import BytesIO
    from sqlalchemy.orm import Session
    from src.document_uploads import UploadRequest, VersionUploadRequest, claim_upload, claim_version_upload, finish_upload
    from src.object_storage import prepare_pdf
    from test_index_auth_consume_postgres import _create_service_login

    pdf = prepare_pdf(BytesIO(b"%PDF-1.4\nsynthetic-m2-04-b-doc"))
    idem_key = uuid4()
    with Session(rt_engine) as db:
        if document_id is None:
            req = UploadRequest(
                tenant_id=tenant_id,
                user_id=actor_id,
                session_id=session_id,
                request_id=idem_key,
                title=f"doc-{idem_key.hex[:8]}",
                pdf=pdf,
            )
            att = claim_upload(db, req)
            finish_upload(db, req, att, verified=True)
            doc_id = att.document_id
        else:
            req_v = VersionUploadRequest(
                tenant_id=tenant_id,
                user_id=actor_id,
                session_id=session_id,
                document_id=document_id,
                request_id=idem_key,
                pdf=pdf,
            )
            att = claim_version_upload(db, req_v)
            finish_upload(db, req_v, att, verified=True)
            doc_id = document_id

    comp_hash = sha256(f"comp-{att.version_id}".encode()).hexdigest()
    with admin_engine.begin() as conn:
        _, _, binding = _create_service_login(conn, tenant_id, "index_broker")
        acc = conn.execute(
            text("SELECT * FROM index_auth_grant.accepted WHERE version_id = :v"),
            {"v": str(att.version_id)},
        ).mappings().one()
        conn.execute(
            text("""
                UPDATE public.document_index_jobs
                SET status = 'completed', lease_token = :token, lease_generation = :generation,
                    lease_binding_id = :binding, lease_expires_at = clock_timestamp() + interval '1 hour',
                    completion_hash = :digest
                WHERE id = :job
            """),
            {"token": uuid4(), "generation": uuid4(), "binding": binding, "digest": comp_hash, "job": acc["job_id"]},
        )
    return {
        "tenant_id": tenant_id,
        "actor_id": actor_id,
        "document_id": doc_id,
        "version_id": acc["version_id"],
        "job_id": acc["job_id"],
        "generation": acc["generation"],
        "completion_hash": comp_hash,
        "runtime_role": runtime_role,
        "runtime_pw": runtime_pw,
    }


_BROKER_ENV_PREFIX = "QDRANT_BROKER_"


def _proc_uid(pid: int) -> int:
    for line in Path(f"/proc/{pid}/status").read_text().splitlines():
        if line.startswith("Uid:"):
            return int(line.split()[2])  # effective uid
    raise RuntimeError("cannot read uid")


def _find_broker_child(sudo_pid: int, timeout: float = 5.0) -> int:
    """sudo 包一層時 Popen.pid 是 sudo；找出其子孫中實際執行 qdrant_token_broker 的行程。

    sudo 1.9 預設（use_pty）會先 fork 一個以 root 執行、cmdline 與 sudo 相同的 monitor 行程，
    Broker 才是 monitor 的子行程。因此不能只看「父行程為 sudo」，必須沿行程樹往下找，
    並排除 euid 為 0 的 sudo／monitor 行程（兩者 cmdline 同樣含 Broker 模組名稱）。
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        parents: dict[int, int] = {}
        cmds: dict[int, bytes] = {}
        for entry in Path("/proc").iterdir():
            if not entry.name.isdigit():
                continue
            try:
                stat_fields = (entry / "stat").read_text().rsplit(")", 1)[1].split()
                cmds[int(entry.name)] = (entry / "cmdline").read_bytes()
            except OSError:
                continue
            parents[int(entry.name)] = int(stat_fields[1])
        for pid, cmd in cmds.items():
            if b"src.qdrant_token_broker" not in cmd:
                continue
            ancestor, hops = parents.get(pid), 0
            while ancestor not in (None, 0, 1, sudo_pid) and hops < 8:
                ancestor, hops = parents.get(ancestor), hops + 1
            if ancestor != sudo_pid:
                continue
            try:
                if _proc_uid(pid) != 0:
                    return pid
            except (OSError, RuntimeError):
                continue
        time.sleep(0.05)
    raise TimeoutError("找不到 sudo 底下以非 root 執行的 Broker 行程")


@contextmanager
def _launch_token_broker(monkeypatch, *, secret: str, spec_hash: str, api_dir: str):
    """啟動獨立 Token Broker，產出 (socket_path, popen)。

    雙帳號模式（設定 M2_04_B_BROKER_RUN_AS_USER）：Broker 以另一 OS 帳號執行，
    並斷言測試行程無法讀取 Broker 的 /proc/<pid>/environ，作為帳號分離證據。
    三帳號模式（另設 M2_04_B_API_RUN_AS_USER）：socket 目錄群組設為 Broker 主要群組（0750），
    socket 0660，ALLOWED_PEER_UIDS 同時列入測試主行程與 API 帳號的 uid，
    讓測試主行程（維運者）與專用 API 帳號都能連線 Broker。
    單一帳號回歸模式（未設定）：Broker 與測試同帳號；僅以 monkeypatch 讓端點驗證看到不同的
    API euid。此模式「不證明帳號分離」，只保留 B3 其餘授權案例的回歸。
    """
    from src import knowledge_search
    from src.qdrant_token_broker import validate_trusted_broker_endpoint as real_validate

    run_as = os.getenv("M2_04_B_BROKER_RUN_AS_USER")
    api_run_as = os.getenv("M2_04_B_API_RUN_AS_USER")
    test_uid = os.geteuid()
    broker_env = {
        "PATH": os.environ.get("PATH", ""),
        "PYTHONPATH": api_dir,
        f"{_BROKER_ENV_PREFIX}JWT_SECRET": secret,
        f"{_BROKER_ENV_PREFIX}ALLOWED_MODEL_SPEC_HASHES": spec_hash,
    }
    sock_dir: str | None = None
    proc = None
    broker_pid = None

    def _as_user(*cmd, **kw):
        return subprocess.run(["sudo", "-n", "-u", run_as, *cmd], check=True, **kw)

    try:
        if run_as:
            broker_uid = int(subprocess.run(["id", "-u", run_as], check=True, capture_output=True, text=True).stdout)
            assert broker_uid != test_uid, "M2_04_B_BROKER_RUN_AS_USER 不可與測試帳號相同"
            sock_dir = _as_user("mktemp", "-d", "/tmp/eaia-qb-XXXXXX", capture_output=True, text=True).stdout.strip()
            _as_user("chmod", "0750", sock_dir)
            sock = Path(sock_dir) / "t.sock"
            # 目錄由 Broker 帳號建立並改為其主要群組（例如 eaia-qsock），0750 讓同群組成員可進入；
            # 測試主行程與 API 帳號須加入該群組才能連到 0660 的 socket。
            broker_group = _as_user("id", "-gn", capture_output=True, text=True).stdout.strip()
            _as_user("chgrp", broker_group, sock_dir)
            _as_user("chmod", "0750", sock_dir)
            allowed_uids = [test_uid]
            if api_run_as:
                api_uid = int(subprocess.run(["id", "-u", api_run_as], check=True, capture_output=True, text=True).stdout)
                assert api_uid not in (0, test_uid, broker_uid), "API 帳號不可是 root、測試帳號或 Broker 帳號"
                allowed_uids.append(api_uid)
            broker_env.update({
                f"{_BROKER_ENV_PREFIX}SOCKET_PATH": str(sock),
                f"{_BROKER_ENV_PREFIX}SOCKET_MODE": str(0o660),
                f"{_BROKER_ENV_PREFIX}ALLOWED_PEER_UIDS": ",".join(str(u) for u in allowed_uids),
            })
            keep = ",".join(sorted(k for k in broker_env if k.startswith(_BROKER_ENV_PREFIX)) + ["PYTHONPATH"])
            print(f"[B3] 雙帳號模式：Broker 以 {run_as}(uid={broker_uid}) 執行")
            proc = subprocess.Popen(
                ["sudo", "-n", "-u", run_as, f"--preserve-env={keep}", sys.executable, "-m", "src.qdrant_token_broker"],
                cwd=api_dir, env=broker_env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
            )
            monkeypatch.setattr(search_settings, "qdrant_token_broker_uid", broker_uid)
        else:
            sock_dir = tempfile.mkdtemp(prefix="eaia-qb-")
            sock = Path(sock_dir) / "t.sock"
            broker_env[f"{_BROKER_ENV_PREFIX}SOCKET_PATH"] = str(sock)
            msg = (
                "[B3] 單一帳號回歸模式：Broker 與測試同一 OS 帳號，以 monkeypatch 注入不同 API euid；"
                "此模式不證明帳號分離，只保留 B3 其餘授權案例的回歸"
            )
            print(msg)
            logging.getLogger(__name__).warning(msg)
            proc = subprocess.Popen(
                [sys.executable, "-m", "src.qdrant_token_broker"],
                cwd=api_dir, env=broker_env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
            )
            monkeypatch.setattr(search_settings, "qdrant_token_broker_uid", test_uid)
            monkeypatch.setattr(
                knowledge_search,
                "validate_trusted_broker_endpoint",
                lambda raw, trusted: real_validate(raw, trusted, api_euid=test_uid + 1),
            )

        deadline = time.monotonic() + 5.0
        while not sock.exists():
            if proc.poll() is not None:
                raise RuntimeError(f"QdrantTokenBroker exited early: {proc.stderr.read().decode()}")
            if time.monotonic() > deadline:
                raise TimeoutError("QdrantTokenBroker socket startup timed out")
            time.sleep(0.05)

        if run_as:
            broker_pid = _find_broker_child(proc.pid)
            assert _proc_uid(broker_pid) == broker_uid != test_uid
            assert os.stat(sock).st_uid == broker_uid
            with pytest.raises(PermissionError):
                Path(f"/proc/{broker_pid}/environ").read_bytes()
        yield sock, proc
    finally:
        try:
            if run_as:
                if broker_pid is not None:
                    subprocess.run(["sudo", "-n", "-u", run_as, "kill", "-TERM", str(broker_pid)], check=False)
            elif proc is not None:
                proc.terminate()
        finally:
            if proc is not None:
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    if run_as and broker_pid is not None:
                        subprocess.run(["sudo", "-n", "-u", run_as, "kill", "-KILL", str(broker_pid)], check=False)
                    proc.kill()
                    proc.wait(timeout=3)
            if sock_dir:
                if run_as:
                    subprocess.run(["sudo", "-n", "-u", run_as, "rm", "-rf", sock_dir], check=False)
                else:
                    shutil.rmtree(sock_dir, ignore_errors=True)


def test_b3_real_qdrant_query_search_api_acl_revocation_and_cross_tenant(tmp_path, monkeypatch):
    """B3/B4 真實整合：獨立 UDS Token Broker（設定 M2_04_B_BROKER_RUN_AS_USER 時為雙帳號並斷言 /proc environ 不可讀；未設定時為單一帳號回歸，不證明帳號分離）、未發布 v2、舊版 v1、無權 Doc2、偽候選、跨租戶、不取文與 DB 斷線 503。"""
    from sqlalchemy.orm import Session

    admin_engine = create_engine(_admin_url())
    hybrid_spec = _load_spec(_HYBRID_MANIFEST)
    base_url = _admin_url()

    src1 = _create_completed_source(admin_engine, role="staff")
    t1, u1_owner, d1_id, d1_v1_id = src1["tenant_id"], src1["actor_id"], src1["document_id"], src1["version_id"]
    src2 = _create_completed_source(admin_engine, role="staff")
    t2, u2_owner, d2_t2_id, d2_t2_v1_id = src2["tenant_id"], src2["actor_id"], src2["document_id"], src2["version_id"]

    with admin_engine.begin() as conn:
        _insert_text_chunks(conn, src1, [(0, 1, 1, "租戶一第一版已發布庫存缺貨規範")])
        j1_v1_id = _accept_job(conn, src1["runtime_role"], src1, model_hash=hybrid_spec.spec_hash).job_id

        # 同租戶 t1 的 viewer 與 admin
        u1_viewer, s1_viewer = uuid4(), uuid4()
        u1_admin, s1_admin = uuid4(), uuid4()
        for uid, sid, role, prefix in [
            (u1_viewer, s1_viewer, "viewer", "viewer"),
            (u1_admin, s1_admin, "admin", "admin"),
        ]:
            conn.execute(
                text("INSERT INTO public.users (id, email, password_hash, status) VALUES (:u, :e, 'hash', 'active')"),
                {"u": str(uid), "e": f"{prefix}-{uid.hex[:8]}@example.invalid"},
            )
            conn.execute(
                text("INSERT INTO public.memberships (tenant_id, user_id, role) VALUES (:t, :u, :r)"),
                {"t": str(t1), "u": str(uid), "r": role},
            )
            conn.execute(
                text("INSERT INTO public.sessions (id, user_id, expires_at) VALUES (:s, :u, clock_timestamp() + interval '1 hour')"),
                {"s": str(sid), "u": str(uid)},
            )

        # Doc1 僅授與 viewer 角色 ACL（Doc2 將為 admin-only）
        conn.execute(
            text("INSERT INTO public.document_acl (tenant_id, document_id, role) VALUES (:t, :d, 'viewer')"),
            {"t": str(t1), "d": str(d1_id)},
        )
        s1_owner = uuid4()
        conn.execute(
            text("INSERT INTO public.sessions (id, user_id, expires_at) VALUES (:s, :u, clock_timestamp() + interval '1 hour')"),
            {"s": str(s1_owner), "u": str(u1_owner)},
        )

        # Tenant 2 文件亦完成並將正式發布
        _insert_text_chunks(conn, src2, [(0, 1, 1, "租戶二已發布庫存缺貨規範絕不可跨租戶洩漏")])
        j2_id = _accept_job(conn, src2["runtime_role"], src2, model_hash=hybrid_spec.spec_hash).job_id
        s2_owner = uuid4()
        conn.execute(
            text("INSERT INTO public.sessions (id, user_id, expires_at) VALUES (:s, :u, clock_timestamp() + interval '1 hour')"),
            {"s": str(s2_owner), "u": str(u2_owner)},
        )

    rt1_url = f"{base_url.split('://')[0]}://{src1['runtime_role']}:{src1['runtime_pw']}@{base_url.split('@', 1)[1]}"
    rt1_engine = create_engine(rt1_url)
    rt2_url = f"{base_url.split('://')[0]}://{src2['runtime_role']}:{src2['runtime_pw']}@{base_url.split('@', 1)[1]}"
    rt2_engine = create_engine(rt2_url)

    # 實際建立同租戶 Doc2（admin-only，完成索引並發布）；v2 將於 v1 發布後才建立並索引以對齊 document_epoch
    src1_doc2 = _create_completed_doc_or_version_in_tenant(
        admin_engine, rt1_engine,
        tenant_id=t1, actor_id=u1_owner, session_id=s1_owner,
        runtime_role=src1["runtime_role"], runtime_pw=src1["runtime_pw"],
        document_id=None,
    )
    with admin_engine.begin() as conn:
        _insert_text_chunks(conn, src1_doc2, [(0, 1, 1, "租戶一管理員專用庫存缺貨規範機密條文")])
        j1_doc2_id = _accept_job(conn, src1["runtime_role"], src1_doc2, model_hash=hybrid_spec.spec_hash).job_id
        conn.execute(
            text("INSERT INTO public.document_acl (tenant_id, document_id, role) VALUES (:t, :d, 'admin')"),
            {"t": str(t1), "d": str(src1_doc2["document_id"])},
        )
        w1_role, w1_pw = f"vw_s1_{uuid4().hex[:8]}", "probe-password"
        w2_role, w2_pw = f"vw_s2_{uuid4().hex[:8]}", "probe-password"
        _register_worker(conn, w1_role, t1)
        _register_worker(conn, w2_role, t2)

    w1_url = f"{base_url.split('://')[0]}://{w1_role}:{w1_pw}@{base_url.split('@', 1)[1]}"
    w2_url = f"{base_url.split('://')[0]}://{w2_role}:{w2_pw}@{base_url.split('@', 1)[1]}"

    col1 = f"vec_{t1.hex}_{hybrid_spec.spec_hash[:12]}"
    col2 = f"vec_{t2.hex}_{hybrid_spec.spec_hash[:12]}"
    _precreate_collection_as_admin(col1, profile_version="hybrid_v1")
    _precreate_collection_as_admin(col2, profile_version="hybrid_v1")

    qdrant_secret = _qdrant_secret()

    def _run_worker(w_url: str, t_id, j_id, col: str, tag: str):
        st = QdrantVectorStore(
            base_url=_qdrant_url(),
            api_token=_mint_rw_jwt(qdrant_secret, col),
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
            state_dir=_make_state_dir(tmp_path / f"s_{tag}"),
            guard_so=str(_GUARD_SO),
        )
        w_eng = create_engine(w_url, echo=False, hide_parameters=True)
        try:
            wk = VectorIndexWorker(
                db_engine=w_eng,
                model_spec=hybrid_spec,
                qdrant_store=st,
                systemd_deployment=dep,
                allow_user_mode_for_tests=True,
            )
            res = wk.process_job(j_id, lease_ttl_seconds=90)
            assert res.status == "completed"
            return res.build_id
        finally:
            w_eng.dispose()

    b1_v1_id = _run_worker(w1_url, t1, j1_v1_id, col1, "t1v1")
    b1_doc2_id = _run_worker(w1_url, t1, j1_doc2_id, col1, "t1d2")
    b2_id = _run_worker(w2_url, t2, j2_id, col2, "t2v1")

    # 在 col1 寫入一個未發布之偽候選點位（挑戰 Qdrant prefetch 過濾）
    fake_cand_point = uuid4()
    QdrantVectorStore(
        base_url=_qdrant_url(),
        api_token=_mint_rw_jwt(_qdrant_secret(), col1),
        config=QdrantCollectionConfig(
            collection_name=col1,
            tenant_id=str(t1),
            model_spec_hash=hybrid_spec.spec_hash,
            dimensions=1024,
            profile_version="hybrid_v1",
        ),
    )._request(
        "PUT",
        f"/collections/{col1}/points?wait=true",
        {
            "points": [
                {
                    "id": str(fake_cand_point),
                    "vector": {"dense": [1.0] + [0.0] * 1023, "sparse": {"indices": [1, 2], "values": [1.0, 1.0]}},
                    "payload": {
                        "tenant_id": str(t1),
                        "document_id": str(uuid4()),
                        "version_id": str(uuid4()),
                        "build_id": str(uuid4()),
                        "chunk_index": 0,
                    },
                }
            ]
        },
    )

    # 以獨立 OS 子程序啟動 QdrantTokenBroker，主測試程序環境移除任何 Qdrant 主密鑰
    monkeypatch.delenv("QDRANT_JWT_SECRET", raising=False)
    monkeypatch.delenv("QDRANT_BROKER_JWT_SECRET", raising=False)
    api_dir = str(Path(__file__).resolve().parents[1])
    with _launch_token_broker(
        monkeypatch, secret=qdrant_secret, spec_hash=hybrid_spec.spec_hash, api_dir=api_dir
    ) as (broker_sock, broker_proc):
        try:
            monkeypatch.setattr(search_settings, "qdrant_url", _qdrant_url())
            monkeypatch.setattr(search_settings, "qdrant_token_broker_socket", str(broker_sock))
            monkeypatch.setattr(search_settings, "knowledge_embedding_model_dir", str(_HYBRID_MODEL_DIR))
            monkeypatch.setattr(search_settings, "knowledge_embedding_manifest_path", str(_HYBRID_MANIFEST))

            # 1. 取得 API 實際向 Broker 領用之 col1 唯讀憑證，直接向真實 Qdrant JWT_RBAC=true 驗證寫刪與跨租戶全部 403
            from src.knowledge_search import get_qdrant_search_store

            api_store_col1 = get_qdrant_search_store(t1, hybrid_spec.spec_hash)
            issued_ro_tok = api_store_col1._api_token
            for method, path, body in [
                ("PUT", f"/collections/{col1}/points?wait=true", {"points": []}),
                ("POST", f"/collections/{col1}/points/delete?wait=true", {"points": [str(fake_cand_point)]}),
                ("PUT", f"/collections/{col1}", {"vectors": {"dense": {"size": 1024, "distance": "Dot"}}}),
                ("DELETE", f"/collections/{col1}", None),
                ("GET", f"/collections/{col2}", None),
                ("POST", f"/collections/{col2}/points/query", {"limit": 1}),
            ]:
                req = urllib_request.Request(
                    f"{_qdrant_url()}{path}",
                    data=json.dumps(body).encode() if body is not None else None,
                    headers={"api-key": issued_ro_tok, **({"Content-Type": "application/json"} if body is not None else {})},
                    method=method,
                )
                with pytest.raises(urllib_error.HTTPError) as http_err:
                    urllib_request.urlopen(req, timeout=5)
                assert http_err.value.code == 403

            # GET /collections 在 Qdrant RBAC 下僅可列出已授權的 col1，絕不可洩漏 col2
            req_list = urllib_request.Request(f"{_qdrant_url()}/collections", headers={"api-key": issued_ro_tok}, method="GET")
            try:
                with urllib_request.urlopen(req_list, timeout=5) as resp_list:
                    cols_listed = [c["name"] for c in json.loads(resp_list.read().decode())["result"]["collections"]]
                    assert col2 not in cols_listed
                    assert set(cols_listed).issubset({col1})
            except urllib_error.HTTPError as list_err:
                assert list_err.code == 403

            # 2. 發布 Tenant 1 的 Doc1 v1、Doc2 (admin-only)，以及 Tenant 2 的 Doc_t2（Doc1 v2 維持未發布）
            def _override_db1():
                with rt1_engine.connect() as c:
                    yield c

            def _override_db2():
                with rt2_engine.connect() as c:
                    yield c

            app.dependency_overrides[get_db] = _override_db2
            c2 = TestClient(app)
            owner2_tok = issue_access_token(u2_owner, s2_owner, os.environ["JWT_SIGNING_KEY"]).token
            assert c2.post(
                f"/api/v1/documents/{d2_t2_id}/versions/{d2_t2_v1_id}/publish",
                headers={"Authorization": f"Bearer {owner2_tok}", "X-Tenant-ID": str(t2)},
                json={"build_id": str(b2_id), "expected_publication_revision": 0},
            ).status_code == 200

            app.dependency_overrides[get_db] = _override_db1
            client = TestClient(app)
            owner1_tok = issue_access_token(u1_owner, s1_owner, os.environ["JWT_SIGNING_KEY"]).token
            viewer1_tok = issue_access_token(u1_viewer, s1_viewer, os.environ["JWT_SIGNING_KEY"]).token
            admin1_tok = issue_access_token(u1_admin, s1_admin, os.environ["JWT_SIGNING_KEY"]).token

            r_pub_v1 = client.post(
                f"/api/v1/documents/{d1_id}/versions/{d1_v1_id}/publish",
                headers={"Authorization": f"Bearer {owner1_tok}", "X-Tenant-ID": str(t1)},
                json={"build_id": str(b1_v1_id), "expected_publication_revision": 0},
            )
            assert r_pub_v1.status_code == 200
            pub_v1_rev = r_pub_v1.json()["publication_revision"]
            assert client.post(
                f"/api/v1/documents/{src1_doc2['document_id']}/versions/{src1_doc2['version_id']}/publish",
                headers={"Authorization": f"Bearer {owner1_tok}", "X-Tenant-ID": str(t1)},
                json={"build_id": str(b1_doc2_id), "expected_publication_revision": 0},
            ).status_code == 200

            # 在 v1 發布完成後建立、接受並索引 v2（保留未發布狀態但具備最新 document_epoch 供後續升級發布）
            src1_v2 = _create_completed_doc_or_version_in_tenant(
                admin_engine, rt1_engine,
                tenant_id=t1, actor_id=u1_owner, session_id=s1_owner,
                runtime_role=src1["runtime_role"], runtime_pw=src1["runtime_pw"],
                document_id=d1_id,
            )
            with admin_engine.begin() as conn:
                _insert_text_chunks(conn, src1_v2, [(0, 1, 1, "租戶一第二版全新庫存缺貨規範升級內容")])
                j1_v2_id = _accept_job(conn, src1["runtime_role"], src1_v2, model_hash=hybrid_spec.spec_hash).job_id
            b1_v2_id = _run_worker(w1_url, t1, j1_v2_id, col1, "t1v2")

            # 包裝 verify_query_chunks 記錄傳入的 candidate_refs，證明禁止取文（非僅回應過濾）
            from src import knowledge_search as ks_mod

            orig_verify = ks_mod.verify_query_chunks
            seen_candidate_versions: list = []

            def _spy_verify(db, tenant_id, user_id, session_id, refs, *, strict_all=False):
                seen_candidate_versions.extend([r.version_id for r in refs])
                return orig_verify(db, tenant_id, user_id, session_id, refs, strict_all=strict_all)

            monkeypatch.setattr(ks_mod, "verify_query_chunks", _spy_verify)

            # 3. viewer 搜尋：只見 Doc1 v1；絕不見未發布 v2、admin-only Doc2、偽候選或 Tenant 2，亦不取文
            seen_candidate_versions.clear()
            r_v1 = client.post(
                "/api/v1/knowledge/search",
                headers={"Authorization": f"Bearer {viewer1_tok}", "X-Tenant-ID": str(t1)},
                json={"query": "庫存缺貨規範", "top_k": 10},
            )
            assert r_v1.status_code == 200
            assert [it["version_id"] for it in r_v1.json()["items"]] == [str(d1_v1_id)]
            assert src1_v2["version_id"] not in seen_candidate_versions
            assert src1_doc2["version_id"] not in seen_candidate_versions
            assert d2_t2_v1_id not in seen_candidate_versions

            # 4. admin 可查得 Doc2；viewer 查相同專用字詞時結果不得含 Doc2（可能仍回傳其他可見文件，並非必定為空）且不取 Doc2 文
            seen_candidate_versions.clear()
            r_viewer_doc2 = client.post(
                "/api/v1/knowledge/search",
                headers={"Authorization": f"Bearer {viewer1_tok}", "X-Tenant-ID": str(t1)},
                json={"query": "管理員專用庫存缺貨規範機密條文", "top_k": 5},
            )
            assert r_viewer_doc2.status_code == 200
            assert all(it["document_id"] != str(src1_doc2["document_id"]) for it in r_viewer_doc2.json()["items"])
            assert src1_doc2["version_id"] not in seen_candidate_versions

            r_admin_doc2 = client.post(
                "/api/v1/knowledge/search",
                headers={"Authorization": f"Bearer {admin1_tok}", "X-Tenant-ID": str(t1)},
                json={"query": "管理員專用庫存缺貨規範機密條文", "top_k": 5},
            )
            assert r_admin_doc2.status_code == 200
            assert any(it["document_id"] == str(src1_doc2["document_id"]) for it in r_admin_doc2.json()["items"])

            # 5. Tenant 2 搜尋僅見 Tenant 2 自己文件，絕不見 Tenant 1
            app.dependency_overrides[get_db] = _override_db2
            r_t2 = c2.post(
                "/api/v1/knowledge/search",
                headers={"Authorization": f"Bearer {owner2_tok}", "X-Tenant-ID": str(t2)},
                json={"query": "庫存缺貨規範", "top_k": 10},
            )
            assert r_t2.status_code == 200
            assert [it["document_id"] for it in r_t2.json()["items"]] == [str(d2_t2_id)]

            # 6. 發布 Doc1 v2 後：v1 成為舊版，搜尋絕不再見也不再取 v1 文
            app.dependency_overrides[get_db] = _override_db1
            r_pub_v2 = client.post(
                f"/api/v1/documents/{d1_id}/versions/{src1_v2['version_id']}/publish",
                headers={"Authorization": f"Bearer {owner1_tok}", "X-Tenant-ID": str(t1)},
                json={"build_id": str(b1_v2_id), "expected_publication_revision": pub_v1_rev},
            )
            assert r_pub_v2.status_code == 200, r_pub_v2.text
            pub_v2_rev = r_pub_v2.json()["publication_revision"]
            seen_candidate_versions.clear()
            r_v2 = client.post(
                "/api/v1/knowledge/search",
                headers={"Authorization": f"Bearer {viewer1_tok}", "X-Tenant-ID": str(t1)},
                json={"query": "第一版已發布庫存缺貨規範", "top_k": 10},
            )
            assert r_v2.status_code == 200
            assert [it["version_id"] for it in r_v2.json()["items"]] == [str(src1_v2["version_id"])]
            assert d1_v1_id not in seen_candidate_versions

            # 7. 模擬合法 (document_id, version_id, build_id) 但 point_id 錯配之偽候選 -> PG verify_query_chunks 阻擋取文
            from src.knowledge_auth import ChunkAuthorizationRef
            with rt1_engine.connect() as conn_rt:
                blocked = orig_verify(
                    conn_rt,
                    t1,
                    u1_viewer,
                    s1_viewer,
                    [ChunkAuthorizationRef(src1_v2["version_id"], 0, b1_v2_id, pub_v2_rev, uuid4())],
                    strict_all=False,
                )
                assert blocked == []

            # 8. 撤銷 Doc1 viewer ACL -> 立即回空（空與不可見一致）
            with admin_engine.begin() as conn:
                conn.execute(
                    text("DELETE FROM public.document_acl WHERE tenant_id = :t AND document_id = :d AND role = 'viewer'"),
                    {"t": str(t1), "d": str(d1_id)},
                )
            r_after_revoke = client.post(
                "/api/v1/knowledge/search",
                headers={"Authorization": f"Bearer {viewer1_tok}", "X-Tenant-ID": str(t1)},
                json={"query": "庫存缺貨規範", "top_k": 5},
            )
            assert r_after_revoke.status_code == 200
            assert r_after_revoke.json()["items"] == []

            # 9. B4 真實連線失敗測試（使用真實 Session 連向不可達 DB 127.0.0.1:1，驗證回 503 且無 500 或連線字串洩漏）
            dead_engine = create_engine(
                "postgresql+psycopg://agent_app:synthetic_pg_pw@127.0.0.1:1/agent_ops",
                connect_args={"connect_timeout": 1},
            )

            def _dead_db():
                with Session(dead_engine) as s_dead:
                    yield s_dead

            app.dependency_overrides[get_db] = _dead_db
            r_db_down = TestClient(app, raise_server_exceptions=False).post(
                "/api/v1/knowledge/search",
                headers={"Authorization": f"Bearer {viewer1_tok}", "X-Tenant-ID": str(t1)},
                json={"query": "庫存缺貨規範", "top_k": 5},
            )
            dead_engine.dispose()
            assert r_db_down.status_code == 503
            assert r_db_down.json()["error"]["details"] == {}
            assert "127.0.0.1:1" not in r_db_down.text
        finally:
            app.dependency_overrides.clear()
            rt1_engine.dispose()
            rt2_engine.dispose()


@pytest.mark.skipif(
    not (os.getenv("M2_04_B_BROKER_RUN_AS_USER") and os.getenv("M2_04_B_API_RUN_AS_USER")),
    reason="需要 Broker 與 API 兩個專用帳號",
)
def test_b3_separate_api_process_without_master_secret_searches_and_cannot_write_qdrant(tmp_path, monkeypatch):
    """B3 主密鑰隔離證據（三帳號模型）：API 子行程以專用非 root 帳號、空白環境執行。

    帳號：測試主行程（如 kuang）持有 QDRANT_JWT_SECRET 並扮演「維運者」，可 `sudo -n -u` 切換成
    Broker 帳號（M2_04_B_BROKER_RUN_AS_USER）與 API 帳號（M2_04_B_API_RUN_AS_USER）；測試的 sudoers 規則
    不授予其免密碼切換 root（維運者帳號本身仍可能具備需密碼的 sudo，屬可信管理角色，本測試不宣稱其無 root 能力）。
    API 帳號沒有任何 sudo 權限，且與主行程、Broker 皆為不同 uid；`sudo -n true` 失敗僅證明該探測被拒，
    不等同完整的 sudo／capabilities 稽核。
    限制（必讀）：主行程為了建立固定資料而持有主密鑰，因此被驗證的對象是 API 子行程，
    不是主行程；正式環境中 API 帳號不得與任何持有主密鑰的行程共用 UID。

    子行程內斷言（失敗時回報具體項目）：euid 非 root／非主行程 uid／非 Broker uid；環境無主密鑰變數；
    主行程與 Broker 的 /proc/<pid>/environ 與 /proc/<pid>/mem 皆 PermissionError；`sudo -n true` 失敗；
    真實 /api/v1/knowledge/search 授權正確；以 Broker 簽發的唯讀 token 嘗試 PUT points／POST delete／
    DELETE collection 皆 403，且 Qdrant 點數不變。
    """
    admin_engine = create_engine(_admin_url())
    hybrid_spec = _load_spec(_HYBRID_MANIFEST)
    base_url = _admin_url()

    src = _create_completed_source(admin_engine, role="staff")
    tid, owner_id, doc1_id, doc1_ver = src["tenant_id"], src["actor_id"], src["document_id"], src["version_id"]
    owner_session, viewer_id, viewer_session, admin_id, admin_session = uuid4(), uuid4(), uuid4(), uuid4(), uuid4()
    with admin_engine.begin() as conn:
        _insert_text_chunks(conn, src, [(0, 1, 1, "隔離驗證一般文件庫存缺貨規範")])
        job1 = _accept_job(conn, src["runtime_role"], src, model_hash=hybrid_spec.spec_hash).job_id
        for uid_, sid_, role_ in [(viewer_id, viewer_session, "viewer"), (admin_id, admin_session, "admin")]:
            conn.execute(
                text("INSERT INTO public.users (id, email, password_hash, status) VALUES (:u, :e, 'hash', 'active')"),
                {"u": str(uid_), "e": f"{role_}-{uid_.hex[:8]}@example.invalid"},
            )
            conn.execute(
                text("INSERT INTO public.memberships (tenant_id, user_id, role) VALUES (:t, :u, :r)"),
                {"t": str(tid), "u": str(uid_), "r": role_},
            )
        for uid_, sid_ in [(owner_id, owner_session), (viewer_id, viewer_session), (admin_id, admin_session)]:
            conn.execute(
                text("INSERT INTO public.sessions (id, user_id, expires_at) VALUES (:s, :u, clock_timestamp() + interval '1 hour')"),
                {"s": str(sid_), "u": str(uid_)},
            )
        conn.execute(
            text("INSERT INTO public.document_acl (tenant_id, document_id, role) VALUES (:t, :d, 'viewer')"),
            {"t": str(tid), "d": str(doc1_id)},
        )
        w_role = f"vw_iso_{uuid4().hex[:8]}"
        _register_worker(conn, w_role, tid)

    rt_url = f"{base_url.split('://')[0]}://{src['runtime_role']}:{src['runtime_pw']}@{base_url.split('@', 1)[1]}"
    rt_engine = create_engine(rt_url)
    doc2 = _create_completed_doc_or_version_in_tenant(
        admin_engine, rt_engine,
        tenant_id=tid, actor_id=owner_id, session_id=owner_session,
        runtime_role=src["runtime_role"], runtime_pw=src["runtime_pw"], document_id=None,
    )
    with admin_engine.begin() as conn:
        _insert_text_chunks(conn, doc2, [(0, 1, 1, "隔離驗證管理員專用庫存缺貨規範機密條文")])
        job2 = _accept_job(conn, src["runtime_role"], doc2, model_hash=hybrid_spec.spec_hash).job_id
        conn.execute(
            text("INSERT INTO public.document_acl (tenant_id, document_id, role) VALUES (:t, :d, 'admin')"),
            {"t": str(tid), "d": str(doc2["document_id"])},
        )

    col = f"vec_{tid.hex}_{hybrid_spec.spec_hash[:12]}"
    _precreate_collection_as_admin(col, profile_version="hybrid_v1")
    w_url = f"{base_url.split('://')[0]}://{w_role}:probe-password@{base_url.split('@', 1)[1]}"
    w_engine = create_engine(w_url, echo=False, hide_parameters=True)
    builds = {}
    try:
        for tag, jid in (("d1", job1), ("d2", job2)):
            wk = VectorIndexWorker(
                db_engine=w_engine,
                model_spec=hybrid_spec,
                qdrant_store=QdrantVectorStore(
                    base_url=_qdrant_url(),
                    api_token=_mint_rw_jwt(_qdrant_secret(), col),
                    config=QdrantCollectionConfig(
                        collection_name=col,
                        tenant_id=str(tid),
                        model_spec_hash=hybrid_spec.spec_hash,
                        dimensions=1024,
                        profile_version="hybrid_v1",
                    ),
                ),
                systemd_deployment=SystemdEmbeddingDeployment(
                    mode="user",
                    allow_user_mode_for_tests=True,
                    model_dir=str(_HYBRID_MODEL_DIR),
                    manifest_path=str(_HYBRID_MANIFEST),
                    state_dir=_make_state_dir(tmp_path / f"iso_{tag}"),
                    guard_so=str(_GUARD_SO),
                ),
                allow_user_mode_for_tests=True,
            )
            res = wk.process_job(jid, lease_ttl_seconds=90)
            assert res.status == "completed"
            builds[tag] = res.build_id
    finally:
        w_engine.dispose()

    def _override_db():
        with rt_engine.connect() as c:
            yield c

    app.dependency_overrides[get_db] = _override_db
    jwt_key = os.environ["JWT_SIGNING_KEY"]
    try:
        publisher = TestClient(app)
        owner_tok = issue_access_token(owner_id, owner_session, jwt_key).token
        for doc_, ver_, bld_ in ((doc1_id, doc1_ver, builds["d1"]), (doc2["document_id"], doc2["version_id"], builds["d2"])):
            assert publisher.post(
                f"/api/v1/documents/{doc_}/versions/{ver_}/publish",
                headers={"Authorization": f"Bearer {owner_tok}", "X-Tenant-ID": str(tid)},
                json={"build_id": str(bld_), "expected_publication_revision": 0},
            ).status_code == 200
    finally:
        app.dependency_overrides.clear()

    # 取一個真實點位 id 供子行程嘗試刪除（預期 403，點位不應被刪）
    scroll = urllib_request.Request(
        f"{_qdrant_url()}/collections/{col}/points/scroll",
        data=json.dumps({"limit": 1}).encode(),
        headers={"api-key": _qdrant_secret(), "Content-Type": "application/json"},
        method="POST",
    )
    with urllib_request.urlopen(scroll, timeout=10) as resp:
        points_before = json.loads(resp.read().decode())["result"]["points"]
    any_point_id = points_before[0]["id"]

    def _point_count() -> int:
        req = urllib_request.Request(
            f"{_qdrant_url()}/collections/{col}/points/count",
            data=json.dumps({"exact": True}).encode(),
            headers={"api-key": _qdrant_secret(), "Content-Type": "application/json"},
            method="POST",
        )
        with urllib_request.urlopen(req, timeout=10) as resp:
            return json.loads(resp.read().decode())["result"]["count"]

    count_before = _point_count()
    api_dir = str(Path(__file__).resolve().parents[1])
    viewer_tok = issue_access_token(viewer_id, viewer_session, jwt_key).token
    admin_tok = issue_access_token(admin_id, admin_session, jwt_key).token
    with _launch_token_broker(
        monkeypatch, secret=_qdrant_secret(), spec_hash=hybrid_spec.spec_hash, api_dir=api_dir
    ) as (broker_sock, broker_proc):
        broker_pid = _find_broker_child(broker_proc.pid)
        broker_uid = _proc_uid(broker_pid)
        # 空白環境：只放必要項目；絕不放 QDRANT_JWT_SECRET 或 QDRANT_BROKER_*
        api_run_as = os.environ["M2_04_B_API_RUN_AS_USER"]
        child_env = {
            "PATH": os.environ.get("PATH", ""),
            "PYTHONPATH": api_dir,
            "PYTHONDONTWRITEBYTECODE": "1",
            "DATABASE_URL": rt_url,
            "JWT_SIGNING_KEY": jwt_key,
            "QDRANT_URL": _qdrant_url(),
            "QDRANT_TOKEN_BROKER_SOCKET": str(broker_sock),
            "QDRANT_TOKEN_BROKER_UID": str(broker_uid),
            "KNOWLEDGE_EMBEDDING_MODEL_DIR": str(_HYBRID_MODEL_DIR),
            "KNOWLEDGE_EMBEDDING_MANIFEST_PATH": str(_HYBRID_MANIFEST),
        }
        assert not [k for k in child_env if k == "QDRANT_JWT_SECRET" or k.startswith(_BROKER_ENV_PREFIX)]
        child_req = {
            "tenant_id": str(tid),
            "collection": col,
            "model_spec_hash": hybrid_spec.spec_hash,
            "broker_pid": broker_pid,
            "broker_uid": broker_uid,
            "main_pid": os.getpid(),
            "main_uid": os.geteuid(),
            "any_point_id": str(any_point_id),
            "searches": {
                "viewer_admin_only_term": {"token": viewer_tok, "query": "管理員專用庫存缺貨規範機密條文"},
                "admin_admin_only_term": {"token": admin_tok, "query": "管理員專用庫存缺貨規範機密條文"},
            },
        }
        # pytest 的 tmp_path 通常為 0700 且屬於測試帳號，API 帳號無法進入；改用 0755 的空目錄，
        # 同樣避免 Settings 讀到 apps/api/.env。
        child_cwd = tempfile.mkdtemp(prefix="eaia-qapi-cwd-")
        os.chmod(child_cwd, 0o755)
        keep = ",".join(sorted(child_env))
        try:
            proc = subprocess.run(
                [
                    "sudo", "-n", "-u", api_run_as, f"--preserve-env={keep}",
                    sys.executable, "-B", str(Path(__file__).with_name("m2_04_b_subprocess_helpers.py")), "api_search",
                ],
                input=json.dumps(child_req),
                env=child_env,
                cwd=child_cwd,
                capture_output=True,
                text=True,
                timeout=300,
            )
        finally:
            shutil.rmtree(child_cwd, ignore_errors=True)
        assert proc.returncode == 0, f"子行程失敗：{proc.stdout[-400:]} {proc.stderr[-400:]}"
        child = json.loads(proc.stdout.strip().splitlines()[-1])

    # 子行程內的隔離斷言結果（空清單才通過；失敗時列出具體項目）
    assert child["isolation_failures"] == [], f"API 帳號隔離失敗項目：{child['isolation_failures']}"
    assert child["leaked_master_env"] == []
    assert child["broker_environ_readable"] is False
    assert child["euid"] not in (0, os.geteuid(), broker_uid)

    # 授權結果：viewer 看不到 admin-only Doc2；admin 看得到
    viewer_res = child["searches"]["viewer_admin_only_term"]
    admin_res = child["searches"]["admin_admin_only_term"]
    assert viewer_res["status"] == 200 and admin_res["status"] == 200
    assert str(doc2["document_id"]) not in viewer_res["document_ids"]
    assert str(doc2["document_id"]) in admin_res["document_ids"]

    # Broker 簽發的憑證只能讀：寫入與刪除都應為 403，且資料未被改動
    assert child["broker_token_attempts"] == {"put_points": 403, "delete_points": 403, "delete_collection": 403}
    assert _point_count() == count_before

    rt_engine.dispose()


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
        # 0027 起授權規則移到內部函式；公開函式必須先檢查呼叫端，再轉呼叫同一份規則。
        for fname, required in (
            ("list_publications_core", ("allowed_doc_ids",)),
            ("verify_chunks_core", ("allowed_doc_ids",)),
            ("list_authorized_publications", ("assert_runtime_caller()", "list_publications_core(")),
            ("verify_query_chunks", ("assert_runtime_caller()", "verify_chunks_core(")),
        ):
            prosrc = conn.execute(text("""
                SELECT prosrc FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
                WHERE n.nspname = 'document_publication' AND p.proname = :fn
            """), {"fn": fname}).scalar_one()
            assert all(part in prosrc for part in required), fname
    tmp_engine.dispose()
