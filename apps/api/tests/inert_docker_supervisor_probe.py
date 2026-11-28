"""隔離端到端測試用的單次 Docker create／回收程序。"""

import json
import os
from pathlib import Path
import re
import socket
import subprocess
import sys

from src.document_index_launchers import _sanitized_docker_env, verify_local_docker_engine


_CID_REPLY = re.compile(rb"([0-9a-f]{64})\r?\n")


def _sync_directory(scope: Path) -> None:
    directory = os.open(scope, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def supervise(control: socket.socket, scope: Path, context: str, image: str, nonce: str) -> None:
    """在一筆有界的自有 create 終結後，依完整身分確認及移除 inert 容器。"""
    if (
        os.getenv("RUN_INDEX_E2E_ISOLATED_TESTS") != "1"
        or not re.fullmatch(r"sha256:[0-9a-f]{64}", image)
        or not re.fullmatch(r"[0-9a-f]{32}", nonce)
    ):
        raise ValueError("invalid isolated Docker probe")
    endpoint = verify_local_docker_engine(context)
    docker = ["docker", "--host", endpoint]
    environment = _sanitized_docker_env()

    def command(*args):
        return subprocess.run(
            [*docker, *args], check=True, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            env=environment, timeout=5, text=True,
        ).stdout.strip()

    control.settimeout(5)
    if control.recv(2) != b"S":
        raise RuntimeError("Docker probe request rejected")
    engine = command("info", "--format", "{{.ID}}")
    if not engine or len(engine) > 128 or any(not c.isprintable() or c.isspace() for c in engine):
        raise RuntimeError("Docker probe engine unconfirmed")
    if command("image", "inspect", "--format", "{{json .Config.Volumes}}", image) not in {"null", "{}"}:
        raise RuntimeError("Docker probe image has volumes")
    name = "m2-canary-" + nonce
    label = "org.m2-02.intent"
    pending = scope / "create.pending"
    with pending.open("x", encoding="utf-8") as file:
        json.dump(
            {"name": name, "image": image, "engine": engine, "nonce": nonce,
             "context": context, "endpoint": endpoint},
            file,
        )
        file.flush()
        os.fsync(file.fileno())
    _sync_directory(scope)

    with subprocess.Popen(
        [*docker, "create", "--pull=never", "--name", name, "--label", f"{label}={nonce}",
         "--network=none", "--read-only", "--cap-drop=ALL", "--security-opt=no-new-privileges:true",
         "--pids-limit=32", "--memory=256m", "--memory-swap=256m", "--cpus=1",
         "--user=65534:65534", "--log-driver=none", image],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=environment,
    ) as operation:
        try:
            # 測試在 create 已交給 CLI 且尚未消費回覆時終止 Broker。
            print("submitted", flush=True)
            disconnected = control.recv(2) == b""
        except OSError:
            disconnected = False
        try:
            raw, _ = operation.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            operation.kill()
            operation.communicate(timeout=2)
            raise RuntimeError("Docker create result unknown") from None
    reply = _CID_REPLY.fullmatch(raw)
    if operation.returncode != 0 or reply is None:
        raise RuntimeError("Docker create result unknown")
    cid = reply[1].decode("ascii")
    # 此檔只記錄 CLI 候選回覆，並不表示已核對容器或具備清理權限。
    with (scope / "response.cid").open("x", encoding="ascii") as file:
        file.write(cid + "\n")
        file.flush()
        os.fsync(file.fileno())
    _sync_directory(scope)

    if command("info", "--format", "{{.ID}}") != engine:
        raise RuntimeError("Docker probe engine changed")
    observed = command(
        "container", "inspect", "--format",
        '{{.Id}} {{.Name}} {{.Image}} {{.State.Status}} {{.State.Pid}} {{.Config.OpenStdin}} '
        '{{index .Config.Labels "org.m2-02.intent"}}',
        cid,
    )
    if observed != f"{cid} /{name} {image} created 0 false {nonce}":
        raise RuntimeError("Docker probe identity unconfirmed")
    command("container", "rm", cid)
    remaining = command("container", "ls", "--all", "--quiet", "--no-trunc", "--filter", f"id={cid}")
    if remaining or command("info", "--format", "{{.ID}}") != engine:
        raise RuntimeError("Docker probe cleanup unknown")
    print(f"{'reaped-after-disconnect' if disconnected else 'reaped'} {cid}", flush=True)


if __name__ == "__main__":
    with socket.socket(fileno=int(sys.argv[1])) as control:
        try:
            supervise(control, Path(sys.argv[2]), sys.argv[3], sys.argv[4], sys.argv[5])
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
            # 任何未確認結果留待對帳；固定診斷不輸出 Engine 或 CLI 原文。
            print("cleanup-unknown", flush=True)
            raise SystemExit(1) from None
