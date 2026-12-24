"""以一次性 PostgreSQL 16 執行 M3 的 Migration 0026 與 Agent 執行紀錄整合測試。

在主機的 Python 執行測試，資料庫用拋棄式容器；完整升級（0001～head）在任何測試連線之前完成。
任一步驟失敗即非零結束。只清理本次建立的容器。

用法：``python scripts/testing/run_m3_postgres_isolated.py [pytest 參數...]``
"""

import os
from pathlib import Path
import secrets
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[2]
TESTS = ["tests/test_m3_agent_runs_postgres.py", "tests/test_m3_agent_api_postgres.py",
         "tests/test_m3_agent_worker_postgres.py"]


def main() -> int:
    password, name = secrets.token_hex(16), f"m3-pg-{secrets.token_hex(4)}"
    # 密碼只放環境變數，不出現在命令列。
    docker_env = {**os.environ, "POSTGRES_PASSWORD": password}
    subprocess.run(["docker", "run", "-d", "--rm", "--name", name, "-e", "POSTGRES_PASSWORD",
                    "--tmpfs", "/var/lib/postgresql/data", "-p", "127.0.0.1::5432", "postgres:16-alpine"],
                   env=docker_env, check=True, capture_output=True)
    try:
        port = subprocess.run(["docker", "port", name, "5432"], check=True, capture_output=True,
                              text=True).stdout.strip().rsplit(":", 1)[1]
        # 以 TCP 檢查：初始化期間的暫時伺服器只聽 Unix socket，不會被誤判為就緒。
        for _ in range(80):
            if subprocess.run(["docker", "exec", name, "pg_isready", "-h", "127.0.0.1", "-U", "postgres"],
                              capture_output=True).returncode == 0:
                break
            time.sleep(0.5)
        else:
            raise RuntimeError("PostgreSQL 未就緒")
        env = {**os.environ, "RUN_M3_POSTGRES_TESTS": "1", "PYTHONUTF8": "1",
               "DATABASE_URL": f"postgresql+psycopg://postgres:{password}@127.0.0.1:{port}/postgres"}
        api = ROOT / "apps" / "api"
        subprocess.run([sys.executable, "-m", "alembic", "upgrade", "head"], cwd=api, env=env, check=True)
        existing = [test for test in TESTS if (api / test).exists()]
        return subprocess.run([sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-q", "-rs",
                               "--tb=short", *existing, *sys.argv[1:]], cwd=api, env=env).returncode
    finally:
        subprocess.run(["docker", "stop", name], capture_output=True, check=False)


if __name__ == "__main__":
    raise SystemExit(main())
