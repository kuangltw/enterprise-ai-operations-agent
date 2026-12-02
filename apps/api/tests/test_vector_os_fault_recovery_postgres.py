"""真實 OS 程序 SIGKILL、真實 PostgreSQL pg_terminate_backend 斷線與管理面失聯持久 Fence 驗證。"""

import json
import os
from pathlib import Path
import secrets
import signal
import subprocess
import sys
import time
from uuid import uuid4

import jwt
import pytest
from sqlalchemy import create_engine, text
from test_vector_metadata_postgres import completed_source
from test_vector_processing_postgres import _insert_chunks
from test_vector_worker_claim_postgres import _accept_job, _register_worker

from src.embedding_provider import ModelSpec
from src.qdrant_vector_store import QdrantCollectionConfig, QdrantVectorStore


_MODEL_DIR = Path("/tmp/eaia-models/bge-m3-5617a9f6")
_MANIFEST = Path("/tmp/eaia-models/bge-m3-5617a9f6.manifest.json")
_GUARD_SO = Path("/tmp/eaia-models/libindex_parser_guard.so")
_HARNESS = Path(__file__).resolve().parent / "vector_worker_fault_harness.py"


def _systemd_user_ready() -> bool:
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


def _spawn_harness(payload: dict) -> subprocess.Popen[str]:
    env = dict(os.environ)
    env["PYTHONPATH"] = f"{Path(__file__).resolve().parents[1]}:{Path(__file__).resolve().parent}"
    return subprocess.Popen(
        [sys.executable, str(_HARNESS), json.dumps(payload)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )


def _wait_file(path: Path, timeout_s: float = 25.0, proc: subprocess.Popen[str] | None = None) -> str:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if path.exists() and path.read_text(encoding="ascii").strip():
            return path.read_text(encoding="ascii")
        if proc is not None and proc.poll() is not None:
            out, err = proc.communicate()
            raise RuntimeError(f"子程序提早結束 rc={proc.returncode}, out={out}, err={err}")
        time.sleep(0.05)
    raise TimeoutError(f"等待訊號檔逾時: {path}")


def test_real_os_sigkill_after_qdrant_write_and_cross_process_reconcile(completed_source, tmp_path: Path) -> None:
    """真實 OS Worker 子程序於 Qdrant 寫入後遭 SIGKILL，由全新獨立 OS 子程序精確對帳同一 operation_id 完成。"""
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

    rt_role = f"rt_osk_{secrets.token_hex(4)}"
    vw_role = f"vw_osk_{secrets.token_hex(4)}"
    with admin.begin() as db:
        _insert_chunks(db, completed_source, 2)
        db.execute(text(f"CREATE ROLE {rt_role} LOGIN PASSWORD 'probe-password'"))
        db.execute(text(f"GRANT agent_runtime TO {rt_role}"))
        _register_worker(db, vw_role, completed_source["tenant_id"])
        _, job_id, _, _ = _accept_job(db, rt_role, completed_source, kind="initial", model_hash=spec.spec_hash)

    state_dir = _make_state_dir(tmp_path)
    worker_url = str(admin.url.set(username=vw_role, password="probe-password").render_as_string(hide_password=False))
    token = _mint_scoped_jwt(qdrant_admin_key, col)
    sig_file = tmp_path / "upsert_done.sig"

    proc1 = _spawn_harness(
        {
            "mode": "kill_after_upsert",
            "db_url": worker_url,
            "qdrant_url": qdrant_url,
            "qdrant_token": token,
            "tenant_id": str(completed_source["tenant_id"]),
            "collection": col,
            "state_dir": str(state_dir),
            "model_dir": str(_MODEL_DIR),
            "manifest_path": str(_MANIFEST),
            "guard_so": str(_GUARD_SO),
            "job_id": str(job_id),
            "signal_file": str(sig_file),
        }
    )
    try:
        _wait_file(sig_file, timeout_s=30.0, proc=proc1)
        os.kill(proc1.pid, signal.SIGKILL)
        rc = proc1.wait(timeout=10.0)
        assert rc == -signal.SIGKILL
    finally:
        if proc1.poll() is None:
            proc1.kill()
            proc1.wait()

    with admin.connect() as db:
        op_before = db.execute(
            text(
                "SELECT op.operation_id, op.state, j.status, l.lease_token, l.build_id, l.source_generation "
                "FROM vector_index.operations op "
                "JOIN vector_index.jobs j ON j.id = op.job_id "
                "JOIN vector_index.leases l ON l.lease_id = j.current_lease_id "
                "WHERE op.job_id=:j"
            ),
            {"j": job_id},
        ).one()
        assert op_before.state == "submitted"
        assert op_before.status == "processing"

    # 啟動全新獨立 OS Worker 子程序對帳同一 operation_id
    proc2 = _spawn_harness(
        {
            "mode": "reconcile_unfinished",
            "db_url": worker_url,
            "qdrant_url": qdrant_url,
            "qdrant_token": token,
            "tenant_id": str(completed_source["tenant_id"]),
            "collection": col,
            "state_dir": str(state_dir),
            "model_dir": str(_MODEL_DIR),
            "manifest_path": str(_MANIFEST),
            "guard_so": str(_GUARD_SO),
            "job_id": str(job_id),
            "lease_token": str(op_before.lease_token),
            "build_id": str(op_before.build_id),
            "source_generation": str(op_before.source_generation),
        }
    )
    out2, err2 = proc2.communicate(timeout=30.0)
    assert proc2.returncode == 0, f"proc2 failed: {err2}"
    assert json.loads(out2.strip().splitlines()[-1])["status"] == "completed"

    with admin.connect() as db:
        ops = db.execute(
            text("SELECT operation_id, state FROM vector_index.operations WHERE job_id=:j"),
            {"j": job_id},
        ).all()
        assert len(ops) == 1
        assert ops[0].operation_id == op_before.operation_id
        assert ops[0].state == "reconciled"
        assert db.scalar(text("SELECT status FROM vector_index.jobs WHERE id=:j"), {"j": job_id}) == "completed"
        assert (
            db.scalar(
                text("SELECT current_version FROM public.documents WHERE id=:d"),
                {"d": completed_source["document_id"]},
            )
            is None
        )
    admin.dispose()


def test_real_pg_terminate_backend_before_and_after_qdrant_write(completed_source, tmp_path: Path) -> None:
    """真實 PostgreSQL pg_terminate_backend(57P01) 連線中斷：驗證寫入前退避重試與寫入後跨程序對帳。"""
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

    rt_role = f"rt_pgt_{secrets.token_hex(4)}"
    vw_role = f"vw_pgt_{secrets.token_hex(4)}"
    with admin.begin() as db:
        _insert_chunks(db, completed_source, 2)
        db.execute(text(f"CREATE ROLE {rt_role} LOGIN PASSWORD 'probe-password'"))
        db.execute(text(f"GRANT agent_runtime TO {rt_role}"))
        _register_worker(db, vw_role, completed_source["tenant_id"])
        _, job_id, _, _ = _accept_job(db, rt_role, completed_source, kind="initial", model_hash=spec.spec_hash)

    state_dir = _make_state_dir(tmp_path)
    worker_url = str(admin.url.set(username=vw_role, password="probe-password").render_as_string(hide_password=False))
    token = _mint_scoped_jwt(qdrant_admin_key, col)

    # 1. 寫入前 pg_terminate_backend (真實 PG 57P01 斷線) -> 進入 retry_wait，不轉 revoked
    sig1 = tmp_path / "pg_pre.pid"
    ack1 = tmp_path / "pg_pre.ack"
    p1 = _spawn_harness(
        {
            "mode": "pg_terminate_before_write",
            "db_url": worker_url,
            "qdrant_url": qdrant_url,
            "qdrant_token": token,
            "tenant_id": str(completed_source["tenant_id"]),
            "collection": col,
            "state_dir": str(state_dir),
            "model_dir": str(_MODEL_DIR),
            "manifest_path": str(_MANIFEST),
            "guard_so": str(_GUARD_SO),
            "job_id": str(job_id),
            "signal_file": str(sig1),
            "ack_file": str(ack1),
        }
    )
    target_pid1 = int(_wait_file(sig1, timeout_s=30.0).strip())
    with admin.begin() as db:
        assert db.scalar(text("SELECT pg_terminate_backend(:pid)"), {"pid": target_pid1}) is True
    ack1.write_text("terminated\n", encoding="ascii")
    out1, err1 = p1.communicate(timeout=30.0)
    assert p1.returncode == 3, f"unexpected rc={p1.returncode}, out={out1}, err={err1}"
    assert "EXPECTED_ERR:OperationalError:" in out1

    with admin.connect() as db:
        assert db.scalar(text("SELECT status FROM vector_index.jobs WHERE id=:j"), {"j": job_id}) == "retry_wait"

    time.sleep(6.0)

    # 2. 寫入後（reconcile_qdrant_operation 前）pg_terminate_backend (真實 PG 57P01 斷線) -> 保留 processing + frozen
    sig2 = tmp_path / "pg_post.pid"
    ack2 = tmp_path / "pg_post.ack"
    p2 = _spawn_harness(
        {
            "mode": "pg_terminate_after_write",
            "db_url": worker_url,
            "qdrant_url": qdrant_url,
            "qdrant_token": token,
            "tenant_id": str(completed_source["tenant_id"]),
            "collection": col,
            "state_dir": str(state_dir),
            "model_dir": str(_MODEL_DIR),
            "manifest_path": str(_MANIFEST),
            "guard_so": str(_GUARD_SO),
            "job_id": str(job_id),
            "signal_file": str(sig2),
            "ack_file": str(ack2),
        }
    )
    target_pid2 = int(_wait_file(sig2, timeout_s=30.0, proc=p2).strip())
    with admin.begin() as db:
        assert db.scalar(text("SELECT pg_terminate_backend(:pid)"), {"pid": target_pid2}) is True
    ack2.write_text("terminated\n", encoding="ascii")
    out2, err2 = p2.communicate(timeout=30.0)
    assert p2.returncode == 3, f"unexpected rc={p2.returncode}, out={out2}, err={err2}"
    assert "EXPECTED_ERR:OperationalError:" in out2

    with admin.connect() as db:
        mid = db.execute(
            text(
                "SELECT j.status, b.state AS build_state, l.lease_token, l.build_id, l.source_generation "
                "FROM vector_index.jobs j "
                "JOIN vector_index.leases l ON l.lease_id = j.current_lease_id "
                "JOIN vector_index.builds b ON b.id = j.current_build_id "
                "WHERE j.id=:j"
            ),
            {"j": job_id},
        ).one()
        assert mid.status == "processing"
        assert mid.build_state == "frozen"

    # 3. 獨立新 OS 子程序對帳同一 operation 完成
    p3 = _spawn_harness(
        {
            "mode": "reconcile_unfinished",
            "db_url": worker_url,
            "qdrant_url": qdrant_url,
            "qdrant_token": token,
            "tenant_id": str(completed_source["tenant_id"]),
            "collection": col,
            "state_dir": str(state_dir),
            "model_dir": str(_MODEL_DIR),
            "manifest_path": str(_MANIFEST),
            "guard_so": str(_GUARD_SO),
            "job_id": str(job_id),
            "lease_token": str(mid.lease_token),
            "build_id": str(mid.build_id),
            "source_generation": str(mid.source_generation),
        }
    )
    out3, err3 = p3.communicate(timeout=30.0)
    assert p3.returncode == 0, f"p3 failed: {err3}"
    assert json.loads(out3.strip().splitlines()[-1])["status"] == "completed"
    admin.dispose()


def test_real_control_plane_loss_sigkill_and_persistent_fence_blocks_restart(completed_source, tmp_path: Path) -> None:
    """Worker 父程序死亡（Embedding 執行中遭 SIGKILL Worker 父程序），殘留持久 Fence 阻擋重啟（區別於真實管理面失聯）。"""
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

    rt_role = f"rt_cpl_{secrets.token_hex(4)}"
    vw_role = f"vw_cpl_{secrets.token_hex(4)}"
    with admin.begin() as db:
        _insert_chunks(db, completed_source, 2)
        db.execute(text(f"CREATE ROLE {rt_role} LOGIN PASSWORD 'probe-password'"))
        db.execute(text(f"GRANT agent_runtime TO {rt_role}"))
        _register_worker(db, vw_role, completed_source["tenant_id"])
        _, job_id, _, _ = _accept_job(db, rt_role, completed_source, kind="initial", model_hash=spec.spec_hash)

    state_dir = _make_state_dir(tmp_path)
    worker_url = str(admin.url.set(username=vw_role, password="probe-password").render_as_string(hide_password=False))
    token = _mint_scoped_jwt(qdrant_admin_key, col)
    sig = tmp_path / "unit_running.sig"

    p1 = _spawn_harness(
        {
            "mode": "kill_during_embedding",
            "db_url": worker_url,
            "qdrant_url": qdrant_url,
            "qdrant_token": token,
            "tenant_id": str(completed_source["tenant_id"]),
            "collection": col,
            "state_dir": str(state_dir),
            "model_dir": str(_MODEL_DIR),
            "manifest_path": str(_MANIFEST),
            "guard_so": str(_GUARD_SO),
            "job_id": str(job_id),
            "signal_file": str(sig),
        }
    )
    unit_name = ""
    try:
        info = _wait_file(sig, timeout_s=25.0, proc=p1).strip().splitlines()
        unit_name = info[0]
        os.kill(p1.pid, signal.SIGKILL)
        assert p1.wait(timeout=10.0) == -signal.SIGKILL

        pending_file = state_dir / "embedding.pending"
        assert pending_file.exists()

        # 啟動第二個獨立 OS Worker 子程序，必被持久 Fence 阻擋啟動
        p2 = _spawn_harness(
            {
                "mode": "process_job",
                "db_url": worker_url,
                "qdrant_url": qdrant_url,
                "qdrant_token": token,
                "tenant_id": str(completed_source["tenant_id"]),
                "collection": col,
                "state_dir": str(state_dir),
                "model_dir": str(_MODEL_DIR),
                "manifest_path": str(_MANIFEST),
                "guard_so": str(_GUARD_SO),
                "job_id": str(job_id),
            }
        )
        out2, err2 = p2.communicate(timeout=20.0)
        assert p2.returncode != 0
        assert "previous embedding cleanup unconfirmed" in err2
    finally:
        if p1.poll() is None:
            p1.kill()
            p1.wait()
        if unit_name:
            subprocess.run(["systemctl", "--user", "kill", "--signal=SIGKILL", unit_name], check=False)
            subprocess.run(["systemctl", "--user", "stop", unit_name], check=False)
    admin.dispose()
