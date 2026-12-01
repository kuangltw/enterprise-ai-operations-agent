"""0021 強制綁定、移除繞過入口、不可變完整 Manifest 持久化與多世代 reconcile_build 隔離測試。"""

import os
from pathlib import Path
import secrets
import shutil
import subprocess
import sys
import time
from unittest.mock import patch
from uuid import uuid4

import jwt
import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import DBAPIError, OperationalError
from test_vector_metadata_postgres import completed_source
from test_vector_processing_postgres import _insert_chunks
from test_vector_worker_claim_postgres import _accept_job, _expect_sqlstate, _register_worker

from src.document_index_worker import UnsafeWorkerConfiguration
from src.embedding_provider import ModelSpec
from src.index_systemd_embedding import EmbeddingCleanupUnconfirmed, SystemdEmbeddingDeployment
from src.qdrant_vector_store import QdrantCollectionConfig, QdrantVectorStore, QdrantWriteUnknownError
from src.vector_index_worker import VectorIndexWorker
from src.vector_manifest import Chunk, build_manifest


_MODEL_DIR = Path("/tmp/eaia-models/bge-m3-5617a9f6")
_MANIFEST = Path("/tmp/eaia-models/bge-m3-5617a9f6.manifest.json")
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
    os.getenv("RUN_VECTOR_E2E_ISOLATED_TESTS") != "1"
    or not _systemd_user_ready()
    or not (_MODEL_DIR.is_dir() and _MANIFEST.is_file() and _GUARD_SO.is_file()),
    reason="需要 0021 PostgreSQL + Qdrant v1.13.6 + systemd --user + 真實 BGE-M3 ONNX 權重",
)


def _bge_m3_spec() -> ModelSpec:
    return ModelSpec(
        provider="onnx-local",
        model="BAAI/bge-m3",
        revision="5617a9f61b028005a4858fdac845db406aefb181",
        dimensions=1024,
        input_policy="reject_over_limit",
        normalization="l2-float32",
    )


def _mint_scoped_jwt(secret: str, collection_name: str) -> str:
    return jwt.encode(
        {"exp": int(time.time()) + 3600, "access": [{"collection": collection_name, "access": "rw"}]},
        secret,
        algorithm="HS256",
    )


