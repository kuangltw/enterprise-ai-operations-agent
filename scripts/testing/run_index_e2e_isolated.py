"""一次性隔離端到端整合測試啟動器（Upload → MinIO GET → 無網路 Parser 容器 → PostgreSQL 寫回與伺服器端日誌脫敏）。

本腳本在宿主端驗證本機 Docker Daemon、從 `apps/api/pdf_parser.Dockerfile` 建置並鎖定不可變 `sha256:` 映像、
啟動一次性綁定 `127.0.0.1` 之隔離 PostgreSQL（強制 `log_parameter_max_length=0` / `terse`）與 MinIO 容器，
執行 `alembic upgrade head`（升至 `0016_index_cancel_lease`）與 `pytest apps/api/tests/test_index_e2e_isolated.py`，
最後確保所有臨時容器、映像 tag 與暫存目錄完全清除（不操作正式資料庫與 MinIO）。
"""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import secrets
import shutil
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from urllib.error import URLError
from urllib.request import urlopen
from uuid import uuid4


def _sanitized_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env: dict[str, str] = {}
    for key in ("PATH", "HOME", "USER", "LOGNAME", "LANG", "LC_ALL", "XDG_RUNTIME_DIR", "TEMP", "TMP"):
        val = os.environ.get(key)
        if val is not None:
            env[key] = val
    if extra:
        env.update(extra)
    return env


def _docker_context() -> str:
    return "desktop-linux" if sys.platform == "win32" else "default"


def _verify_local_docker(ctx: str) -> None:
    res = subprocess.run(
        ["docker", "--context", ctx, "context", "inspect", ctx, "--format", "{{.Endpoints.docker.Host}}"],
        check=True,
        capture_output=True,
        text=True,
        timeout=10,
        env=_sanitized_env(),
    )
    endpoint = res.stdout.strip()
    if endpoint not in ("unix:///var/run/docker.sock", "npipe:////./pipe/dockerDesktopLinuxEngine"):
        raise RuntimeError(f"僅允許本機 Docker daemon，偵測到非預期端點: {endpoint}")


def _host_port(ctx: str, container_name: str, container_port: str) -> int:
    res = subprocess.run(
        ["docker", "--context", ctx, "port", container_name, container_port],
        check=True,
        capture_output=True,
        text=True,
        timeout=10,
        env=_sanitized_env(),
    )
    line = res.stdout.strip().splitlines()[0]
    return int(line.rsplit(":", 1)[1])


def _wait_tcp(host: str, port: int, deadline_sec: float = 30.0) -> None:
    end = time.monotonic() + deadline_sec
    while time.monotonic() < end:
        try:
            with socket.create_connection((host, port), timeout=1.0):
                return
        except OSError:
            time.sleep(0.25)
    raise TimeoutError(f"無法連線至 {host}:{port}")


def _wait_minio(port: int, deadline_sec: float = 30.0) -> None:
    end = time.monotonic() + deadline_sec
    while time.monotonic() < end:
        try:
            with urlopen(f"http://127.0.0.1:{port}/minio/health/ready", timeout=1.0):
                return
        except (URLError, TimeoutError, OSError):
            time.sleep(0.25)
    raise TimeoutError(f"MinIO 127.0.0.1:{port} 未就緒")


