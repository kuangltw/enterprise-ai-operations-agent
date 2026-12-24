"""M2-05-3 U5：Registrar CLI 與 Compose 接線測試。

CLI 測試以假工廠取代資料庫，驗證流程、去識別化與資源釋放。

- Compose 設定測試：需要本機 docker CLI（只用 ``docker compose config``，不需 daemon），
  以 ``RUN_M2_05_COMPOSE_TESTS=1`` 啟用。
- W19 容器測試：需要 Docker daemon 與可對外連線的主機，以 ``RUN_M2_05_COMPOSE_RUNTIME_TESTS=1``
  啟用。會建置 apps/api 映像、以一次性專案名稱啟動 tmpfs agent-db 與 host 網路 listener，
  結束時 ``down --rmi local``（不刪資料卷，也不建立具名 volume）。
"""

import ipaddress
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
    # main() 會在 root handler（含 pytest 的收集器）掛上遮蔽過濾器；不移除會讓之後的測試收不到其他模組的日誌。
    for handler in logging.getLogger().handlers:
        for item in [f for f in handler.filters if isinstance(f, reg._RedactingFilter)]:
            handler.removeFilter(item)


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
    # 固定以 .env.example 取代專案目錄的 .env：Compose 預設會自動讀取 .env，本機部署後其中已有
    # VECTOR_REGISTRAR_DATABASE_URL 等真實值，會讓 Fail-Closed 類測試失效。.env.example 的必填鍵都是空值，
    # 而這裡傳入的環境變數仍然優先於 env-file。
    return subprocess.run(
        [*BASE, "--env-file", ".env.example", *args], cwd=REPO_ROOT, env=env,
        capture_output=True, text=True, timeout=120,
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


# W17：選用的單一租戶 override。只在部署者明確加上這個檔案時才限定租戶；
# 預設（不加 override）仍處理全部有效租戶，由上方的 hardening 測試確認不注入 TENANT_ID。
TENANT_FILES = [*WORKERS[:4], "-f", "docker-compose.workers.tenant.yml", "--profile", "workers"]
TENANT_ID = "3f2b8c1e-5d4a-4e6f-9a7b-0c1d2e3f4a5b"


@compose
def test_tenant_override_fails_closed_without_tenant_id():
    """加了 override 卻沒設租戶時，必須在 Compose 層失敗，不能退回「全部租戶」。"""
    env = {"VECTOR_REGISTRAR_DATABASE_URL": FAKE_URL, "VECTOR_REGISTRAR_MODEL_SPEC_HASH": "a" * 64}
    res = _run([*TENANT_FILES, "config", "--quiet"], env)
    assert res.returncode != 0
    assert "VECTOR_REGISTRAR_TENANT_ID" in res.stderr


@compose
def test_tenant_override_injects_tenant_id_and_keeps_isolation():
    env = {
        "VECTOR_REGISTRAR_DATABASE_URL": FAKE_URL,
        "VECTOR_REGISTRAR_MODEL_SPEC_HASH": "a" * 64,
        "VECTOR_REGISTRAR_TENANT_ID": TENANT_ID,
    }
    res = _run([*TENANT_FILES, "config", "--format", "json"], env)
    assert res.returncode == 0, res.stderr
    cfg = json.loads(res.stdout)
    svc = cfg["services"]["vector-registrar"]
    assert svc["environment"].pop("VECTOR_REGISTRAR_TENANT_ID") == TENANT_ID
    # override 只能加租戶設定：拿掉 TENANT_ID 後，整份服務設定必須與不加 override 的解析結果完全相同
    # （網路、強化設定、depends_on、security_opt、ports 等都不得被動到）。
    base = _run([*WORKERS, "config", "--format", "json"], env)
    assert base.returncode == 0, base.stderr
    assert svc == json.loads(base.stdout)["services"]["vector-registrar"]


@compose
def test_registrar_network_is_internal_and_shared_only_with_agent_db():
    """W19：專用網路必須是 ``internal: true`` 且主機端不配 IPv4，成員只有 Registrar 與 agent-db。

    其他服務（api、web、minio、erp 等）若也加入，Registrar 就能橫向連到它們，
    所以成員集合要完全相等。解析時納入全部 profile，並以實際 Docker 網路名稱判斷成員：
    只看 workers profile 會漏掉其他 profile 的服務；只看網路鍵名會漏掉以相同 ``name:``
    掛上同一個網路的別名鍵（W19 審查 N2）。
    """
    env = {"VECTOR_REGISTRAR_DATABASE_URL": FAKE_URL, "VECTOR_REGISTRAR_MODEL_SPEC_HASH": "a" * 64}
    files = WORKERS[:4]
    res = _run([*files, "--profile", "*", "config", "--format", "json"], env)
    assert res.returncode == 0, res.stderr
    cfg = json.loads(res.stdout)
    net = cfg["networks"]["registrar-db"]
    assert net.get("internal") is True
    # N1：internal 只封鎖轉送；主機端 bridge 若有閘道 IPv4，容器仍可連到主機上監聽 0.0.0.0 的服務。
    assert (net.get("driver_opts") or {}).get("com.docker.network.bridge.inhibit_ipv4") == "true"
    target = net["name"]
    aliases = {key for key, n in cfg["networks"].items() if n.get("name") == target}
    members = {
        name for name, svc in cfg["services"].items() if aliases & set(svc.get("networks") or {})
    }
    assert members == {"vector-registrar", "agent-db"}
    # agent-db 仍須留在主網路，api、migrate 等既有服務才連得到。
    assert "internal" in cfg["services"]["agent-db"]["networks"]


runtime = pytest.mark.skipif(
    os.environ.get("RUN_M2_05_COMPOSE_RUNTIME_TESTS") != "1" or shutil.which("docker") is None,
    reason="需要 RUN_M2_05_COMPOSE_RUNTIME_TESTS=1 與可用的 Docker daemon",
)

# 探針：回報 agent-db、外部 IP、外部 DNS 與主機閘道 listener 是否可達（JSON 一行）。
# 參數：閘道 IP、listener 埠。
_PROBE = r"""
import json, socket, sys
def ok(host, port):
    try:
        socket.create_connection((host, port), timeout=4).close()
        return True
    except OSError:
        return False
def resolves(name):
    try:
        socket.getaddrinfo(name, 443)
        return True
    except OSError:
        return False
gw, port = sys.argv[1], int(sys.argv[2])
print(json.dumps({
    "db": ok("agent-db", 5432),
    "external": any(ok(h, p) for h, p in (("1.1.1.1", 443), ("8.8.8.8", 53))),
    "dns": resolves("example.com"),
    "gateway": bool(gw) and ok(gw, port),
}))
"""


def _override(port: int) -> str:
    """測試專用覆寫。

    - agent-db 改用 tmpfs：不建立具名 volume，結束後只需 down，不必刪資料卷。
    - w19-host-listener：以 host 網路在 Docker 主機（Docker Desktop 為其 VM）監聽 0.0.0.0，
      代表 sshd、監控 agent 這類主機服務，用來驗證 Registrar 經閘道也連不到主機（N1）。
      只服務空的 /tmp，避免暴露原始碼。
    """
    return f"""services:
  agent-db:
    volumes: !reset []
    tmpfs: ["/var/lib/postgresql/data"]
  w19-host-listener:
    build:
      context: ./apps/api
    network_mode: host
    entrypoint: ["python", "-m", "http.server", "{port}", "--bind", "0.0.0.0", "--directory", "/tmp"]
"""


def _inspect(network: str, fmt: str) -> str:
    res = subprocess.run(
        ["docker", "--context", "default", "network", "inspect", "-f", fmt, network],
        capture_output=True, text=True, timeout=60,
    )
    assert res.returncode == 0, res.stderr
    return res.stdout.strip()


def _gateway(network: str) -> str:
    """回傳網路的 IPAM IPv4 閘道（只用於主網路對照組，主網路一定有閘道）。"""
    for gw in _inspect(network, "{{range .IPAM.Config}}{{.Gateway}} {{end}}").split():
        try:
            return str(ipaddress.IPv4Address(gw))
        except ValueError:
            continue
    pytest.fail(f"{network} 沒有 IPv4 閘道")


def _bridge_name(network: str) -> str:
    """Docker 為 bridge 網路在主機建立的介面名稱：預設是 ``br-`` 加網路 ID 前 12 碼。"""
    assert _inspect(network, '{{index .Options "com.docker.network.bridge.name"}}') in ("", "<no value>")
    return "br-" + _inspect(network, "{{.Id}}")[:12]


# 在 host 網路的 listener 容器（與 Docker 主機同一個網路命名空間）讀取介面的 IPv4。
# 回傳 IP 字串；介面存在但沒有 IPv4 時回傳 null；介面不存在時回傳 "NODEV"。
_IFADDR = r"""
import errno, fcntl, json, socket, struct, sys
out = {}
for name in sys.argv[1:]:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        raw = fcntl.ioctl(s.fileno(), 0x8915, struct.pack("256s", name.encode()[:15]))  # SIOCGIFADDR
        out[name] = socket.inet_ntoa(raw[20:24])
    except OSError as e:
        out[name] = None if e.errno == errno.EADDRNOTAVAIL else ("NODEV" if e.errno == errno.ENODEV else repr(e))
    finally:
        s.close()
print(json.dumps(out))
"""


@runtime
def test_registrar_container_reaches_only_agent_db(tmp_path):
    """W19：Registrar 連得到 agent-db，連不到外部 IP、外部 DNS，主機端 bridge 也沒有 IPv4。

    - 對照組：同一支探針先在主網路的 agent-migrate 執行，必須能出網、能經閘道連到主機
      listener。對照組不成立（例如主機離線）時測試失敗，不會因環境斷網而誤判隔離成功（N3）。
    - 主機可達性：inhibit_ipv4 時 IPAM 沒有閘道，原本的閘道位址還會分配給容器（agent-db），
      所以「連某個位址失敗」無法證明主機不可達（N-a／N4）。改為直接讀主機端 bridge 介面：
      registrar-db 的 bridge 必須存在且沒有 IPv4，主網路的 bridge 必須有 IPv4（對照）。
    - 修正前的 RED：Registrar 接主網路時 external=True；只設 internal: true 時主機端 bridge
      有 IPv4，Registrar 經它連到主機 listener（實測 HTTP 200）。
    """
    port = 18000 + os.getpid() % 1000
    override = tmp_path / "w19.override.yml"
    override.write_text(_override(port), encoding="utf-8")
    project = f"w19rt{os.getpid()}"
    files = [*WORKERS[:4], "-f", str(override), "--profile", "workers", "-p", project]
    env = {"VECTOR_REGISTRAR_DATABASE_URL": FAKE_URL, "VECTOR_REGISTRAR_MODEL_SPEC_HASH": "a" * 64}
    run_env = {**os.environ, **BASE_ENV, **env}

    def compose_json(args: list[str]) -> dict:
        res = subprocess.run(
            [*BASE, "--env-file", ".env.example", *files, *args], cwd=REPO_ROOT, env=run_env,
            capture_output=True, text=True, timeout=300,
        )
        lines = [ln for ln in res.stdout.splitlines() if ln.startswith("{")]
        assert res.returncode == 0 and lines, res.stdout + res.stderr
        return json.loads(lines[-1])

    def probe(service: str, gateway: str) -> dict:
        return compose_json(["run", "--rm", "--no-deps", "--entrypoint", "python",
                             service, "-c", _PROBE, gateway, str(port)])

    try:
        up = _run([*files, "up", "-d", "--wait", "--build", "agent-db", "w19-host-listener"], env)
        assert up.returncode == 0, up.stderr
        build = _run([*files, "build", "vector-registrar", "agent-migrate"], env)
        assert build.returncode == 0, build.stderr

        control = probe("agent-migrate", _gateway(f"{project}_internal"))
        assert control["external"] and control["gateway"], f"對照組不成立，無法判定隔離：{control}"

        main_br, reg_br = _bridge_name(f"{project}_internal"), _bridge_name(f"{project}_registrar-db")
        addrs = compose_json(["exec", "-T", "w19-host-listener", "python", "-c", _IFADDR, main_br, reg_br])
        ipaddress.IPv4Address(addrs[main_br])  # 對照：主網路 bridge 有 IPv4，代表讀法有效
        assert addrs[reg_br] is None, f"registrar-db 主機端 bridge 不得有 IPv4：{addrs}"

        registrar = probe("vector-registrar", "")
        assert {k: registrar[k] for k in ("db", "external", "dns")} == {"db": True, "external": False, "dns": False}
    finally:
        # --rmi local：移除本次以專案名稱建置的映像標籤，避免每次執行殘留。
        _run([*files, "down", "--remove-orphans", "--rmi", "local"], env)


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
