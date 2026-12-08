"""M2-05-3 U5：Registrar CLI 與 Compose 接線測試。

CLI 測試以假工廠取代資料庫，驗證流程、去識別化與資源釋放；Compose 測試需要本機 docker CLI
（只用 ``docker compose config``，不需 daemon），以 ``RUN_M2_05_COMPOSE_TESTS=1`` 啟用。
"""

import json
import logging
import os
import shutil
import signal
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from src import vector_job_registrar as reg

REPO_ROOT = Path(__file__).resolve().parents[3]
# 合成假值：執行時組合，避免機密掃描把測試常數誤判為真實憑證。
SECRET = "-".join(("leakpass", "9f3", "SECRET"))
SECRET_URL = f"postgresql+psycopg://leakuser:{SECRET}@127.0.0.1:1/x"


class FakeEngine:
    def __init__(self):
        self.disposed = 0

    def dispose(self):
        self.disposed += 1


class FakeRegistrar:
    """記錄呼叫；可注入各階段例外。"""

    instances: list["FakeRegistrar"] = []
    raise_on: dict[str, BaseException] = {}

    def __init__(self, db_engine, config):
        self.engine = db_engine
        self.calls: list[str] = []
        self.stop_event = None
        FakeRegistrar.instances.append(self)

    def verify_ready(self):
        self.calls.append("verify_ready")
        self._maybe("verify_ready")

    report = None  # 測試可覆寫；預設回傳正常輪次報告

    def run_once(self, stop_event=None):
        self.calls.append("run_once")
        self.stop_event = stop_event
        self._maybe("run_once")
        return self.report if self.report is not None else reg.RegistrationBatchReport()

    def run_forever(self, stop_event):
        self.calls.append("run_forever")
        self.stop_event = stop_event
        self._maybe("run_forever")
        self.engine.dispose()  # 與真實 run_forever 的 finally 一致

    def _maybe(self, name):
        exc = FakeRegistrar.raise_on.get(name)
        if exc is not None:
            raise exc


@pytest.fixture()
def cli(monkeypatch):
    """安裝假工廠並還原訊號處理常式與 sqlalchemy logger 等級。"""
    FakeRegistrar.instances = []
    FakeRegistrar.raise_on = {}
    engine = FakeEngine()
    monkeypatch.setattr(reg, "load_registrar_config_from_env", lambda environ=None: object())
    monkeypatch.setattr(reg, "build_registrar_engine", lambda config: engine)
    monkeypatch.setattr(reg, "VectorJobRegistrar", FakeRegistrar)
    FakeRegistrar.report = None
    saved = {s: signal.getsignal(s) for s in (signal.SIGINT, signal.SIGTERM)}
    names = ("sqlalchemy", "sqlalchemy.engine", "sqlalchemy.pool")
    levels = {n: logging.getLogger(n).level for n in names}
    for n in names:
        logging.getLogger(n).setLevel(logging.INFO)
    yield engine
    for s, h in saved.items():
        signal.signal(s, h)
    for n, lv in levels.items():
        logging.getLogger(n).setLevel(lv)


def test_once_runs_verify_then_run_once_and_returns_zero(cli):
    assert reg.main(["--once"]) == 0
    assert FakeRegistrar.instances[0].calls == ["verify_ready", "run_once"]
    assert cli.disposed >= 1


def test_default_runs_run_forever_with_stop_event(cli):
    assert reg.main([]) == 0
    r = FakeRegistrar.instances[0]
    assert r.calls == ["verify_ready", "run_forever"]
    assert isinstance(r.stop_event, threading.Event)
    assert cli.disposed >= 1


def test_sigterm_handler_only_sets_stop_event(cli, monkeypatch):
    holder = {}

    def fake_forever(self, stop_event):
        handler = signal.getsignal(signal.SIGTERM)
        assert callable(handler)
        assert not stop_event.is_set()
        handler(signal.SIGTERM, None)
        # 處理常式改由輔助執行緒 set（D01），事件非同步生效，需有限等待。
        holder["set"] = stop_event.wait(2)

    monkeypatch.setattr(FakeRegistrar, "run_forever", fake_forever)
    assert reg.main([]) == 0
    assert holder["set"] is True


