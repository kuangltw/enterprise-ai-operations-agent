"""以一次性合成服務驗證 systemd user manager 的執行期限；非 Parser 或正式監督器。"""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from uuid import uuid4


def _proc_identity(pid: int):
    """以 PID、啟動時間及狀態分辨退出與 PID 被重用。"""
    try:
        record = Path(f"/proc/{pid}/stat").read_text(encoding="ascii")
    except FileNotFoundError:
        return None
    fields = record[record.rfind(")") + 2:].split()
    if len(fields) < 20:
        raise RuntimeError("invalid process identity")
    return fields[0], int(fields[19])


def _same_live_process(pid: int, start: int) -> bool:
    # PID 相同但啟動時間不同視為原程序已離開；殭屍也不計為仍在執行。
    identity = _proc_identity(pid)
    return identity is not None and identity[1] == start and identity[0] not in ("Z", "X")


def _command(*args: str, timeout: float = 5.0) -> subprocess.CompletedProcess:
    return subprocess.run(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          text=True, timeout=timeout, check=False)


def _child(marker: str) -> None:
    child = os.fork()
    if child == 0:
        while True:
            time.sleep(60)
    identity = [_proc_identity(os.getpid()), _proc_identity(child)]
    if any(item is None for item in identity):
        raise RuntimeError("child process identity unavailable")
    Path(marker).write_text(json.dumps([[os.getpid(), identity[0][1]],
                                       [child, identity[1][1]]]), encoding="ascii")
    while True:
        time.sleep(60)


def run_probe() -> dict:
    # 僅核對本次合成 unit 與已知程序；結果不得作為正式 Parser 隔離證據。
    if sys.platform != "linux":
        raise RuntimeError("Linux systemd user manager required")
    manager = _command("systemctl", "--user", "is-system-running")
    if manager.returncode != 0:
        raise RuntimeError("systemd user manager unavailable")
    name = f"m2-synthetic-{uuid4().hex}.service"
    if _command("systemctl", "--user", "show", name, "--property=LoadState", "--value").stdout.strip() != "not-found":
        raise RuntimeError("synthetic unit name unavailable")
    with tempfile.TemporaryDirectory(prefix="m2-systemd-probe-") as root:
        marker = Path(root) / "processes.json"
        argv = ["systemd-run", "--user", "--quiet", "--wait", "--collect", "--unit", name,
                "--property=Type=exec", "--property=RuntimeMaxSec=3s", "--property=Restart=no",
                "--property=KillMode=control-group", "--property=KillSignal=SIGKILL",
                "--property=SendSIGKILL=yes", sys.executable, str(Path(__file__).resolve()),
                "--child", str(marker)]
        started = time.monotonic()
        proc = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        known = []
        try:
            until = started + 2.5
            while not marker.exists() and proc.poll() is None and time.monotonic() < until:
                time.sleep(0.02)
            if not marker.exists():
                raise RuntimeError("synthetic service did not report processes")
            known = json.loads(marker.read_text(encoding="ascii"))
            if len(known) != 2 or not all(_same_live_process(*item) for item in known):
                raise RuntimeError("synthetic process identity unavailable")
            code = proc.wait(timeout=8)
            elapsed = time.monotonic() - started
            if code == 0 or any(_same_live_process(*item) for item in known):
                raise RuntimeError("service deadline did not terminate both processes")
            state = _command("systemctl", "--user", "show", name,
                             "--property=LoadState", "--value")
            if state.stdout.strip() != "not-found":
                raise RuntimeError("synthetic unit cleanup unconfirmed")
            return {"elapsed_seconds": round(elapsed, 3), "processes_terminated": 2,
                    "unit_collected": True, "systemd_run_exit": code}
        finally:
            if proc.poll() is None:
                # 此名稱由本次產生；只停止該合成 unit，絕不清理其他資源。
                _command("systemctl", "--user", "stop", name)
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=5)


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--child":
        _child(sys.argv[2])
    elif len(sys.argv) == 1:
        try:
            print(json.dumps(run_probe(), ensure_ascii=False))
        except (OSError, RuntimeError, subprocess.SubprocessError, ValueError) as exc:
            print(f"probe failed: {type(exc).__name__}", file=sys.stderr)
            sys.exit(1)
    else:
        sys.exit(2)