def _extract_api_site_packages(ctx: str, target_dir: Path) -> None:
    """從本機既有的 API 映像複製唯讀 site-packages，無須聯網下載。"""
    probe_name = f"m2-e2e-pkg-{uuid4().hex[:10]}"
    env = _sanitized_env()
    subprocess.run(
        ["docker", "--context", ctx, "create", "--pull=never", "--name", probe_name, "enterprise-ai-operations-agent-api:latest"],
        check=True,
        capture_output=True,
        text=True,
        timeout=20,
        env=env,
    )
    try:
        subprocess.run(
            ["docker", "--context", ctx, "cp", f"{probe_name}:/usr/local/lib/python3.12/site-packages", str(target_dir)],
            check=True,
            capture_output=True,
            text=True,
            timeout=60,
            env=env,
        )
    finally:
        subprocess.run(
            ["docker", "--context", ctx, "rm", "-f", probe_name],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
            env=env,
        )


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """只允許選擇既定測試檔內的案例；不轉送任意 pytest 選項。"""
    parser = argparse.ArgumentParser(description="一次性隔離索引 E2E 測試")
    parser.add_argument("-k", dest="expression", metavar="EXPR",
                        help="pytest 案例名稱選擇式；指定時僅屬局部驗證")
    parser.add_argument("--systemd-parser", action="store_true",
                        help="驗證 Linux systemd Parser 路徑，須先安裝隔離測試用執行根目錄")
    args = parser.parse_args(argv)
    if args.expression is not None and (
        not args.expression.strip() or args.expression.lstrip().startswith("-")
    ):
        parser.error("-k 必須為非空案例名稱選擇式")
    return args


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    root = Path(__file__).resolve().parents[2]
    api_dir = root / "apps" / "api"
    ctx = _docker_context()
    _verify_local_docker(ctx)

    run_id = uuid4().hex[:12]
    pg_name = f"m2-e2e-pg-{run_id}"
    minio_name = f"m2-e2e-minio-{run_id}"
    parser_tag = f"m2-pdf-parser-e2e:{run_id}"

    pg_pw = secrets.token_hex(24)
    minio_root = "minioadmin_" + secrets.token_hex(6)
    minio_pw = secrets.token_hex(24)
    env_clean = _sanitized_env()

    with TemporaryDirectory(prefix="m2-e2e-") as tmp_str:
        tmp_path = Path(tmp_str)
        os.chmod(tmp_path, 0o700)

        # 1. 建置並鎖定不可變 sha256 Parser 映像
        iid_file = tmp_path / "parser.iid"
        subprocess.run(
            [
                "docker", "--context", ctx, "build",
                "--iidfile", str(iid_file),
                "-f", str(api_dir / "pdf_parser.Dockerfile"),
                "-t", parser_tag,
                str(api_dir),
            ],
            check=True,
            timeout=180,
            env=env_clean,
        )
        parser_image_id = iid_file.read_text(encoding="ascii").strip()
        if not parser_image_id.startswith("sha256:"):
            raise RuntimeError(f"非預期 Parser 映像 ID: {parser_image_id}")

        # 2. 準備暫存工作區副本（使用正式 0001..0015 Alembic Migration）
        work_api = tmp_path / "api"
        shutil.copytree(api_dir, work_api, ignore=shutil.ignore_patterns("__pycache__", ".pytest_cache"))

        site_pkgs = tmp_path / "site-packages"
        _extract_api_site_packages(ctx, site_pkgs)

        try:
            # 3. 啟動隔離 PostgreSQL（強制伺服器端日誌脫敏設定與 --pull=never）
            subprocess.run(
                [
                    "docker", "--context", ctx, "run", "-d", "--rm", "--pull=never",
                    "--name", pg_name,
                    "--tmpfs", "/var/lib/postgresql/data:rw,size=256m",
                    "-e", "POSTGRES_USER=postgres",
                    "-e", f"POSTGRES_PASSWORD={pg_pw}",
                    "-e", "POSTGRES_DB=agent_e2e",
                    "-p", "127.0.0.1:0:5432",
                    "postgres:16-alpine",
                    "-c", "log_parameter_max_length=0",
                    "-c", "log_parameter_max_length_on_error=0",
                    "-c", "log_error_verbosity=terse",
                    "-c", "log_min_error_statement=error",
                    "-c", "log_min_messages=info",
                    "-c", "log_statement=none",
                ],
                check=True,
                capture_output=True,
                text=True,
                timeout=30,
                env=env_clean,
            )

            # 4. 啟動隔離 MinIO（--pull=never）
            subprocess.run(
                [
                    "docker", "--context", ctx, "run", "-d", "--rm", "--pull=never",
                    "--name", minio_name,
                    "--tmpfs", "/data:rw,size=256m",
                    "-e", f"MINIO_ROOT_USER={minio_root}",
                    "-e", f"MINIO_ROOT_PASSWORD={minio_pw}",
                    "-p", "127.0.0.1:0:9000",
                    "public.ecr.aws/y9w4h2u9/minio:RELEASE.2025-09-07T16-13-09Z",
                    "server", "/data",
                ],
                check=True,
                capture_output=True,
                text=True,
                timeout=30,
                env=env_clean,
            )

            pg_port = _host_port(ctx, pg_name, "5432/tcp")
            minio_port = _host_port(ctx, minio_name, "9000/tcp")
            _wait_tcp("127.0.0.1", pg_port)
            _wait_minio(minio_port)
            # 等待 postgres 完成 initdb 與接收連線
            for _ in range(40):
                probe = subprocess.run(
                    ["docker", "--context", ctx, "exec", pg_name, "pg_isready", "-U", "postgres", "-d", "agent_e2e"],
                    capture_output=True,
                    text=True,
                    timeout=5,
                    env=env_clean,
                )
                if probe.returncode == 0:
                    break
                time.sleep(0.25)
            else:
                raise RuntimeError("隔離 PostgreSQL 未就緒")

            db_url = f"postgresql+psycopg://postgres:{pg_pw}@127.0.0.1:{pg_port}/agent_e2e"
            child_env = _sanitized_env({
                "PYTHONPATH": f"{work_api}{os.pathsep}{site_pkgs}",
                "DATABASE_URL": db_url,
                "RUN_INDEX_E2E_ISOLATED_TESTS": "1",
                "E2E_PG_CONTAINER": pg_name,
                "E2E_DOCKER_CONTEXT": ctx,
                "E2E_MINIO_ENDPOINT": f"127.0.0.1:{minio_port}",
                "E2E_MINIO_ROOT_USER": minio_root,
                "E2E_MINIO_ROOT_PASSWORD": minio_pw,
                "E2E_PARSER_IMAGE_ID": parser_image_id,
                "E2E_SYSTEMD_PARSER": "1" if args.systemd_parser else "0",
            })

            # 5. 執行正式 alembic upgrade head（升至 0015_index_auth_consume）並測試重複升級冪等
            subprocess.run(
                [sys.executable, "-m", "alembic", "upgrade", "head"],
                cwd=work_api,
                env=child_env,
                check=True,
                timeout=60,
            )
            subprocess.run(
                [sys.executable, "-m", "alembic", "upgrade", "head"],
                cwd=work_api,
                env=child_env,
                check=True,
                timeout=30,
            )
            # 驗證降版必須 fail closed 拋錯
            downgrade_res = subprocess.run(
                [sys.executable, "-m", "alembic", "downgrade", "-1"],
                cwd=work_api,
                env=child_env,
                capture_output=True,
                text=True,
                timeout=30,
            )
            if downgrade_res.returncode == 0:
                raise RuntimeError("0015_index_auth_consume 降版竟未拒絕")

            # 6. 選擇案例僅影響 pytest；前置隔離、Migration 與清理不變。
            print("E2E 範圍：完整" if args.expression is None else "E2E 範圍：局部（不可作為完整驗收）", flush=True)
            result = subprocess.run(
                [
                    sys.executable, "-m", "pytest", "-p", "no:cacheprovider",
                    *(["-k", args.expression] if args.expression is not None else []),
                    "-q", "-ra", "--tb=short",
                    str(work_api / "tests" / "test_index_e2e_isolated.py"),
                ],
                cwd=work_api,
                env=child_env,
                timeout=300,
            )
            return result.returncode
        finally:
            for c_name in (pg_name, minio_name):
                subprocess.run(
                    ["docker", "--context", ctx, "rm", "-f", c_name],
                    capture_output=True,
                    text=True,
                    timeout=15,
                    check=False,
                    env=env_clean,
                )
            subprocess.run(
                ["docker", "--context", ctx, "rmi", "-f", parser_tag],
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
                env=env_clean,
            )


if __name__ == "__main__":
    raise SystemExit(main())
