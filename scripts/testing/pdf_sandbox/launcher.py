"""僅供合成測試的 bwrap 原型；禁止接入正式 Worker。"""

import hashlib
import json
import os
from pathlib import Path
import resource
import selectors
import subprocess
import tempfile
import time

WHEEL_SHA256 = "47cca6b24bdcf4c4d65b5f7b8b972535c61710a061261e737688777cfd9a7bfb"
BOOTSTRAP = Path(__file__).with_name("bootstrap.py").resolve()
MAX_INPUT = 10 * 1024 * 1024
MAX_OUTPUT = 12_000_000


class SandboxFailure(ValueError):
    """只記錄封閉狀態，不保留 parser 輸出或文件文字。"""

    def __init__(self, exit_code, ready, rejected, target_marker):
        super().__init__(f"parser failed (exit={exit_code})")
        self.exit_code = exit_code
        self.ready = ready
        self.rejected = rejected
        self.target_marker = target_marker


def _limits():
    resource.setrlimit(resource.RLIMIT_AS, (256 * 1024 * 1024, 256 * 1024 * 1024))
    resource.setrlimit(resource.RLIMIT_CPU, (5, 5))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    resource.setrlimit(resource.RLIMIT_NOFILE, (32, 32))


def parse_synthetic(pdf: bytes, wheel_path: Path, *, timeout=15, _expect_probe_marker=False):
    """在一次性 namespace 處理合成 PDF；尚未通過正式隔離驗證。"""
    if not isinstance(pdf, bytes) or not 5 <= len(pdf) <= MAX_INPUT or not 0 < timeout <= 30:
        raise ValueError("invalid test input")
    wheel = wheel_path.read_bytes()
    if hashlib.sha256(wheel).hexdigest() != WHEEL_SHA256:
        raise ValueError("untrusted parser wheel")
    with tempfile.TemporaryDirectory(prefix="pdf-sandbox-") as temporary:
        copy = Path(temporary) / "pypdf.whl"
        copy.write_bytes(wheel)
        command = ["/usr/bin/bwrap", "--unshare-user", "--unshare-pid", "--unshare-net",
                   "--unshare-ipc", "--unshare-uts", "--die-with-parent", "--new-session",
                   "--disable-userns", "--ro-bind", "/usr", "/usr", "--ro-bind", "/lib", "/lib",
                   "--ro-bind", "/lib64", "/lib64", "--proc", "/proc", "--dev", "/dev",
                   "--tmpfs", "/tmp", "--ro-bind", str(copy), "/pypdf.whl",
                   "--ro-bind", str(BOOTSTRAP), "/bootstrap.py", "--chdir", "/tmp",
                   "/usr/bin/python3", "-I", "-B", "/bootstrap.py"]
        proc = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, preexec_fn=_limits,
                                env={"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"})
        selector = selectors.DefaultSelector()
        ready = False
        sent = 0
        received = bytearray()
        request = len(pdf).to_bytes(4, "big") + pdf
        deadline = time.monotonic() + timeout
        try:
            os.set_blocking(proc.stdin.fileno(), False)
            os.set_blocking(proc.stdout.fileno(), False)
            selector.register(proc.stdout, selectors.EVENT_READ)
            while selector.get_map() or proc.poll() is None:
                remain = deadline - time.monotonic()
                if remain <= 0:
                    raise TimeoutError("parser deadline")
                for key, _ in selector.select(min(remain, 0.1)):
                    if key.fileobj is proc.stdin:
                        try:
                            n = os.write(proc.stdin.fileno(), request[sent:sent + 65536])
                        except BrokenPipeError:
                            n = 0
                        sent += n
                        if not n or sent == len(request):
                            selector.unregister(proc.stdin)
                            proc.stdin.close()
                    else:
                        block = os.read(proc.stdout.fileno(), 65536)
                        if not block:
                            selector.unregister(proc.stdout)
                            proc.stdout.close()
                            continue
                        if not ready:
                            if block[:1] != b"R":
                                raise ValueError("parser sandbox not ready")
                            ready = True
                            block = block[1:]
                            selector.register(proc.stdin, selectors.EVENT_WRITE)
                        received.extend(block)
                        if len(received) > MAX_OUTPUT + 5:
                            raise ValueError("parser output limit")
            marker = _expect_probe_marker and received[:1] == b"P"
            if marker:
                del received[:1]
            if (not ready or (_expect_probe_marker and not marker) or proc.returncode != 0 or len(received) < 5
                    or received[:1] != b"S"
                    or int.from_bytes(received[1:5], "big") != len(received) - 5):
                raise SandboxFailure(proc.returncode, ready,
                                     proc.returncode == 1 and received == b"E", marker)
            result = json.loads(received[5:])
            if result.get("parser_version") != "pypdf-7.1.0":
                raise ValueError("parser identity")
            return result
        finally:
            selector.close()
            if proc.poll() is None:
                proc.kill()
            proc.wait(timeout=5)
            if proc.stdin and not proc.stdin.closed:
                proc.stdin.close()
            if proc.stdout and not proc.stdout.closed:
                proc.stdout.close()
