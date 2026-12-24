"""以拋棄式容器執行 M3 整合測試：PostgreSQL 16、真實 Demo ERP 與 Linux 測試環境。

- API 含只能在 Linux 執行的模組（fcntl），因此測試在容器內以一般帳號執行；原始碼以唯讀方式掛載。
- 完整升級（0001～head）在任何測試連線之前完成：Migration 要求沒有其他連線。
- 密碼與密鑰每次隨機產生，只放環境變數，不出現在命令列。
- 任一步驟失敗即非零結束；只清理本次建立的容器與網路。映像保留供下次加速。

用法：``python scripts/testing/run_m3_isolated.py [pytest 參數...]``；未指定測試檔時執行全部 M3 測試。
"""

import os
from pathlib import Path
import secrets
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[2]
TEST_IMAGE, ERP_IMAGE = "eaia-m3-test:local", "eaia-m3-erp:local"
DOCKERFILE = """FROM python:3.12-slim
COPY requirements.txt requirements-dev.txt /tmp/
RUN pip install --no-cache-dir -q -r /tmp/requirements-dev.txt
"""


def docker(*args: str, env: dict | None = None, **options) -> subprocess.CompletedProcess:
    return subprocess.run(["docker", *args], env=env, check=True, text=True, encoding="utf-8", **options)


def wait_for(description: str, *command: str) -> None:
    for _ in range(120):
        if subprocess.run(["docker", *command], capture_output=True).returncode == 0:
            return
        time.sleep(0.5)
    raise RuntimeError(f"{description} 未就緒")


def main() -> int:
    suffix = secrets.token_hex(4)
    network, agent_db, erp_db, erp = (f"m3-{name}-{suffix}" for name in ("net", "agent-db", "erp-db", "erp"))
    password, key = secrets.token_hex(16), secrets.token_hex(32)
    env = {**os.environ, "POSTGRES_PASSWORD": password, "ERP_SERVICE_SIGNING_KEY": key,
           "ConnectionStrings__ErpDb": f"Host=erp-db;Database=postgres;Username=postgres;Password={password}",
           "DATABASE_URL": f"postgresql+psycopg://postgres:{password}@agent-db/postgres",
           "JWT_SIGNING_KEY": secrets.token_hex(32)}
    docker("build", "-q", "-t", TEST_IMAGE, "-f", "-", str(ROOT / "apps" / "api"), input=DOCKERFILE, stdout=subprocess.DEVNULL)
    docker("build", "-q", "-t", ERP_IMAGE, str(ROOT / "apps" / "demo-erp"), stdout=subprocess.DEVNULL)
    started: list[str] = []
    docker("network", "create", network, stdout=subprocess.DEVNULL)
    try:
        for name, alias in ((agent_db, "agent-db"), (erp_db, "erp-db")):
            docker("run", "-d", "--name", name, "--network", network, "--network-alias", alias, "-e", "POSTGRES_PASSWORD",
                   "--tmpfs", "/var/lib/postgresql/data", "postgres:16-alpine", env=env, stdout=subprocess.DEVNULL)
            started.append(name)
        for name in (agent_db, erp_db):
            # 以 TCP 檢查：初始化期間的暫時伺服器只聽 Unix socket，不會被誤判為就緒。
            wait_for(name, "exec", name, "pg_isready", "-h", "127.0.0.1", "-U", "postgres")
        erp_env = ("-e", "ConnectionStrings__ErpDb", "-e", "ERP_SERVICE_SIGNING_KEY")
        docker("run", "--rm", "--network", network, *erp_env, ERP_IMAGE, "seed-demo", env=env)
        docker("run", "-d", "--name", erp, "--network", network, "--network-alias", "demo-erp", *erp_env, ERP_IMAGE,
               env=env, stdout=subprocess.DEVNULL)
        started.append(erp)
        arguments = sys.argv[1:]
        if not any(argument.startswith("tests/") for argument in arguments):
            tests = ROOT / "apps" / "api" / "tests"
            arguments = [f"tests/{path.name}" for path in sorted(tests.glob("test_m3_*.py"))] + arguments
        return subprocess.run([
            "docker", "run", "--rm", "--user", "1000:1000", "--network", network, "-v", f"{ROOT}:/repo:ro", "-w", "/repo/apps/api",
            "-e", "DATABASE_URL", "-e", "ERP_SERVICE_SIGNING_KEY", "-e", "JWT_SIGNING_KEY", "-e", "RUN_M3_POSTGRES_TESTS=1",
            "-e", "ERP_BASE_URL=http://demo-erp:8080", "-e", "PYTHONDONTWRITEBYTECODE=1", TEST_IMAGE,
            "sh", "-c", 'alembic upgrade head 2>/tmp/alembic.log || { cat /tmp/alembic.log; exit 1; }; '
            'exec python -m pytest -p no:cacheprovider -q -rs --tb=short "$@"', "run", *arguments], env=env).returncode
    finally:
        for name in started:
            subprocess.run(["docker", "rm", "-f", name], capture_output=True, check=False)
        subprocess.run(["docker", "network", "rm", network], capture_output=True, check=False)


if __name__ == "__main__":
    raise SystemExit(main())