def _make_state_dir(base: Path) -> Path:
    state_dir = base / "embed_state"
    state_dir.mkdir(parents=True, mode=0o700)
    os.chmod(state_dir, 0o700)
    lock_path = state_dir / "worker.lock"
    fd = os.open(lock_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    os.close(fd)
    os.chmod(lock_path, 0o600)
    return state_dir


def test_p1_1_db_and_worker_enforce_tenant_model_collection_binding(completed_source, tmp_path: Path) -> None:
    db_url = os.environ["DATABASE_URL"]
    qdrant_url = os.environ["QDRANT_URL"].rstrip("/")
    qdrant_admin_key = os.environ["QDRANT_ADMIN_KEY"]
    admin = create_engine(db_url)
    spec = _bge_m3_spec()
    good_col = f"vec_{str(completed_source['tenant_id']).replace('-', '')}_{spec.spec_hash[:12]}"
    wrong_col = f"vec_wrong_{uuid4().hex[:12]}"

    for col in (good_col, wrong_col):
        QdrantVectorStore(
            base_url=qdrant_url,
            api_token=qdrant_admin_key,
            config=QdrantCollectionConfig(col, str(completed_source["tenant_id"]), spec.spec_hash, 1024, "Dot"),
        ).ensure_collection_verified(create_if_missing=True)

    vw_role = f"vw_bind_{secrets.token_hex(4)}"
    with admin.begin() as db:
        _register_worker(db, vw_role, completed_source["tenant_id"])

    state_dir = _make_state_dir(tmp_path)
    deployment = SystemdEmbeddingDeployment(
        mode="user",
        allow_user_mode_for_tests=True,
        state_dir=state_dir,
        model_dir=str(_MODEL_DIR),
        manifest_path=str(_MANIFEST),
        guard_so=str(_GUARD_SO),
    )
    worker_engine = create_engine(
        admin.url.set(username=vw_role, password="probe-password"),
        hide_parameters=True,
    )

    # 1. Worker 必須拒絕錯誤 collection 名稱與錯誤 tenant_id
    wrong_store = QdrantVectorStore(
        base_url=qdrant_url,
        api_token=_mint_scoped_jwt(qdrant_admin_key, wrong_col),
        config=QdrantCollectionConfig(wrong_col, str(completed_source["tenant_id"]), spec.spec_hash, 1024, "Dot"),
    )
    with pytest.raises(UnsafeWorkerConfiguration):
        VectorIndexWorker(
            db_engine=worker_engine,
            model_spec=spec,
            systemd_deployment=deployment,
            qdrant_store=wrong_store,
            allow_user_mode_for_tests=True,
        )

    other_tenant_store = QdrantVectorStore(
        base_url=qdrant_url,
        api_token=_mint_scoped_jwt(qdrant_admin_key, good_col),
        config=QdrantCollectionConfig(good_col, str(uuid4()), spec.spec_hash, 1024, "Dot"),
    )
    with pytest.raises(UnsafeWorkerConfiguration):
        VectorIndexWorker(
            db_engine=worker_engine,
            model_spec=spec,
            systemd_deployment=deployment,
            qdrant_store=other_tenant_store,
            allow_user_mode_for_tests=True,
        )

    worker_engine.dispose()
    admin.dispose()


def test_p1_2_worker_rejects_inprocess_bypass_and_unflagged_user_mode(completed_source, tmp_path: Path) -> None:
    db_url = os.environ["DATABASE_URL"]
    qdrant_url = os.environ["QDRANT_URL"].rstrip("/")
    qdrant_admin_key = os.environ["QDRANT_ADMIN_KEY"]
    admin = create_engine(db_url)
    spec = _bge_m3_spec()
    col = f"vec_{str(completed_source['tenant_id']).replace('-', '')}_{spec.spec_hash[:12]}"
    QdrantVectorStore(
        base_url=qdrant_url,
        api_token=qdrant_admin_key,
        config=QdrantCollectionConfig(col, str(completed_source["tenant_id"]), spec.spec_hash, 1024, "Dot"),
    ).ensure_collection_verified(create_if_missing=True)

    vw_role = f"vw_noby_{secrets.token_hex(4)}"
    with admin.begin() as db:
        _register_worker(db, vw_role, completed_source["tenant_id"])

    worker_engine = create_engine(
        admin.url.set(username=vw_role, password="probe-password"),
        hide_parameters=True,
    )
    store = QdrantVectorStore(
        base_url=qdrant_url,
        api_token=_mint_scoped_jwt(qdrant_admin_key, col),
        config=QdrantCollectionConfig(col, str(completed_source["tenant_id"]), spec.spec_hash, 1024, "Dot"),
    )

    # 1. 不得再接受 provider / runner 繞過參數
    with pytest.raises(TypeError):
        VectorIndexWorker(
            db_engine=worker_engine,
            qdrant_store=store,
            provider=object(),
            runner=object(),
        )  # type: ignore[call-arg]

    # 2. user 模式未設雙重測試旗標時必須拒絕
    with pytest.raises(UnsafeWorkerConfiguration):
        SystemdEmbeddingDeployment(mode="user", state_dir=_make_state_dir(tmp_path))

    dep_flagged = SystemdEmbeddingDeployment(
        mode="user",
        allow_user_mode_for_tests=True,
        state_dir=_make_state_dir(tmp_path / "u2"),
        model_dir=str(_MODEL_DIR),
        manifest_path=str(_MANIFEST),
        guard_so=str(_GUARD_SO),
    )
    with pytest.raises(UnsafeWorkerConfiguration):
        VectorIndexWorker(
            db_engine=worker_engine,
            model_spec=spec,
            systemd_deployment=dep_flagged,
            qdrant_store=store,
        )

    worker_engine.dispose()
    admin.dispose()


def test_p1_3_crash_recovery_reconstructs_manifest_and_reconciles_same_operation(completed_source, tmp_path: Path) -> None:
    db_url = os.environ["DATABASE_URL"]
    qdrant_url = os.environ["QDRANT_URL"].rstrip("/")
    qdrant_admin_key = os.environ["QDRANT_ADMIN_KEY"]
    admin = create_engine(db_url)
    spec = _bge_m3_spec()
    col = f"vec_{str(completed_source['tenant_id']).replace('-', '')}_{spec.spec_hash[:12]}"
    QdrantVectorStore(
        base_url=qdrant_url,
        api_token=qdrant_admin_key,
        config=QdrantCollectionConfig(col, str(completed_source["tenant_id"]), spec.spec_hash, 1024, "Dot"),
    ).ensure_collection_verified(create_if_missing=True)

    rt_role = f"rt_recop_{secrets.token_hex(4)}"
    vw_role = f"vw_recop_{secrets.token_hex(4)}"
    with admin.begin() as db:
        _insert_chunks(db, completed_source, 2)
        db.exec_driver_sql(f"CREATE ROLE {rt_role} LOGIN IN ROLE agent_runtime")
        _register_worker(db, vw_role, completed_source["tenant_id"])
        _, job_id, outcome, _ = _accept_job(
            db, rt_role, completed_source, kind="initial", model_hash=spec.spec_hash
        )
        assert outcome == "accepted"

    state_dir = _make_state_dir(tmp_path)
    deployment = SystemdEmbeddingDeployment(
        mode="user",
        allow_user_mode_for_tests=True,
        state_dir=state_dir,
        model_dir=str(_MODEL_DIR),
        manifest_path=str(_MANIFEST),
        guard_so=str(_GUARD_SO),
        startup_timeout_seconds=45.0,
    )
    store = QdrantVectorStore(
        base_url=qdrant_url,
        api_token=_mint_scoped_jwt(qdrant_admin_key, col),
        config=QdrantCollectionConfig(col, str(completed_source["tenant_id"]), spec.spec_hash, 1024, "Dot"),
    )
    worker_engine = create_engine(
        admin.url.set(username=vw_role, password="probe-password"),
        hide_parameters=True,
    )
    worker_1 = VectorIndexWorker(
        db_engine=worker_engine,
        model_spec=spec,
        systemd_deployment=deployment,
        qdrant_store=store,
        allow_user_mode_for_tests=True,
    )

    # 模擬在 Qdrant upsert 完成後、reconcile_qdrant_operation 前程序中斷（不走 _cancel_lease_best_effort）
    orig_upsert = QdrantVectorStore.upsert_manifest_batch

    def crash_after_upsert(self, manifest, start_index, end_index):
        orig_upsert(self, manifest, start_index, end_index)
        raise BaseException("simulated SIGKILL mid-qdrant-stage")

    with patch.object(QdrantVectorStore, "upsert_manifest_batch", crash_after_upsert):
        with pytest.raises(BaseException, match="simulated SIGKILL"):
            worker_1.process_job(job_id)

    with admin.connect() as db:
        op_row = db.execute(
            text("SELECT operation_id, build_id, state FROM vector_index.operations WHERE job_id=:j"),
            {"j": job_id},
        ).one()
        assert op_row.state == "submitted"
        lease_row = db.execute(
            text("SELECT lease_token, source_generation FROM vector_index.leases WHERE build_id=:b"),
            {"b": op_row.build_id},
        ).one()
        chunk_cnt = db.scalar(
            text("SELECT count(*) FROM vector_index.manifest_chunks WHERE build_id=:b"),
            {"b": op_row.build_id},
        )
        assert chunk_cnt == 2

    # 重啟新 Worker，不重算 embedding，直接從 DB 重建完整 Manifest 並對帳同一 operation_id 完成建置
    worker_2 = VectorIndexWorker(
        db_engine=worker_engine,
        model_spec=spec,
        systemd_deployment=deployment,
        qdrant_store=store,
        allow_user_mode_for_tests=True,
    )
    res = worker_2.reconcile_unfinished_operation(
        job_id=job_id,
        lease_token=lease_row.lease_token,
        build_id=op_row.build_id,
        source_generation=lease_row.source_generation,
    )
    assert res.status == "completed"
    assert res.build_id == op_row.build_id

    with admin.connect() as db:
        final_op = db.execute(
            text("SELECT state, readback_outcome FROM vector_index.operations WHERE operation_id=:oid"),
            {"oid": op_row.operation_id},
        ).one()
        assert final_op.state == "reconciled"
        assert final_op.readback_outcome == "matched"

    worker_engine.dispose()
    admin.dispose()


def test_p2_1_reconcile_build_with_newer_candidate_head(completed_source, tmp_path: Path) -> None:
    db_url = os.environ["DATABASE_URL"]
    qdrant_url = os.environ["QDRANT_URL"].rstrip("/")
    qdrant_admin_key = os.environ["QDRANT_ADMIN_KEY"]
    admin = create_engine(db_url)
    spec = _bge_m3_spec()
    col = f"vec_{str(completed_source['tenant_id']).replace('-', '')}_{spec.spec_hash[:12]}"
    QdrantVectorStore(
        base_url=qdrant_url,
        api_token=qdrant_admin_key,
        config=QdrantCollectionConfig(col, str(completed_source["tenant_id"]), spec.spec_hash, 1024, "Dot"),
    ).ensure_collection_verified(create_if_missing=True)

    rt_role = f"rt_p2_{secrets.token_hex(4)}"
    vw_role = f"vw_p2_{secrets.token_hex(4)}"
    with admin.begin() as db:
        _insert_chunks(db, completed_source, 1)
        db.exec_driver_sql(f"CREATE ROLE {rt_role} LOGIN IN ROLE agent_runtime")
        _register_worker(db, vw_role, completed_source["tenant_id"])
        _, job_initial, _, _ = _accept_job(db, rt_role, completed_source, kind="initial", model_hash=spec.spec_hash)
        sess = uuid4()
        db.execute(
            text("INSERT INTO public.sessions(id, user_id, expires_at) VALUES (:s, :u, clock_timestamp() + interval '1 hour')"),
            {"s": sess, "u": completed_source["actor_id"]},
        )
        _, job_rebuild, _, _ = _accept_job(
            db, rt_role, completed_source, kind="rebuild", model_hash=spec.spec_hash, session=sess
        )

    state_dir = _make_state_dir(tmp_path)
    deployment = SystemdEmbeddingDeployment(
        mode="user",
        allow_user_mode_for_tests=True,
        state_dir=state_dir,
        model_dir=str(_MODEL_DIR),
        manifest_path=str(_MANIFEST),
        guard_so=str(_GUARD_SO),
        startup_timeout_seconds=45.0,
    )
    store = QdrantVectorStore(
        base_url=qdrant_url,
        api_token=_mint_scoped_jwt(qdrant_admin_key, col),
        config=QdrantCollectionConfig(col, str(completed_source["tenant_id"]), spec.spec_hash, 1024, "Dot"),
    )
    worker_engine = create_engine(
        admin.url.set(username=vw_role, password="probe-password"),
        hide_parameters=True,
    )
    worker = VectorIndexWorker(
        db_engine=worker_engine,
        model_spec=spec,
        systemd_deployment=deployment,
        qdrant_store=store,
        allow_user_mode_for_tests=True,
    )

    # 先完成較新的 rebuild（將 candidate_heads 推進至 rebuild build_id）
    res_rebuild = worker.process_job(job_rebuild)
    assert res_rebuild is not None and res_rebuild.status == "completed"

    # 較舊的 initial 完成 complete_build 時模擬提交後 OperationalError -> reconcile_build 不得因 candidate_head 為 rebuild 而誤判
    orig_begin = worker_engine.begin

    class _HookedBegin:
        def __init__(self):
            self._cm = orig_begin()
            self._conn = None
            self._saw_complete = False

        def __enter__(self):
            self._conn = self._cm.__enter__()
            orig_execute = self._conn.execute

            def _wrapped_execute(stmt, *args, **kwargs):
                if "vector_index.complete_build" in str(stmt):
                    res = orig_execute(stmt, *args, **kwargs)
                    self._saw_complete = True
                    return res
                return orig_execute(stmt, *args, **kwargs)

            self._conn.execute = _wrapped_execute
            return self._conn

        def __exit__(self, et, ev, tb):
            r = self._cm.__exit__(et, ev, tb)
            if et is None and self._saw_complete:
                raise OperationalError("complete_build", {}, RuntimeError("connection lost after commit"))
            return r

    with patch.object(worker_engine, "begin", side_effect=_HookedBegin):
        res_initial = worker.process_job(job_initial)
    assert res_initial is not None
    assert res_initial.status == "completed"
    assert res_initial.build_id != res_rebuild.build_id

    worker_engine.dispose()
    admin.dispose()


def test_0021_security_closure_model_registry_claim_and_expired_permit_recovery(completed_source, tmp_path: Path) -> None:
    db_url = os.environ["DATABASE_URL"]
    qdrant_url = os.environ["QDRANT_URL"].rstrip("/")
    qdrant_admin_key = os.environ["QDRANT_ADMIN_KEY"]
    admin = create_engine(db_url)
    spec = _bge_m3_spec()
    col = f"vec_{str(completed_source['tenant_id']).replace('-', '')}_{spec.spec_hash[:12]}"
    QdrantVectorStore(
        base_url=qdrant_url,
        api_token=qdrant_admin_key,
        config=QdrantCollectionConfig(col, str(completed_source["tenant_id"]), spec.spec_hash, 1024, "Dot"),
    ).ensure_collection_verified(create_if_missing=True)

    rt_role = f"rt_sec_{secrets.token_hex(4)}"
    vw_role = f"vw_sec_{secrets.token_hex(4)}"
    retired_hash = "d" * 64
    unregistered_hash = "e" * 64
    with admin.begin() as db:
        _insert_chunks(db, completed_source, 1)
        db.exec_driver_sql(f"CREATE ROLE {rt_role} LOGIN IN ROLE agent_runtime")
        _register_worker(db, vw_role, completed_source["tenant_id"])
        db.execute(
            text(
                "INSERT INTO vector_index.model_registry "
                "(model_spec_hash, provider, model_id, revision, dimensions, state) "
                "VALUES (:h, 'onnx-local', 'retired-model', 'rev-old', 1024, 'retired')"
            ),
            {"h": retired_hash},
        )

    # 1. accept_initial 必須拒絕未登錄與 retired 模型
    with admin.begin() as db:
        with pytest.raises(DBAPIError) as exc_unreg:
            _accept_job(db, rt_role, completed_source, kind="initial", model_hash=unregistered_hash)
        assert getattr(exc_unreg.value.orig, "sqlstate", None) == "42501"

    with admin.begin() as db:
        with pytest.raises(DBAPIError) as exc_ret:
            _accept_job(db, rt_role, completed_source, kind="initial", model_hash=retired_hash)
        assert getattr(exc_ret.value.orig, "sqlstate", None) == "42501"

    # 2. 權限閉包：agent_vector_worker 不可直接讀寫 model_registry / manifest_chunks，亦不可呼叫舊 record_manifest
    with admin.connect() as db:
        assert not db.scalar(text("SELECT has_table_privilege(:r, 'vector_index.model_registry', 'SELECT')"), {"r": vw_role})
        assert not db.scalar(text("SELECT has_table_privilege(:r, 'vector_index.manifest_chunks', 'SELECT')"), {"r": vw_role})
        assert not db.scalar(
            text("SELECT has_function_privilege(:r, 'vector_index.record_manifest(uuid,uuid,uuid,uuid,text,integer)', 'EXECUTE')"),
            {"r": vw_role},
        )

    # 3. claim() 撤權收斂與過期 qdrant_write permit 重啟復原
    with admin.begin() as db:
        _, job_id, outcome, _ = _accept_job(db, rt_role, completed_source, kind="initial", model_hash=spec.spec_hash)
        assert outcome == "accepted"

    state_dir = _make_state_dir(tmp_path)
    deployment = SystemdEmbeddingDeployment(
        mode="user",
        allow_user_mode_for_tests=True,
        state_dir=state_dir,
        model_dir=str(_MODEL_DIR),
        manifest_path=str(_MANIFEST),
        guard_so=str(_GUARD_SO),
        startup_timeout_seconds=45.0,
    )
    store = QdrantVectorStore(
        base_url=qdrant_url,
        api_token=_mint_scoped_jwt(qdrant_admin_key, col),
        config=QdrantCollectionConfig(col, str(completed_source["tenant_id"]), spec.spec_hash, 1024, "Dot"),
    )
    worker_engine = create_engine(
        admin.url.set(username=vw_role, password="probe-password"),
        hide_parameters=True,
    )
    worker = VectorIndexWorker(
        db_engine=worker_engine,
        model_spec=spec,
        systemd_deployment=deployment,
        qdrant_store=store,
        allow_user_mode_for_tests=True,
    )

    # 先執行至 upsert 後模擬崩潰，並把該 qdrant_write permit 的 expires_at 調為已過期
    orig_upsert = QdrantVectorStore.upsert_manifest_batch

    def crash_after_upsert(self, manifest, start_index, end_index):
        orig_upsert(self, manifest, start_index, end_index)
        raise BaseException("simulated crash before reconcile")

    with patch.object(QdrantVectorStore, "upsert_manifest_batch", crash_after_upsert):
        with pytest.raises(BaseException, match="simulated crash"):
            worker.process_job(job_id)

    with admin.begin() as db:
        op_row = db.execute(
            text("SELECT build_id, permit_id FROM vector_index.operations WHERE job_id=:j"),
            {"j": job_id},
        ).one()
        lease_row = db.execute(
            text("SELECT lease_token, source_generation FROM vector_index.leases WHERE build_id=:b"),
            {"b": op_row.build_id},
        ).one()
        db.execute(
            text("UPDATE vector_index.stage_permits SET state = 'expired', ended_at = clock_timestamp() WHERE permit_id=:pid"),
            {"pid": op_row.permit_id},
        )

    # 重啟復原時，active_permit_id 為 None，必須補發新 qdrant_write permit 而非重用已過期 op.permit_id
    res = worker.reconcile_unfinished_operation(
        job_id=job_id,
        lease_token=lease_row.lease_token,
        build_id=op_row.build_id,
        source_generation=lease_row.source_generation,
    )
    assert res.status == "completed"

    # 4. 跨模型過濾不誤殺、且來源撤權時 claim() 正確收斂為 revoked
    sess_2 = uuid4()
    with admin.begin() as db:
        db.execute(
            text("INSERT INTO public.sessions(id, user_id, expires_at) VALUES (:s, :u, clock_timestamp() + interval '1 hour')"),
            {"s": sess_2, "u": completed_source["actor_id"]},
        )
        _, job_rev, _, _ = _accept_job(
            db, rt_role, completed_source, kind="rebuild", model_hash=spec.spec_hash, session=sess_2
        )
        db.execute(
            text("UPDATE public.memberships SET role='viewer' WHERE tenant_id=:t AND user_id=:u"),
            {"t": completed_source["tenant_id"], "u": completed_source["actor_id"]},
        )
    with worker_engine.begin() as db:
        claimed_none = db.execute(
            text("SELECT * FROM vector_index.claim(:j, :n, 120, :mh)"),
            {"j": job_rev, "n": uuid4(), "mh": spec.spec_hash},
        ).one_or_none()
        assert claimed_none is None
    with admin.connect() as db:
        assert db.scalar(text("SELECT status FROM vector_index.jobs WHERE id=:j"), {"j": job_rev}) == "revoked"

    worker_engine.dispose()
    admin.dispose()


def test_manifest_replay_with_cross_tenant_and_other_build_chunks(completed_source) -> None:
    """重現並驗證 0021 record_manifest_with_chunks 在多租戶／多 Build 下之合法重播與衝突拒斥。"""
    from test_index_auth_consume_postgres import _create_accepted_job, _create_service_login

    db_url = os.environ["DATABASE_URL"]
    admin = create_engine(db_url)
    spec = _bge_m3_spec()
    rt_role = f"rt_rep_{secrets.token_hex(4)}"
    rt_b_role = f"rt_repb_{secrets.token_hex(4)}"
    vw_a = f"vw_repa_{secrets.token_hex(4)}"
    vw_b = f"vw_repb_{secrets.token_hex(4)}"
    p_b = {key: uuid4() for key in ("tenant", "user", "session", "request")}
    p_b["email"] = f"{p_b['user']}@example.invalid"
    sess_a2 = uuid4()

    with admin.begin() as db:
        _insert_chunks(db, completed_source, 2)
        db.execute(text("INSERT INTO tenants(id, name) VALUES (:tenant, 'Tenant B')"), p_b)
        db.execute(text("INSERT INTO users(id, email, password_hash) VALUES (:user, :email, 'synthetic')"), p_b)
        db.execute(text("INSERT INTO memberships(tenant_id, user_id, role) VALUES (:tenant, :user, 'staff')"), p_b)
        db.execute(
            text(
                "INSERT INTO sessions(id, user_id, expires_at) "
                "VALUES (:session, :user, clock_timestamp() + interval '1 hour')"
            ),
            p_b,
        )
        db.execute(
            text(
                "INSERT INTO sessions(id, user_id, expires_at) "
                "VALUES (:sa, :ua, clock_timestamp() + interval '1 hour')"
            ),
            {"sa": sess_a2, "ua": completed_source["actor_id"]},
        )
        db.execute(text(f"CREATE ROLE {rt_b_role} LOGIN PASSWORD 'probe-password' IN ROLE agent_runtime"))
        _, _, binding_b = _create_service_login(db, p_b["tenant"], "index_broker")

    rt_b_eng = create_engine(admin.url.set(username=rt_b_role, password="probe-password"))
    job_b_parse = _create_accepted_job(admin, rt_b_eng, p_b)
    rt_b_eng.dispose()

    with admin.begin() as db:
        db.execute(
            text(
                "UPDATE public.document_index_jobs SET status='completed', "
                "lease_token=:token, lease_generation=:generation, lease_binding_id=:binding, "
                "lease_expires_at=clock_timestamp()+interval '1 hour', completion_hash=:digest "
                "WHERE id=:job"
            ),
            {
                "token": uuid4(),
                "generation": uuid4(),
                "binding": binding_b,
                "digest": "b" * 64,
                "job": job_b_parse["job_id"],
            },
        )
        src_b = dict(
            db.execute(
                text("SELECT * FROM index_auth_grant.accepted WHERE job_id=:job"),
                {"job": job_b_parse["job_id"]},
            ).mappings().one()
        )
        _insert_chunks(db, src_b, 1)

        db.execute(text(f"CREATE ROLE {rt_role} LOGIN PASSWORD 'probe-password'"))
        db.execute(text(f"GRANT agent_runtime TO {rt_role}"))
        _register_worker(db, vw_a, completed_source["tenant_id"])
        _register_worker(db, vw_b, p_b["tenant"])

        _, job_a1, _, _ = _accept_job(db, rt_role, completed_source, kind="initial", model_hash=spec.spec_hash)
        _, job_a2, _, _ = _accept_job(
            db, rt_role, completed_source, kind="rebuild", model_hash=spec.spec_hash, session=sess_a2
        )
        _, job_b1, _, _ = _accept_job(db, rt_role, src_b, kind="initial", model_hash=spec.spec_hash)

    eng_a = create_engine(admin.url.set(username=vw_a, password="probe-password"), hide_parameters=True)
    eng_b = create_engine(admin.url.set(username=vw_b, password="probe-password"), hide_parameters=True)

    def _freeze_job(eng, job_id, source, chunk_count: int):
        with eng.begin() as db:
            c = db.execute(
                text("SELECT * FROM vector_index.claim(:j, :n, 120, :mh)"),
                {"j": job_id, "n": uuid4(), "mh": spec.spec_hash},
            ).one()
            p = db.execute(
                text("SELECT * FROM vector_index.issue_stage_permit(:j, :tok, :bld, :gen, 'embed', 0, :be, 30)"),
                {
                    "j": c.job_id,
                    "tok": c.lease_token,
                    "bld": c.build_id,
                    "gen": c.source_generation,
                    "be": chunk_count - 1,
                },
            ).one()
            rows = db.execute(
                text("SELECT * FROM vector_index.read_chunk_batch(:j, :tok, :bld, :gen, :pid)"),
                {
                    "j": c.job_id,
                    "tok": c.lease_token,
                    "bld": c.build_id,
                    "gen": c.source_generation,
                    "pid": p.permit_id,
                },
            ).all()
        chunks = [
            Chunk(
                index=r.chunk_index,
                page_start=r.page_start,
                page_end=r.page_end,
                content_hash=r.content_hash,
                vector=[1.0 if i == 0 else 0.0 for i in range(1024)],
            )
            for r in rows
        ]
        manifest = build_manifest(
            c.build_id,
            tenant_id=str(source["tenant_id"]),
            document_id=str(c.document_id),
            version_id=str(c.version_id),
            storage_generation=str(c.source_generation),
            model_spec=spec,
            source_completion_hash=c.source_completion_hash,
            parser_version="pypdf-1",
            chunker_version="chunker-1",
            expected_indices=list(range(len(chunks))),
            chunks=chunks,
        )
        params = {
            "j": c.job_id,
            "tok": c.lease_token,
            "bld": c.build_id,
            "gen": c.source_generation,
            "mh": manifest.manifest_hash,
            "cnt": len(manifest.chunks),
            "pv": manifest.parser_version,
            "cv": manifest.chunker_version,
            "idxs": [x.index for x in manifest.chunks],
            "ps": [x.page_start for x in manifest.chunks],
            "pe": [x.page_end for x in manifest.chunks],
            "chs": [x.content_hash for x in manifest.chunks],
            "pids": [x.point_id for x in manifest.chunks],
            "vecs": [x.vector_bytes for x in manifest.chunks],
        }
        sql = text(
            "SELECT * FROM vector_index.record_manifest_with_chunks("
            ":j, :tok, :bld, :gen, :mh, :cnt, :pv, :cv, :idxs, :ps, :pe, :chs, :pids, :vecs)"
        )
        with eng.begin() as db:
            first = db.execute(sql, params).one()
            assert first.outcome == "frozen"
        return c, manifest, params, sql

    # 1. 同租戶 A 先建立 job_a1，再建立 job_a2（同租戶不同 build）並驗證 job_a1 合法重播必須成功
    _, _, params_a1, sql = _freeze_job(eng_a, job_a1, completed_source, 2)
    _freeze_job(eng_a, job_a2, completed_source, 2)
    with eng_a.begin() as db:
        rep_a1 = db.execute(sql, params_a1).one()
        assert rep_a1.outcome == "replayed"

    # 2. 不同租戶 B 建立 job_b1 後，租戶 A 與租戶 B 的合法重播都必須維持冪等且不互相干擾
    _, manifest_b1, params_b1, _ = _freeze_job(eng_b, job_b1, src_b, 1)
    with eng_a.begin() as db:
        assert db.execute(sql, params_a1).one().outcome == "replayed"
    with eng_b.begin() as db:
        assert db.execute(sql, params_b1).one().outcome == "replayed"

    # 3. 任何受保護欄位變更（point_id、vector_f32、content_hash、manifest_hash）重播仍必須拋出 22023
    bad_pid = dict(params_b1, pids=[uuid4()])
    with pytest.raises(DBAPIError) as exc1:
        with eng_b.begin() as db:
            db.execute(sql, bad_pid)
    assert getattr(exc1.value.orig, "sqlstate", None) == "22023"

    tampered_vec = bytearray(manifest_b1.chunks[0].vector_bytes)
    tampered_vec[0] ^= 0xFF
    bad_vec = dict(params_b1, vecs=[bytes(tampered_vec)])
    with pytest.raises(DBAPIError) as exc2:
        with eng_b.begin() as db:
            db.execute(sql, bad_vec)
    assert getattr(exc2.value.orig, "sqlstate", None) == "22023"

    bad_hash = dict(params_b1, mh="f" * 64)
    with pytest.raises(DBAPIError) as exc3:
        with eng_b.begin() as db:
            db.execute(sql, bad_hash)
    assert getattr(exc3.value.orig, "sqlstate", None) == "22023"

    eng_a.dispose()
    eng_b.dispose()
    admin.dispose()


def test_transient_db_fault_injection_across_write_phases(completed_source, tmp_path: Path) -> None:
    """真實 PostgreSQL 連線故障注入：驗證寫入前、寫入後與完成階段不明時不誤殺為永久 revoked，且 42501/55000 不被遮蔽。"""
    db_url = os.environ["DATABASE_URL"]
    qdrant_url = os.environ["QDRANT_URL"].rstrip("/")
    qdrant_admin_key = os.environ["QDRANT_ADMIN_KEY"]
    admin = create_engine(db_url)
    spec = _bge_m3_spec()
    col = f"vec_{str(completed_source['tenant_id']).replace('-', '')}_{spec.spec_hash[:12]}"
    store = QdrantVectorStore(
        base_url=qdrant_url,
        api_token=_mint_scoped_jwt(qdrant_admin_key, col),
        config=QdrantCollectionConfig(col, str(completed_source["tenant_id"]), spec.spec_hash, 1024, "Dot"),
    )
    QdrantVectorStore(
        base_url=qdrant_url,
        api_token=qdrant_admin_key,
        config=QdrantCollectionConfig(col, str(completed_source["tenant_id"]), spec.spec_hash, 1024, "Dot"),
    ).ensure_collection_verified(create_if_missing=True)

    rt_role = f"rt_flt_{secrets.token_hex(4)}"
    vw_role = f"vw_flt_{secrets.token_hex(4)}"
    sess2 = uuid4()
    sess3 = uuid4()
    with admin.begin() as db:
        _insert_chunks(db, completed_source, 2)
        db.execute(text(f"CREATE ROLE {rt_role} LOGIN PASSWORD 'probe-password'"))
        db.execute(text(f"GRANT agent_runtime TO {rt_role}"))
        _register_worker(db, vw_role, completed_source["tenant_id"])
        db.execute(
            text(
                "INSERT INTO public.sessions(id, user_id, expires_at) "
                "VALUES (:s2, :u, clock_timestamp() + interval '1 hour'), "
                "(:s3, :u, clock_timestamp() + interval '1 hour')"
            ),
            {"s2": sess2, "s3": sess3, "u": completed_source["actor_id"]},
        )
        _, job_pre, _, _ = _accept_job(db, rt_role, completed_source, kind="initial", model_hash=spec.spec_hash)

    state_dir = _make_state_dir(tmp_path)
    deployment = SystemdEmbeddingDeployment(
        mode="user",
        allow_user_mode_for_tests=True,
        state_dir=state_dir,
        model_dir=str(_MODEL_DIR),
        manifest_path=str(_MANIFEST),
        guard_so=str(_GUARD_SO),
    )
    worker_engine = create_engine(admin.url.set(username=vw_role, password="probe-password"), hide_parameters=True)
    worker = VectorIndexWorker(
        db_engine=worker_engine,
        model_spec=spec,
        systemd_deployment=deployment,
        qdrant_store=store,
        allow_user_mode_for_tests=True,
    )

    # 1. 外部 Qdrant 寫入前（record_manifest_with_chunks 遇真實 PG 55P03/OperationalError）必須進入 retry_wait 而非 revoked
    from sqlalchemy import event

    fault_rule: dict[str, tuple[str, Exception] | None] = {"active": None}

    def _inject_sql_fault(conn, cursor, statement, parameters, context, executemany):
        rule = fault_rule["active"]
        if rule is not None and rule[0] in statement:
            fault_rule["active"] = None
            raise rule[1]

    event.listen(worker_engine, "before_cursor_execute", _inject_sql_fault)

    fault_rule["active"] = (
        "record_manifest_with_chunks",
        OperationalError("SELECT 1", {}, type("Orig", (), {"sqlstate": "55P03"})()),
    )
    with pytest.raises(OperationalError):
        worker.process_job(job_pre)

    with admin.connect() as db:
        assert db.scalar(text("SELECT status FROM vector_index.jobs WHERE id=:j"), {"j": job_pre}) == "retry_wait"
    time.sleep(5.2)

    # 2. 外部 Qdrant 寫入後（upsert 後、reconcile_qdrant_operation(..., :st, :ro, ...) 遇 08006 斷線）
    #    必須保留 processing + frozen，不進入 retry_wait 也不轉 revoked，並由 reconcile_unfinished_operation 完成
    fault_rule["active"] = (
        "%(vh)s",
        OperationalError("SELECT 1", {}, type("Orig", (), {"sqlstate": "08006"})()),
    )
    with pytest.raises(OperationalError):
        worker.process_job(job_pre)

    with admin.connect() as db:
        row_mid = db.execute(
            text(
                "SELECT j.status, b.state AS build_state, l.lease_token, l.build_id, l.source_generation "
                "FROM vector_index.jobs j "
                "JOIN vector_index.leases l ON l.lease_id = j.current_lease_id "
                "JOIN vector_index.builds b ON b.id = j.current_build_id "
                "WHERE j.id=:j"
            ),
            {"j": job_pre},
        ).one()
        assert row_mid.status == "processing"
        assert row_mid.build_state == "frozen"

    # 3. 完成建置階段：放行入口 reconcile_build，待 complete_build 遇 57014 後，緊接 _complete_build_with_reconcile 內之 reconcile_build 亦遇 08006 時，保留 processing 不轉 revoked；恢復後完成
    seen_double_fault = {"complete": False, "reconcile_after_complete": False}

    def _inject_double_complete_fault(conn, cursor, statement, parameters, context, executemany):
        if "vector_index.complete_build(" in statement:
            seen_double_fault["complete"] = True
            raise OperationalError("SELECT 1", {}, type("Orig", (), {"sqlstate": "57014"})())
        if seen_double_fault["complete"] and "vector_index.reconcile_build(" in statement:
            seen_double_fault["reconcile_after_complete"] = True
            raise OperationalError("SELECT 1", {}, type("Orig", (), {"sqlstate": "08006"})())

    event.listen(worker_engine, "before_cursor_execute", _inject_double_complete_fault)
    try:
        with pytest.raises(OperationalError):
            worker.reconcile_unfinished_operation(
                job_id=job_pre,
                lease_token=row_mid.lease_token,
                build_id=row_mid.build_id,
                source_generation=row_mid.source_generation,
            )
    finally:
        event.remove(worker_engine, "before_cursor_execute", _inject_double_complete_fault)

    assert seen_double_fault["complete"] is True
    assert seen_double_fault["reconcile_after_complete"] is True

    with admin.connect() as db:
        assert db.scalar(text("SELECT status FROM vector_index.jobs WHERE id=:j"), {"j": job_pre}) == "processing"

    res_ok = worker.reconcile_unfinished_operation(
        job_id=job_pre,
        lease_token=row_mid.lease_token,
        build_id=row_mid.build_id,
        source_generation=row_mid.source_generation,
    )
    assert res_ok.status == "completed"

    # 4. complete_build 遇 42501（即使包於 OperationalError）必走 authorization_revoked 轉 revoked；55000 必轉 failed/permanent_error
    with admin.begin() as db:
        _, job_42501, _, _ = _accept_job(db, rt_role, completed_source, kind="rebuild", model_hash=spec.spec_hash, session=sess2)
        _, job_55000, _, _ = _accept_job(db, rt_role, completed_source, kind="rebuild", model_hash=spec.spec_hash, session=sess3)

    fault_rule["active"] = (
        "vector_index.complete_build(",
        OperationalError("SELECT 1", {}, type("Orig", (), {"sqlstate": "42501"})()),
    )
    with pytest.raises(OperationalError):
        worker.process_job(job_42501)
    with admin.connect() as db:
        row_42 = db.execute(
            text("SELECT status, revoke_reason FROM vector_index.jobs WHERE id=:j"),
            {"j": job_42501},
        ).one()
        assert row_42.status == "revoked"
        assert row_42.revoke_reason == "authorization_revoked"

    fault_rule["active"] = (
        "vector_index.record_manifest_with_chunks(",
        OperationalError("SELECT 1", {}, type("Orig", (), {"sqlstate": "55000"})()),
    )
    with pytest.raises(OperationalError):
        worker.process_job(job_55000)
    with admin.connect() as db:
        row_55 = db.execute(
            text("SELECT status, error_code FROM vector_index.jobs WHERE id=:j"),
            {"j": job_55000},
        ).one()
        assert row_55.status == "failed"
        assert row_55.error_code == "permanent_error"

    event.remove(worker_engine, "before_cursor_execute", _inject_sql_fault)

    worker_engine.dispose()
    admin.dispose()