def test_missing_config_returns_nonzero_without_secret(cli, monkeypatch, capsys, caplog):
    def boom(environ=None):
        raise reg.UnsafeWorkerConfiguration("VECTOR_REGISTRAR_DATABASE_URL is required")

    monkeypatch.setattr(reg, "load_registrar_config_from_env", boom)
    monkeypatch.setenv("VECTOR_REGISTRAR_DATABASE_URL", SECRET_URL)
    with caplog.at_level(logging.DEBUG):
        rc = reg.main([])
    out = capsys.readouterr()
    assert rc != 0
    assert SECRET not in caplog.text + out.out + out.err
    assert "UnsafeWorkerConfiguration" in caplog.text
    assert any(r.levelno == logging.CRITICAL for r in caplog.records)


def test_exception_message_secret_never_logged_and_no_traceback(cli, capsys, caplog):
    FakeRegistrar.raise_on = {"verify_ready": RuntimeError(f"connect failed {SECRET_URL}")}
    with caplog.at_level(logging.DEBUG):
        rc = reg.main([])
    out = capsys.readouterr()
    combined = caplog.text + out.out + out.err
    assert rc != 0
    assert SECRET not in combined
    assert "Traceback" not in combined
    assert all(r.exc_info is None for r in caplog.records)
    assert "RuntimeError" in caplog.text
    assert cli.disposed >= 1


def test_fatal_error_logs_stage_and_sqlstate(cli, caplog):
    FakeRegistrar.raise_on = {"run_once": reg.RegistrarFatalError("scan", "42501", "ProgrammingError")}
    with caplog.at_level(logging.DEBUG):
        rc = reg.main(["--once"])
    assert rc != 0
    assert "stage=scan" in caplog.text and "sqlstate=42501" in caplog.text
    assert cli.disposed >= 1


def test_keyboard_interrupt_returns_zero_and_disposes(cli):
    FakeRegistrar.raise_on = {"run_forever": KeyboardInterrupt()}
    assert reg.main([]) == 0
    assert cli.disposed >= 1


def test_engine_build_failure_returns_nonzero(cli, monkeypatch, caplog):
    def boom(config):
        raise reg.UnsafeWorkerConfiguration("unsafe")

    monkeypatch.setattr(reg, "build_registrar_engine", boom)
    assert reg.main([]) != 0


def test_unknown_argument_exits_nonzero_via_systemexit(cli):
    with pytest.raises(SystemExit) as ei:
        reg.main(["--bogus"])
    assert ei.value.code != 0


def test_sqlalchemy_loggers_at_warning_or_higher_after_run(cli):
    reg.main(["--once"])
    for name in ("sqlalchemy", "sqlalchemy.engine", "sqlalchemy.pool"):
        assert logging.getLogger(name).level >= logging.WARNING


def test_signal_handlers_restored_after_main(cli):
    before = signal.getsignal(signal.SIGTERM)
    reg.main([])
    assert signal.getsignal(signal.SIGTERM) is before


