"""真實 BAAI/bge-m3 ONNX + systemd --user + libindex_parser_guard.so + PostgreSQL (0020) + Qdrant v1.13.6 端對端整合與故障/安全測試。"""

import json
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import sys
import time
from unittest.mock import patch
from urllib import error as urllib_error
from urllib import request as urllib_request
from uuid import uuid4

import jwt
import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import DBAPIError
from test_vector_metadata_postgres import completed_source
from test_vector_processing_postgres import _insert_chunks
from test_vector_worker_claim_postgres import _accept_job, _register_worker

from src.document_index_worker import UnsafeWorkerConfiguration
from src.embedding_provider import ModelSpec
from src.index_systemd_embedding import (
    EmbeddingCleanupUnconfirmed,
    SystemdEmbeddingDeployment,
    SystemdEmbeddingExecutor,
)
from src.qdrant_vector_store import QdrantCollectionConfig, QdrantVectorStore, QdrantWriteUnknownError
from src.vector_index_worker import VectorIndexWorker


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
    reason="需要 0020 PostgreSQL + Qdrant v1.13.6 + systemd --user + 真實 BGE-M3 ONNX 權重",
)


def _load_bge_m3_spec() -> ModelSpec:
    raw = json.loads(_MANIFEST.read_text(encoding="utf-8"))
    return ModelSpec(
        provider=raw["provider"],
        model=raw["model_id"],
        revision=raw["revision"],
        dimensions=int(raw["dimensions"]),
        input_policy=raw.get("input_policy", "reject_over_limit"),
        normalization=raw.get("normalization", "l2-float32"),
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


def _make_state_dir(base: Path) -> Path:
    state_dir = base / "embed_state"
    state_dir.mkdir(mode=0o700)
    os.chmod(state_dir, 0o700)
    lock_path = state_dir / "worker.lock"
    fd = os.open(lock_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    os.close(fd)
    os.chmod(lock_path, 0o600)
    return state_dir


def test_real_bge_m3_systemd_initial_rebuild_and_cross_tenant_e2e(completed_source, tmp_path: Path) -> None:
    db_url = os.environ["DATABASE_URL"]
    qdrant_url = os.environ["QDRANT_URL"].rstrip("/")
    qdrant_admin_key = os.environ["QDRANT_ADMIN_KEY"]

    admin = create_engine(db_url)
    spec = _load_bge_m3_spec()
    tenant_b = uuid4()
    col_a = f"vec_{str(completed_source['tenant_id']).replace('-', '')}_{spec.spec_hash[:12]}"
    col_b = f"vec_{tenant_b.hex}_{spec.spec_hash[:12]}"
    jwt_a = _mint_scoped_jwt(qdrant_admin_key, col_a)
    jwt_b = _mint_scoped_jwt(qdrant_admin_key, col_b)

    rt_role = f"rt_real_{secrets.token_hex(4)}"
    vw_role = f"vw_real_{secrets.token_hex(4)}"
    vw_other = f"vw_other_{secrets.token_hex(4)}"

    QdrantVectorStore(
        base_url=qdrant_url,
        api_token=qdrant_admin_key,
        config=QdrantCollectionConfig(col_a, str(completed_source["tenant_id"]), spec.spec_hash, 1024, "Dot"),
    ).ensure_collection_verified(create_if_missing=True)
    QdrantVectorStore(
        base_url=qdrant_url,
        api_token=qdrant_admin_key,
        config=QdrantCollectionConfig(col_b, str(tenant_b), spec.spec_hash, 1024, "Dot"),
    ).ensure_collection_verified(create_if_missing=True)

    with admin.begin() as db:
        _insert_chunks(db, completed_source, 3)
        db.execute(
            text("INSERT INTO public.tenants(id, name) VALUES (:t, 'Other Tenant')"),
            {"t": tenant_b},
        )
        db.exec_driver_sql(f"CREATE ROLE {rt_role} LOGIN IN ROLE agent_runtime")
        _register_worker(db, vw_role, completed_source["tenant_id"])
        _register_worker(db, vw_other, tenant_b)
        _, job_initial, outcome_1, _ = _accept_job(
            db, rt_role, completed_source, kind="initial", model_hash=spec.spec_hash
        )
        assert outcome_1 == "accepted"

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
    store_a = QdrantVectorStore(
        base_url=qdrant_url,
        api_token=jwt_a,
        config=QdrantCollectionConfig(col_a, str(completed_source["tenant_id"]), spec.spec_hash, 1024, "Dot"),
    )

    # 跨租戶 Worker（綁定租戶 B 及其專屬 collection）無法領用租戶 A 的工作
    store_b = QdrantVectorStore(
        base_url=qdrant_url,
        api_token=jwt_b,
        config=QdrantCollectionConfig(col_b, str(tenant_b), spec.spec_hash, 1024, "Dot"),
    )
    other_engine = create_engine(
        admin.url.set(username=vw_other, password="probe-password"),
        hide_parameters=True,
    )
    other_worker = VectorIndexWorker(
        db_engine=other_engine,
        model_spec=spec,
        systemd_deployment=deployment,
        qdrant_store=store_b,
        allow_user_mode_for_tests=True,
        embed_batch_size=2,
    )
    assert other_worker.process_job(job_initial) is None
    other_engine.dispose()

    # 租戶 A Worker 以真實 BGE-M3 + systemd --user + seccomp 完成 Initial
    worker_engine = create_engine(
        admin.url.set(username=vw_role, password="probe-password"),
        hide_parameters=True,
    )
    worker = VectorIndexWorker(
        db_engine=worker_engine,
        model_spec=spec,
        systemd_deployment=deployment,
        qdrant_store=store_a,
        allow_user_mode_for_tests=True,
        embed_batch_size=2,
    )
    res_initial = worker.process_job(job_initial)
    assert res_initial is not None
    assert res_initial.status == "completed"
    assert res_initial.head_version == 1
    assert not (state_dir / "embedding.pending").exists()

    # 驗證 scoped prw JWT 不可存取 col_b 或刪除 col_a
    req_b = urllib_request.Request(f"{qdrant_url}/collections/{col_b}", headers={"api-key": jwt_a}, method="GET")
    with pytest.raises(urllib_error.HTTPError) as exc_b:
        urllib_request.urlopen(req_b, timeout=5)
    assert exc_b.value.code == 403

    req_del = urllib_request.Request(f"{qdrant_url}/collections/{col_a}", headers={"api-key": jwt_a}, method="DELETE")
    with pytest.raises(urllib_error.HTTPError) as exc_del:
        urllib_request.urlopen(req_del, timeout=5)
    assert exc_del.value.code == 403

    # Rebuild 流程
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
    assert store_a._request("GET", f"/collections/{col_a}")["result"]["points_count"] == 6

    worker_engine.dispose()
    admin.dispose()


def test_real_bge_m3_revocation_race_and_persistent_block_e2e(completed_source, tmp_path: Path) -> None:
    db_url = os.environ["DATABASE_URL"]
    qdrant_url = os.environ["QDRANT_URL"].rstrip("/")
    qdrant_admin_key = os.environ["QDRANT_ADMIN_KEY"]

    admin = create_engine(db_url)
    spec = _load_bge_m3_spec()
    col_a = f"vec_{str(completed_source['tenant_id']).replace('-', '')}_{spec.spec_hash[:12]}"
    jwt_a = _mint_scoped_jwt(qdrant_admin_key, col_a)
    QdrantVectorStore(
        base_url=qdrant_url,
        api_token=qdrant_admin_key,
        config=QdrantCollectionConfig(col_a, str(completed_source["tenant_id"]), spec.spec_hash, 1024, "Dot"),
    ).ensure_collection_verified(create_if_missing=True)

    rt_role = f"rt_race_{secrets.token_hex(4)}"
    vw_role = f"vw_race_{secrets.token_hex(4)}"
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
    store_a = QdrantVectorStore(
        base_url=qdrant_url,
        api_token=jwt_a,
        config=QdrantCollectionConfig(col_a, str(completed_source["tenant_id"]), spec.spec_hash, 1024, "Dot"),
    )
    worker_engine = create_engine(
        admin.url.set(username=vw_role, password="probe-password"),
        hide_parameters=True,
    )
    worker = VectorIndexWorker(
        db_engine=worker_engine,
        model_spec=spec,
        systemd_deployment=deployment,
        qdrant_store=store_a,
        allow_user_mode_for_tests=True,
        embed_batch_size=2,
    )

    # 1. 在 READY 與 read_chunk_batch 之間模擬撤權（將 actor role 降為 viewer），應拋出 42501 並零文字放行
    orig_run_batch = SystemdEmbeddingExecutor.run_batch

    def revoke_before_release(self, **kwargs):
        orig_release = kwargs["release_texts_hook"]

        def _revoked_release():
            with admin.begin() as db:
                db.execute(
                    text("UPDATE public.memberships SET role='viewer' WHERE tenant_id=:t AND user_id=:u"),
                    {"t": completed_source["tenant_id"], "u": completed_source["actor_id"]},
                )
            return orig_release()

        kwargs["release_texts_hook"] = _revoked_release
        return orig_run_batch(self, **kwargs)

    with patch.object(SystemdEmbeddingExecutor, "run_batch", revoke_before_release):
        with pytest.raises(DBAPIError):
            worker.process_job(job_id)
    assert not (state_dir / "embedding.pending").exists()
    with admin.connect() as db:
        assert db.scalar(text("SELECT status FROM vector_index.jobs WHERE id=:j"), {"j": job_id}) != "processing"

    # 2. 模擬回收不明（_reap 回傳 False），應寫入 execution_blocks、保留 embedding.pending 並跨重啟阻擋領用
    with admin.begin() as db:
        db.execute(
            text("UPDATE public.memberships SET role='manager' WHERE tenant_id=:t AND user_id=:u"),
            {"t": completed_source["tenant_id"], "u": completed_source["actor_id"]},
        )
        sess = uuid4()
        db.execute(
            text("INSERT INTO public.sessions(id, user_id, expires_at) VALUES (:s, :u, clock_timestamp() + interval '1 hour')"),
            {"s": sess, "u": completed_source["actor_id"]},
        )
        _, job_block, outcome_b, _ = _accept_job(
            db, rt_role, completed_source, kind="rebuild", model_hash=spec.spec_hash, session=sess
        )
        assert outcome_b == "accepted"

    with patch.object(SystemdEmbeddingExecutor, "_reap", return_value=False):
        with pytest.raises(EmbeddingCleanupUnconfirmed):
            worker.process_job(job_block)

    assert (state_dir / "embedding.pending").exists()
    with admin.connect() as db:
        blocked = db.scalar(
            text("SELECT count(*) FROM vector_index.execution_blocks WHERE job_id=:j AND state='blocked' AND cleared_at IS NULL"),
            {"j": job_block},
        )
        assert blocked == 1

    # 模擬 Worker 重啟後再次嘗試執行，應於 claim 前即被持久 fence 阻擋
    restarted_worker = VectorIndexWorker(
        db_engine=worker_engine,
        model_spec=spec,
        systemd_deployment=deployment,
        qdrant_store=store_a,
        allow_user_mode_for_tests=True,
        embed_batch_size=2,
    )
    with pytest.raises(UnsafeWorkerConfiguration, match="previous embedding cleanup unconfirmed"):
        restarted_worker.process_job(job_block)

    worker_engine.dispose()
    admin.dispose()


def test_qdrant_write_unknown_and_missing_points_reconciliation_e2e(completed_source, tmp_path: Path) -> None:
    db_url = os.environ["DATABASE_URL"]
    qdrant_url = os.environ["QDRANT_URL"].rstrip("/")
    qdrant_admin_key = os.environ["QDRANT_ADMIN_KEY"]

    admin = create_engine(db_url)
    spec = _load_bge_m3_spec()
    col_a = f"vec_{str(completed_source['tenant_id']).replace('-', '')}_{spec.spec_hash[:12]}"
    jwt_a = _mint_scoped_jwt(qdrant_admin_key, col_a)
    QdrantVectorStore(
        base_url=qdrant_url,
        api_token=qdrant_admin_key,
        config=QdrantCollectionConfig(col_a, str(completed_source["tenant_id"]), spec.spec_hash, 1024, "Dot"),
    ).ensure_collection_verified(create_if_missing=True)

    rt_role = f"rt_qdr_{secrets.token_hex(4)}"
    vw_role = f"vw_qdr_{secrets.token_hex(4)}"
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
    store_a = QdrantVectorStore(
        base_url=qdrant_url,
        api_token=jwt_a,
        config=QdrantCollectionConfig(col_a, str(completed_source["tenant_id"]), spec.spec_hash, 1024, "Dot"),
    )
    worker_engine = create_engine(
        admin.url.set(username=vw_role, password="probe-password"),
        hide_parameters=True,
    )
    worker = VectorIndexWorker(
        db_engine=worker_engine,
        model_spec=spec,
        systemd_deployment=deployment,
        qdrant_store=store_a,
        allow_user_mode_for_tests=True,
        embed_batch_size=2,
    )

    # 情境 A：Qdrant 回覆不明但點位未落地 -> reconcile 回傳 unknown 且呼叫 retry_job('transient_error')
    with patch.object(QdrantVectorStore, "upsert_manifest_batch", side_effect=QdrantWriteUnknownError("timeout")):
        res_missing = worker.process_job(job_id)
    assert res_missing is not None
    assert res_missing.status == "unknown"
    with admin.connect() as db:
        job_status = db.scalar(text("SELECT status FROM vector_index.jobs WHERE id=:j"), {"j": job_id})
        assert job_status == "retry_wait"

    # 情境 B：重新接受 rebuild 工作，Qdrant 實際寫入成功但假裝拋出 QdrantWriteUnknownError -> 對帳讀回成功並完成建置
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
        _, job_ok, outcome_ok, _ = _accept_job(
            db, rt_role, completed_source, kind="rebuild", model_hash=spec.spec_hash, session=sess
        )
        assert outcome_ok == "accepted"

    orig_upsert = QdrantVectorStore.upsert_manifest_batch

    def upsert_then_timeout(self, manifest, start_index, end_index):
        orig_upsert(self, manifest, start_index, end_index)
        raise QdrantWriteUnknownError("response lost after commit")

    with patch.object(QdrantVectorStore, "upsert_manifest_batch", upsert_then_timeout):
        res_ok = worker.process_job(job_ok)
    assert res_ok is not None
    assert res_ok.status == "completed"
    assert res_ok.head_version == 1

    worker_engine.dispose()
    admin.dispose()


def test_complete_build_commit_unknown_reconcile_and_short_lease_e2e(completed_source, tmp_path: Path) -> None:
    import logging
    from sqlalchemy.exc import OperationalError
    from src.document_index_broker import StageStartupExpired

    db_url = os.environ["DATABASE_URL"]
    qdrant_url = os.environ["QDRANT_URL"].rstrip("/")
    qdrant_admin_key = os.environ["QDRANT_ADMIN_KEY"]

    admin = create_engine(db_url)
    spec = _load_bge_m3_spec()
    col_a = f"vec_{str(completed_source['tenant_id']).replace('-', '')}_{spec.spec_hash[:12]}"
    jwt_a = _mint_scoped_jwt(qdrant_admin_key, col_a)
    QdrantVectorStore(
        base_url=qdrant_url,
        api_token=qdrant_admin_key,
        config=QdrantCollectionConfig(col_a, str(completed_source["tenant_id"]), spec.spec_hash, 1024, "Dot"),
    ).ensure_collection_verified(create_if_missing=True)

    rt_role = f"rt_rec_{secrets.token_hex(4)}"
    vw_role = f"vw_rec_{secrets.token_hex(4)}"
    with admin.begin() as db:
        _insert_chunks(db, completed_source, 1)
        db.exec_driver_sql(f"CREATE ROLE {rt_role} LOGIN IN ROLE agent_runtime")
        _register_worker(db, vw_role, completed_source["tenant_id"])
        _, job_short, outcome_0, _ = _accept_job(
            db, rt_role, completed_source, kind="initial", model_hash=spec.spec_hash
        )
        assert outcome_0 == "accepted"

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
    store_a = QdrantVectorStore(
        base_url=qdrant_url,
        api_token=jwt_a,
        config=QdrantCollectionConfig(col_a, str(completed_source["tenant_id"]), spec.spec_hash, 1024, "Dot"),
    )
    worker_engine = create_engine(
        admin.url.set(username=vw_role, password="probe-password"),
        hide_parameters=True,
    )
    worker = VectorIndexWorker(
        db_engine=worker_engine,
        model_spec=spec,
        systemd_deployment=deployment,
        qdrant_store=store_a,
        allow_user_mode_for_tests=True,
        embed_batch_size=2,
    )

    # 1. 短租約 (< 2.5s) 不得向上夾限，應於啟動前即拋出 StageStartupExpired 且不讀出文字
    with pytest.raises(StageStartupExpired):
        worker.process_job(job_short, lease_ttl_seconds=2)

    # 2. complete_build 已提交但連線回傳 OperationalError -> reconcile_build 成功復原並回傳 completed
    sess_1 = uuid4()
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
            {"s": sess_1, "u": completed_source["actor_id"]},
        )
        _, job_committed, outcome_1, _ = _accept_job(
            db, rt_role, completed_source, kind="rebuild", model_hash=spec.spec_hash, session=sess_1
        )
        assert outcome_1 == "accepted"

    def _run_with_complete_drop(*, drop_before_commit: bool, target_job):
        calls = {"count": 0}
        orig_connect = worker_engine.begin

        class _HookedBegin:
            def __init__(self):
                self._cm = orig_connect()
                self._conn = None

            def __enter__(self):
                self._conn = self._cm.__enter__()
                orig_execute = self._conn.execute

                def _wrapped_execute(stmt, *args, **kwargs):
                    sql_txt = str(stmt)
                    if "vector_index.complete_build" in sql_txt:
                        calls["count"] += 1
                        if drop_before_commit:
                            raise OperationalError(sql_txt, {}, RuntimeError("connection lost before commit"))
                        res = orig_execute(stmt, *args, **kwargs)
                        self._saw_complete = True
                        return res
                    return orig_execute(stmt, *args, **kwargs)

                self._saw_complete = False
                self._conn.execute = _wrapped_execute
                return self._conn

            def __exit__(self, et, ev, tb):
                r = self._cm.__exit__(et, ev, tb)
                if et is None and getattr(self, "_saw_complete", False):
                    raise OperationalError("complete_build", {}, RuntimeError("connection lost after commit"))
                return r

        with patch.object(worker_engine, "begin", side_effect=_HookedBegin):
            return worker.process_job(target_job)

    res_rec = _run_with_complete_drop(drop_before_commit=False, target_job=job_committed)
    assert res_rec is not None
    assert res_rec.status == "completed"

    # 3. complete_build 未提交即斷線 -> reconcile_build 偵測仍為 processing，拒絕誤報完成並收斂租約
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
        _, job_uncommitted, outcome_2, _ = _accept_job(
            db, rt_role, completed_source, kind="rebuild", model_hash=spec.spec_hash, session=sess
        )
        assert outcome_2 == "accepted"

    with pytest.raises(RuntimeError, match="complete_build reconciliation failed"):
        _run_with_complete_drop(drop_before_commit=True, target_job=job_uncommitted)
    with admin.connect() as db:
        assert db.scalar(text("SELECT status FROM vector_index.jobs WHERE id=:j"), {"j": job_uncommitted}) != "processing"

    # 4. Logger 漂移檢查：sqlalchemy.engine.Engine 設為 DEBUG 時必須拒絕
    eng_logger = logging.getLogger("sqlalchemy.engine.Engine")
    prev_level = eng_logger.level
    try:
        eng_logger.setLevel(logging.DEBUG)
        with pytest.raises(ValueError, match="DEBUG"):
            VectorIndexWorker(
                db_engine=worker_engine,
                model_spec=spec,
                systemd_deployment=deployment,
                qdrant_store=store_a,
                allow_user_mode_for_tests=True,
            )
    finally:
        eng_logger.setLevel(prev_level)

    worker_engine.dispose()
    admin.dispose()
