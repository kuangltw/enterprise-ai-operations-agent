"""以新建且無外部路由的 Docker 網路執行合成 MinIO GET 驗證。"""

import os
from pathlib import Path
import secrets
import subprocess
import uuid


def main():
    api = Path(__file__).resolve().parents[1]
    name = "index-get-" + uuid.uuid4().hex
    service = name + "-minio"
    client = name + "-test"
    cli = ["docker", "--context", "desktop-linux" if os.name == "nt" else "default"]
    env = dict(os.environ, MINIO_ROOT_USER="isolated-" + secrets.token_hex(8),
               MINIO_ROOT_PASSWORD=secrets.token_hex(24))
    env.pop("DOCKER_HOST", None)

    def run(*args, **kwargs):
        return subprocess.run([*cli, *args], env=env, check=True, timeout=120, **kwargs)

    endpoint = run("context", "inspect", cli[-1], "--format", "{{.Endpoints.docker.Host}}",
                   capture_output=True, text=True).stdout.strip()
    if endpoint not in {"npipe:////./pipe/dockerDesktopLinuxEngine", "unix:///var/run/docker.sock"}:
        raise RuntimeError("測試需要本機 Docker")
    network_created = False
    try:
        run("network", "create", "--internal", name, stdout=subprocess.DEVNULL)
        network_created = True
        run("run", "-d", "--name", service, "--network", name, "--network-alias", "minio",
            "--tmpfs", "/data", "-e", "MINIO_ROOT_USER", "-e", "MINIO_ROOT_PASSWORD",
            "public.ecr.aws/y9w4h2u9/minio@sha256:14cea493d9a34af32f524e538b8346cf79f3321eff8e708c1e2960462bd8936e",
            "server", "/data", stdout=subprocess.DEVNULL)
        run("run", "--name", client, "--network", name, "--user", "65534:65534",
            "--workdir", "/app", "--entrypoint", "python", "-e", "MINIO_ROOT_USER",
            "-e", "MINIO_ROOT_PASSWORD", "-e", "MINIO_ENDPOINT=minio:9000",
            "-e", "INDEX_WORKER_ISOLATED_TEST=1", "-e", "PYTHONDONTWRITEBYTECODE=1",
            "--mount", f"type=bind,source={api / 'src'},target=/app/src,readonly",
            "--mount", f"type=bind,source={api / 'tests' / 'document_index_worker_minio_probe.py'},target=/app/probe.py,readonly",
            "enterprise-ai-operations-agent-api:latest", "/app/probe.py")
    finally:
        for container in (client, service):
            subprocess.run([*cli, "rm", "-f", container], env=env, timeout=30,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
        if network_created:
            subprocess.run([*cli, "network", "rm", name], env=env, timeout=30,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)


if __name__ == "__main__":
    main()
