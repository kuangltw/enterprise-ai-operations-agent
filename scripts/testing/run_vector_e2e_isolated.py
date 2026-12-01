"""以一次性 PostgreSQL 16 與 Qdrant v1.13.6 (JWT RBAC) 執行 M2-03 端對端整合測試。"""

import os
from pathlib import Path
import secrets
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import time


def _docker(cli_env: dict[str, str], *args: str, capture: bool = False) -> str:
    res = subprocess.run(
        ["docker", "--context", "default", *args],
        env=cli_env,
        check=True,
        text=True,
        capture_output=capture,
        timeout=300,
    )
    return res.stdout.strip() if capture else ""


def main() -> None:
    root = Path(__file__).resolve().parents[2]
    suffix = secrets.token_hex(4)
    net = f"vec-e2e-net-{suffix}"
    pg_name = f"vec-e2e-pg-{suffix}"
    qd_name = f"vec-e2e-qd-{suffix}"
    api_img = f"vec-e2e-api-{suffix}:latest"
    pg_pass = secrets.token_hex(16)
    qd_key = secrets.token_hex(24)

    cli_env = {k: v for k, v in os.environ.items() if k != "DOCKER_HOST"}

    with TemporaryDirectory(prefix="vec-e2e-") as tmp:
        tmp_path = Path(tmp)
        api_dir = tmp_path / "api"
        shutil.copytree(
            root / "apps" / "api",
            api_dir,
            ignore=shutil.ignore_patterns("__pycache__", ".pytest_cache", "*.pyc"),
        )
        shutil.copyfile(root / "scripts" / "testing" / "key-registry-requirements.txt", tmp_path / "reqs.txt")
        (tmp_path / "Dockerfile").write_text(
            "FROM python:3.12-slim\n"
            "WORKDIR /app\n"
            "COPY reqs.txt /tmp/reqs.txt\n"
            "RUN python -m pip install --no-cache-dir -r /tmp/reqs.txt PyJWT==2.15.1\n"
            "COPY api /app\n",
            encoding="utf-8",
        )

        containers: list[str] = []
        network_created = False
        image_built = False
        try:
            _docker(cli_env, "network", "create", net)
            network_created = True
            _docker(
                cli_env,
                "run", "-d", "--name", pg_name, "--network", net, "--network-alias", "db",
                "-e", f"POSTGRES_PASSWORD={pg_pass}", "-e", "POSTGRES_DB=registry_head",
                "postgres:16-alpine",
            )
            containers.append(pg_name)
            _docker(
                cli_env,
                "run", "-d", "--name", qd_name, "--network", net, "--network-alias", "qdrant",
                "-e", "QDRANT__SERVICE__JWT_RBAC=true",
                "-e", f"QDRANT__SERVICE__API_KEY={qd_key}",
                "qdrant/qdrant:v1.13.6",
            )
            containers.append(qd_name)
            _docker(cli_env, "build", "-t", api_img, str(tmp_path))
            image_built = True

            # 等待 PostgreSQL 就緒
            for _ in range(30):
                try:
                    _docker(cli_env, "exec", pg_name, "pg_isready", "-U", "postgres", "-d", "registry_head")
                    break
                except subprocess.CalledProcessError:
                    time.sleep(0.5)
            else:
                raise RuntimeError("PostgreSQL did not become ready")

            db_url = f"postgresql+psycopg://postgres:{pg_pass}@db:5432/registry_head"
            cmd = (
                "alembic upgrade head && "
                "python -m pytest -p no:cacheprovider -q --tb=short tests/test_vector_e2e_postgres_qdrant.py"
            )
            _docker(
                cli_env,
                "run", "--rm", "--network", net,
                "-e", f"DATABASE_URL={db_url}",
                "-e", "QDRANT_URL=http://qdrant:6333",
                "-e", f"QDRANT_ADMIN_KEY={qd_key}",
                "-e", "RUN_VECTOR_E2E_ISOLATED_TESTS=1",
                api_img,
                "sh", "-c", cmd,
            )
        finally:
            for c in containers:
                subprocess.run(["docker", "--context", "default", "rm", "-f", c], env=cli_env, check=False, capture_output=True)
            if image_built:
                subprocess.run(["docker", "--context", "default", "rmi", "-f", api_img], env=cli_env, check=False, capture_output=True)
            if network_created:
                subprocess.run(["docker", "--context", "default", "network", "rm", net], env=cli_env, check=False, capture_output=True)


if __name__ == "__main__":
    main()