def test_module_is_runnable_as_script_and_missing_env_fails_closed():
    env = {k: v for k, v in os.environ.items() if not k.startswith("VECTOR_REGISTRAR_")}
    env["VECTOR_REGISTRAR_TENANT_ID"] = ""  # 不得被當成全租戶；且缺 URL
    res = subprocess.run(
        [sys.executable, "-m", "src.vector_job_registrar", "--once"],
        cwd=REPO_ROOT / "apps" / "api",
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert res.returncode != 0
    assert "Traceback" not in res.stdout + res.stderr


# ---------------------------------------------------------------------------
# Compose
# ---------------------------------------------------------------------------

compose = pytest.mark.skipif(
    os.environ.get("RUN_M2_05_COMPOSE_TESTS") != "1" or shutil.which("docker") is None,
    reason="需要 RUN_M2_05_COMPOSE_TESTS=1 與本機 docker CLI",
)

BASE = ["docker", "--context", "default", "compose"]
WORKERS = ["-f", "docker-compose.yml", "-f", "docker-compose.workers.yml", "--profile", "workers"]
FAKE_URL = "postgresql+psycopg://u:p@db:5432/x"
# 主檔的 ${VAR:?} 必填值；皆為明顯假值。
BASE_ENV = {
    "AGENT_DB_NAME": "x", "AGENT_DB_USER": "x", "AGENT_DB_PASSWORD": "x",
    "ERP_DB_NAME": "x", "ERP_DB_USER": "x", "ERP_DB_PASSWORD": "x",
    "MINIO_ROOT_USER": "x", "MINIO_ROOT_PASSWORD": "x",
    "AGENT_RUNTIME_DATABASE_URL": "postgresql+psycopg://u:p@agent-db:5432/x",
}


def _run(args, extra_env=None):
    env = {k: v for k, v in os.environ.items() if not k.startswith("VECTOR_REGISTRAR_")}
    env.update(BASE_ENV)
    env.update(extra_env or {})
    return subprocess.run(
        [*BASE, *args], cwd=REPO_ROOT, env=env, capture_output=True, text=True, timeout=120
    )


@compose
def test_default_config_with_env_example_succeeds_and_excludes_registrar():
    # 清掉宿主的相關變數，確保只由 .env.example 提供值（與 M1 CI 的驗證方式一致）。
    clean = {k: v for k, v in os.environ.items() if not k.startswith(("VECTOR_REGISTRAR_", "AGENT_", "ERP_", "MINIO_"))}
    ex = ["--env-file", ".env.example"]
    quiet = subprocess.run([*BASE, *ex, "config", "--quiet"], cwd=REPO_ROOT, env=clean,
                           capture_output=True, text=True, timeout=120)
    assert quiet.returncode == 0, quiet.stderr
    svcs = subprocess.run([*BASE, *ex, "config", "--services"], cwd=REPO_ROOT, env=clean,
                          capture_output=True, text=True, timeout=120)
    assert svcs.returncode == 0, svcs.stderr
    assert "vector-registrar" not in svcs.stdout.split()


@compose
def test_workers_override_fails_closed_without_database_url():
    res = _run([*WORKERS, "config", "--quiet"])
    assert res.returncode != 0
    assert "VECTOR_REGISTRAR_DATABASE_URL" in res.stderr


@compose
def test_workers_override_resolved_service_matches_hardening_contract():
    env = {
        "VECTOR_REGISTRAR_DATABASE_URL": FAKE_URL,
        "VECTOR_REGISTRAR_MODEL_SPEC_HASH": "a" * 64,
    }
    res = _run([*WORKERS, "config", "--format", "json"], env)
    assert res.returncode == 0, res.stderr
    svc = json.loads(res.stdout)["services"]["vector-registrar"]
    assert not svc.get("ports")
    assert str(svc["user"]) == "65532:65532"
    assert svc["profiles"] == ["workers"]
    assert svc["command"] == ["python", "-m", "src.vector_job_registrar"]
    # W19：只接專用的 internal 網路，不得接主檔的一般 bridge（可對外連線）。
    assert list(svc["networks"]) == ["registrar-db"]
    keys = set(svc["environment"])
    assert keys <= {"PYTHONDONTWRITEBYTECODE"} | {k for k in keys if k.startswith("VECTOR_REGISTRAR_")}
    assert "PYTHONDONTWRITEBYTECODE" in keys
    assert "VECTOR_REGISTRAR_TENANT_ID" not in keys
    assert svc["environment"]["VECTOR_REGISTRAR_DATABASE_URL"] == FAKE_URL
    assert svc["depends_on"]["agent-migrate"]["condition"] == "service_completed_successfully"
    assert svc["depends_on"]["agent-db"]["condition"] == "service_healthy"
    assert svc.get("read_only") is True
    assert svc.get("cap_drop") == ["ALL"]
    assert "no-new-privileges:true" in svc.get("security_opt", [])
    assert svc["build"]["context"].replace("\\", "/").endswith("apps/api")


@compose
def test_registrar_network_is_internal_and_shared_only_with_agent_db():
    """W19：專用網路必須是 ``internal: true``，且只有 Registrar 與 agent-db 加入。

    其他服務（api、web、minio、erp 等）若也加入，Registrar 就能橫向連到它們，
    隔離意義只剩「不能出網」，所以成員集合要完全相等。
    """
    env = {"VECTOR_REGISTRAR_DATABASE_URL": FAKE_URL, "VECTOR_REGISTRAR_MODEL_SPEC_HASH": "a" * 64}
    res = _run([*WORKERS, "config", "--format", "json"], env)
    assert res.returncode == 0, res.stderr
    cfg = json.loads(res.stdout)
    assert cfg["networks"]["registrar-db"].get("internal") is True
    members = {name for name, svc in cfg["services"].items() if "registrar-db" in (svc.get("networks") or {})}
    assert members == {"vector-registrar", "agent-db"}
    # agent-db 仍須留在主網路，api、migrate 等既有服務才連得到。
    assert "internal" in cfg["services"]["agent-db"]["networks"]


runtime = pytest.mark.skipif(
    os.environ.get("RUN_M2_05_COMPOSE_RUNTIME_TESTS") != "1" or shutil.which("docker") is None,
    reason="需要 RUN_M2_05_COMPOSE_RUNTIME_TESTS=1 與可用的 Docker daemon",
)

# 在 Registrar 映像中執行的探針：能連到 agent-db:5432，但連不到外部位址。
# 兩個方向都要驗：只驗「出不去」時，網路整個壞掉也會通過。
_PROBE = r"""
import socket, sys
def ok(host, port):
    try:
        socket.create_connection((host, port), timeout=4).close()
        return True
    except OSError:
        return False
db = ok("agent-db", 5432)
ext = any(ok(h, p) for h, p in (("1.1.1.1", 443), ("8.8.8.8", 53)))
print(f"db={db} external={ext}")
sys.exit(0 if db and not ext else 3)
"""

# 測試專用覆寫：agent-db 改用 tmpfs，不建立具名 volume，結束後只需 down，不必刪資料卷。
_TMPFS_OVERRIDE = """services:
  agent-db:
    volumes: !reset []
    tmpfs: ["/var/lib/postgresql/data"]
"""


@runtime
def test_registrar_container_reaches_agent_db_but_not_external(tmp_path):
    override = tmp_path / "tmpfs.override.yml"
    override.write_text(_TMPFS_OVERRIDE, encoding="utf-8")
    project = f"w19rt{os.getpid()}"
    files = [*WORKERS[:4], "-f", str(override), "--profile", "workers", "-p", project]
    env = {"VECTOR_REGISTRAR_DATABASE_URL": FAKE_URL, "VECTOR_REGISTRAR_MODEL_SPEC_HASH": "a" * 64}
    try:
        up = _run([*files, "up", "-d", "--wait", "agent-db"], env)
        assert up.returncode == 0, up.stderr
        probe = subprocess.run(
            [*BASE, *files, "run", "--rm", "--no-deps", "--build", "--entrypoint", "python",
             "vector-registrar", "-c", _PROBE],
            cwd=REPO_ROOT, env={**os.environ, **BASE_ENV, **env}, capture_output=True, text=True, timeout=600,
        )
        assert "db=True external=False" in probe.stdout, probe.stdout + probe.stderr
        assert probe.returncode == 0
    finally:
        _run([*files, "down", "--remove-orphans"], env)


def test_env_example_lists_empty_registrar_keys_without_tenant_id():
    lines = (REPO_ROOT / ".env.example").read_text(encoding="utf-8").splitlines()
    assigned = {ln.split("=", 1)[0]: ln.split("=", 1)[1] for ln in lines if ln.startswith("VECTOR_REGISTRAR_")}
    assert "VECTOR_REGISTRAR_DATABASE_URL" in assigned
    assert "VECTOR_REGISTRAR_MODEL_SPEC_HASH" in assigned
    assert "VECTOR_REGISTRAR_TENANT_ID" not in assigned
    assert all(v == "" for v in assigned.values())


# ---------------------------------------------------------------------------
# 審查 P3 補正：N1（函式庫 traceback）、D01（訊號不可重入）、D02（--once 訊號與退出碼）
# ---------------------------------------------------------------------------

LIB_MARKER = "LIBMARKER-7c1e"


def test_library_error_with_exc_info_is_redacted_to_class_name_only(cli, monkeypatch, capsys):
    """N1：SQLAlchemy pool 以 ``exc_info=True`` 記 ERROR 時，不得輸出 traceback、例外原文或密碼。"""
    root = logging.getLogger()
    saved_level = root.level
    monkeypatch.setattr(root, "handlers", [])  # 讓 basicConfig 真的安裝 main 自己的 stderr handler

    def run_once(self, stop_event=None):
        try:
            raise RuntimeError(f"reset failed {LIB_MARKER} {SECRET_URL}")
        except RuntimeError:
            logging.getLogger("sqlalchemy.pool").error("Exception during reset: %s", SECRET_URL, exc_info=True)
        return reg.RegistrationBatchReport()

    monkeypatch.setattr(FakeRegistrar, "run_once", run_once)
    try:
        assert reg.main(["--once"]) == 0
    finally:
        root.setLevel(saved_level)
    err = capsys.readouterr().err
    assert "sqlalchemy.pool" in err and "RuntimeError" in err  # 仍保留可診斷的最小資訊
    assert "Traceback" not in err
    assert LIB_MARKER not in err
    assert SECRET not in err


def test_signal_handler_does_not_block_when_stop_event_lock_is_held(cli, monkeypatch):
    """D01：主執行緒正持有 Event 內部鎖時收到訊號，處理常式不得取同一把鎖而自鎖。"""
    box = {}

    def fake_forever(self, stop_event):
        handler = signal.getsignal(signal.SIGTERM)
        done = threading.Event()
        stop_event._cond.acquire()  # 模擬 wait() 取鎖期間被訊號打斷
        try:
            t = threading.Thread(target=lambda: (handler(signal.SIGTERM, None), done.set()), daemon=True)
            t.start()
            box["returned_in_time"] = done.wait(1)
        finally:
            stop_event._cond.release()
        box["eventually_set"] = stop_event.wait(2)

    monkeypatch.setattr(FakeRegistrar, "run_forever", fake_forever)
    assert reg.main([]) == 0
    assert box["returned_in_time"] is True
    assert box["eventually_set"] is True


def test_once_installs_signal_handler_before_verify_ready_and_passes_stop_event(cli, monkeypatch):
    seen = {}

    def verify(self):
        h = signal.getsignal(signal.SIGTERM)
        seen["installed_before_verify"] = callable(h) and h is not signal.SIG_DFL
        seen["handler"] = h

    monkeypatch.setattr(FakeRegistrar, "verify_ready", verify)
    assert reg.main(["--once"]) == 0
    assert seen["installed_before_verify"] is True
    ev = FakeRegistrar.instances[0].stop_event
    assert isinstance(ev, threading.Event)
    seen["handler"](signal.SIGTERM, None)  # main 結束後處理常式已還原，這裡直接呼叫舊的
    assert ev.wait(2) is True


def test_once_returns_75_when_early_backoff_triggered(cli, caplog):
    FakeRegistrar.report = reg.RegistrationBatchReport(accepted=2, early_backoff_triggered=True)
    with caplog.at_level(logging.INFO):
        assert reg.main(["--once"]) == 75
    assert "accepted=2" in caplog.text
    assert cli.disposed >= 1


def test_once_returns_zero_for_normal_round(cli):
    FakeRegistrar.report = reg.RegistrationBatchReport(accepted=1)
    assert reg.main(["--once"]) == 0
