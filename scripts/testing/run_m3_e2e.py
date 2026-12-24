"""執行隔離的 M3 瀏覽器 E2E：真實 API、Worker、Demo ERP 與 PostgreSQL；資料全在 tmpfs，結束即關閉。

預設使用固定回覆的假模型，只驗證畫面與流程。最終驗收加上 ``--real-model host.docker.internal:<port>`` 使用真實 Ollama，
並以環境變數提供 OLLAMA_MODEL、OLLAMA_MODEL_DIGEST、OLLAMA_EXPECTED_VERSION。

用法：``python scripts/testing/run_m3_e2e.py [--real-model 位址] [Playwright 參數...]``
"""

import argparse
import os
import secrets
import shutil
import subprocess
import sys
from uuid import uuid4

from run_m1_e2e import ROOT, WEB, free_port

FILES = ("docker-compose.e2e.yml", "docker-compose.agent.yml", "docker-compose.m3-e2e.yml")
SEED = ("E2E_PRIMARY_USER_ID", "E2E_OTHER_USER_ID", "E2E_USER_EMAIL", "E2E_OTHER_EMAIL", "E2E_USER_PASSWORD",
        "E2E_TENANT_A_ID", "E2E_TENANT_B_ID", "E2E_TENANT_C_ID")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--real-model", default="")
    options, playwright = parser.parse_known_args()
    docker, npm = shutil.which("docker"), shutil.which("npm")
    if not docker or not npm:
        print("需要 Docker Compose 與 npm 才能執行 E2E。", file=sys.stderr)
        return 1
    run_id, worker_password = uuid4().hex, secrets.token_hex(24)
    env = {**os.environ, "E2E_DB_PASSWORD": secrets.token_hex(24), "E2E_API_DB_PASSWORD": secrets.token_hex(24),
           "E2E_JWT_KEY": secrets.token_hex(48), "ERP_SERVICE_SIGNING_KEY": secrets.token_hex(32),
           "AGENT_WORKER_DATABASE_URL": f"postgresql+psycopg://e2e_worker:{worker_password}@agent-db:5432/e2e",
           "E2E_WEB_PORT": str(free_port()), "E2E_USER_PASSWORD": secrets.token_urlsafe(32),
           "E2E_USER_EMAIL": f"m3-primary-{run_id}@example.invalid", "E2E_OTHER_EMAIL": f"m3-other-{run_id}@example.invalid",
           **{name: str(uuid4()) for name in SEED if name.endswith("_ID")}, "M3_OLLAMA_UPSTREAM": options.real_model}
    if not options.real_model:
        env.update(OLLAMA_MODEL="fake:latest", OLLAMA_MODEL_DIGEST="a" * 64, OLLAMA_EXPECTED_VERSION="0.0.1")
    compose = [docker, "compose", "-p", f"m3e2e{secrets.token_hex(4)}"]
    for name in FILES:
        compose += ["-f", str(ROOT / name)]

    def run(*arguments: str, **extra) -> None:
        subprocess.run([*compose, *arguments], cwd=ROOT, env=env, check=True, stdout=subprocess.DEVNULL, **extra)

    try:
        run("build", "-q")
        run("run", "--rm", "-T", "agent-migrate", stderr=subprocess.DEVNULL)
        member = "WITH INHERIT TRUE, SET FALSE, ADMIN FALSE;"
        run("exec", "-T", "agent-db", "psql", "-U", "e2e", "-d", "e2e", "-v", "ON_ERROR_STOP=1", text=True, input=(
            f"CREATE ROLE e2e_api LOGIN PASSWORD '{env['E2E_API_DB_PASSWORD']}';\nGRANT agent_runtime TO e2e_api {member}\n"
            f"CREATE ROLE e2e_worker LOGIN PASSWORD '{worker_password}';\n"
            f"GRANT agent_runtime TO e2e_worker {member}\nGRANT agent_run_worker TO e2e_worker {member}\n"))
        run("run", "--rm", "-T", "demo-erp", "seed-demo")
        run("up", "-d", "--wait")
        for script in ("tests/e2e_seed.py", "tests/m3_e2e_seed.py"):
            run("run", "--rm", "--no-deps", "-T", *(item for name in SEED for item in ("-e", name)), "-e", "PYTHONPATH=/app",
                "agent-migrate", "python", script)
        test_env = {**os.environ, **{name: env[name] for name in SEED}, "E2E_BASE_URL": f"http://127.0.0.1:{env['E2E_WEB_PORT']}",
                    "E2E_REAL_MODEL": "1" if options.real_model else ""}
        code = subprocess.run([npm, "run", "test:e2e", "--", *playwright], cwd=WEB, env=test_env).returncode
        logs = subprocess.run([*compose, "logs", "--no-color", "agent-worker"], cwd=ROOT, env=env, capture_output=True,
                              text=True, encoding="utf-8").stdout
        # 真實行程的日誌同樣不得含問題、商品、倉庫或密鑰。
        leaked = [name for name, value in (("商品代碼", "SKU-"), ("倉庫代碼", "WH-0"), ("問題內容", "補貨"),
                                           ("ERP 密鑰", env["ERP_SERVICE_SIGNING_KEY"]), ("資料庫密碼", worker_password)) if value in logs]
        if leaked or "agent_run run=" not in logs:
            print("Worker 日誌檢查失敗：" + ("、".join(leaked) or "沒有執行紀錄"), file=sys.stderr)
            return 1
        if code:
            print(logs[-4000:], file=sys.stderr)
        return code
    except subprocess.CalledProcessError as error:
        # 不輸出完整指令，避免帶出測試憑證。
        print(f"M3 E2E 環境準備失敗（exit {error.returncode}）。", file=sys.stderr)
        subprocess.run([*compose, "ps", "-a"], cwd=ROOT, env=env, check=False)
        subprocess.run([*compose, "logs", "--no-color", "--tail", "20", "agent-worker", "demo-erp", "ollama", "api"], cwd=ROOT, env=env, check=False)
        return 1
    finally:
        # 只移除本次專案名稱底下的容器、網路、暫存資料卷與本次建置的映像。
        subprocess.run([*compose, "down", "--volumes", "--rmi", "local", "--timeout", "10"], cwd=ROOT, env=env, capture_output=True, check=False)


if __name__ == "__main__":
    sys.exit(main())
