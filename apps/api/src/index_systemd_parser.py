"""Linux systemd 管理 Parser 的程序群。Broker 持有授權及唯一 PDF 通道。"""

from contextlib import contextmanager
import math
import os
from pathlib import Path
import re
import select
import socket
import stat
import subprocess
import sys
import time
from uuid import uuid4

from src.document_index_broker import StageStartupExpired
from src.document_index_worker import UnsafeWorkerConfiguration
from src.index_parser_watchdog import read_clock_identity


_LAUNCHER = "/usr/local/libexec/eaia-index-parser-systemd"
_ROOTFS = "/usr/local/lib/eaia-index-parser/rootfs"
_STATE = Path("/var/lib/eaia-index-worker")
_PREFIX = "eaia-index-parser-"
_ENV = {"PATH": "/usr/bin:/bin", "LC_ALL": "C", "SYSTEMD_COLORS": "0"}
_PENDING = "parser.pending"
_READY = re.compile(rb"R([0-9a-f]{32})\n")
_MAX_OUTPUT = 12_000_000
_PROPERTIES = ("ActiveState", "InvocationID", "Job", "ControlGroup", "ActiveEnterTimestampMonotonic",
               "RuntimeMaxUSec", "RootDirectory", "ExecMainCode", "ExecMainStatus")


class _ExecutionFence:
    """單一部署的持久啟動紀錄。持鎖且確認原請求已結束才可清除。"""

    def __init__(self, directory: int):
        self.directory = directory

    def mark(self, unit: str, boot: str, job_id) -> None:
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
        fd = os.open(_PENDING, flags, 0o600, dir_fd=self.directory)
        with os.fdopen(fd, "wb") as marker:
            marker.write(f"{boot}\n{unit}\n{job_id}\n".encode("ascii"))
            marker.flush()
            os.fsync(marker.fileno())
        os.fsync(self.directory)

    def clear(self) -> None:
        os.unlink(_PENDING, dir_fd=self.directory)
        os.fsync(self.directory)


@contextmanager
def systemd_parser_launcher(job_id):
    """在領用前取得全域鎖。未完成的 Parser 紀錄跨 Worker 重啟阻擋領用。"""
    if sys.platform != "linux":
        raise UnsafeWorkerConfiguration("systemd index worker requires Linux")
    import fcntl

    flags = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    directory = os.open(_STATE, flags)
    try:
        info = os.fstat(directory)
        if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
            raise UnsafeWorkerConfiguration("unsafe parser fence directory")
        lock_flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK
        lock = os.open("worker.lock", lock_flags, dir_fd=directory)
        try:
            lock_info = os.fstat(lock)
            if (lock_info.st_uid != os.geteuid() or not stat.S_ISREG(lock_info.st_mode)
                    or lock_info.st_nlink != 1 or stat.S_IMODE(lock_info.st_mode) != 0o600):
                raise UnsafeWorkerConfiguration("unsafe parser fence lock")
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                os.stat(_PENDING, dir_fd=directory, follow_symlinks=False)
            except FileNotFoundError:
                pass
            else:
                raise UnsafeWorkerConfiguration("previous parser cleanup unconfirmed")
            fence = _ExecutionFence(directory)
            clock = read_clock_identity()
            yield lambda pdf, deadline: _SystemdParser(fence, clock, job_id, pdf, deadline)
        finally:
            os.close(lock)
    finally:
        os.close(directory)


def _manager_state(unit: str, timeout: float) -> dict[str, str]:
    if timeout <= 0:
        raise TimeoutError("parser observation deadline exceeded")
    result = subprocess.run(
        ["/usr/bin/systemctl", "--system", "show", "--no-pager", "--all",
         "--property=" + ",".join(_PROPERTIES), unit],
        env=_ENV, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        timeout=timeout, check=True, text=True, encoding="ascii",
    )
    values = dict(line.split("=", 1) for line in result.stdout.splitlines())
    if values.keys() != set(_PROPERTIES):
        raise RuntimeError("invalid parser unit observation")
    return values


class _SystemdParser:
    """READY 之前不傳 PDF。失去建立或回收證據時保留啟動紀錄。"""

    def __init__(self, fence, clock, job_id, pdf: bytes, deadline: float):
        self.fence = fence
        self.clock = clock
        self.job_id = job_id
        self.pdf = memoryview(pdf)
        self.deadline = deadline
        self.instance = uuid4().hex
        self.unit = f"{_PREFIX}{self.instance}.service"
        self.cgroup = f"/system.slice/{self.unit}"
        self.process = None
        self.channel = None
        self.pending = False
        self.invocation = None
        self.ready = False
        self.activated = False
        self.sent = 0
        self.input_closed = False
        self.output = bytearray()
        self.failure_reason = None

    def wait_ready(self, remaining: float) -> None:
        """先落盤，再啟動固定 unit。只接受該次私有管線及 systemd 身分。"""
        if self.pending or self.process is not None:
            raise RuntimeError("parser start already attempted")
        until = min(time.monotonic() + remaining, self.deadline)
        if time.monotonic() >= until:
            raise StageStartupExpired("parser start deadline exceeded")
        self.fence.mark(self.unit, self.clock.boot_id, self.job_id)
        self.pending = True
        self.channel, pipe = socket.socketpair()
        self.channel.setblocking(False)
        try:
            self.process = subprocess.Popen(
                ["/usr/bin/sudo", "-n", "--", _LAUNCHER, "start", self.instance,
                 str(math.floor(self.deadline * 1_000_000_000)), self.clock.boot_id,
                 str(self.clock.namespace_inode)],
                env=_ENV, stdin=pipe, stdout=pipe, stderr=subprocess.DEVNULL, close_fds=True,
            )
        finally:
            pipe.close()
        ready = bytearray()
        while len(ready) < 34:
            time_left = until - time.monotonic()
            if time_left <= 0 or not select.select([self.channel], [], [], time_left)[0]:
                raise TimeoutError("parser readiness deadline exceeded")
            data = self.channel.recv(34 - len(ready))
            if not data:
                raise RuntimeError("parser readiness unconfirmed")
            ready.extend(data)
        frame = _READY.fullmatch(ready)
        if frame is None:
            raise RuntimeError("invalid parser readiness")
        observation = _manager_state(self.unit, until - time.monotonic())
        invocation = frame[1].decode("ascii")
        if (observation["InvocationID"] != invocation or observation["ActiveState"] != "active"
                or observation["ControlGroup"] != self.cgroup or observation["RootDirectory"] != _ROOTFS
                or observation["RuntimeMaxUSec"] != "20s"):
            raise RuntimeError("parser invocation identity unconfirmed")
        self.invocation = invocation
        active_at = int(observation["ActiveEnterTimestampMonotonic"])
        if active_at <= 0 or active_at + 20_500_000 > math.floor(self.deadline * 1_000_000):
            raise TimeoutError("parser runtime exceeds permit deadline")
        self.ready = True

    def activate(self) -> None:
        """Broker 重驗成功後授予唯一一次傳輸。I/O 等待保持有界。"""
        if not self.ready or self.activated:
            raise RuntimeError("parser activation rejected")
        if time.monotonic() >= self.deadline:
            raise TimeoutError("parser activation deadline exceeded")
        self.activated = True

    def poll(self) -> int | None:
        return self.wait(0)

    def wait(self, timeout: float) -> int | None:
        """讀取有界輸出。每次迴圈都能回到 Broker 的授權重驗。"""
        if not self.activated:
            raise RuntimeError("parser has no activation")
        until = min(time.monotonic() + timeout, self.deadline)
        while self.channel is not None and until > time.monotonic():
            readable, writable, _ = select.select(
                [self.channel], [] if self.input_closed else [self.channel], [],
                max(0, until - time.monotonic()),
            )
            if writable and time.monotonic() < until:
                try:
                    self.sent += self.channel.send(self.pdf[self.sent:self.sent + 65536])
                except (BrokenPipeError, ConnectionResetError):
                    self.input_closed = True
                else:
                    if self.sent == len(self.pdf):
                        self.channel.shutdown(socket.SHUT_WR)
                        self.input_closed = True
            if readable:
                try:
                    data = self.channel.recv(65536)
                except (BrokenPipeError, ConnectionResetError):
                    data = b""
                if not data:
                    self.channel.close()
                    self.channel = None
                elif len(self.output) + len(data) > _MAX_OUTPUT:
                    self.failure_reason = "limit"
                    self.channel.close()
                    self.channel = None
                    if not self.kill_and_reap(max(0.0, min(5.0, self.deadline - time.monotonic()))):
                        raise RuntimeError("parser output limit cleanup unconfirmed")
                    return 1
                else:
                    self.output.extend(data)
        if self.channel is not None:
            return None
        try:
            code = self.process.wait(timeout=max(0, until - time.monotonic()))
        except subprocess.TimeoutExpired:
            return None
        reap_until = min(time.monotonic() + 5.0, self.deadline)
        if not self._reap(reap_until, code):
            raise RuntimeError("parser cleanup unconfirmed")
        return code

    def _reap(self, until: float, code: int | None) -> bool:
        if self.invocation is None:
            if self.process is not None:
                try:
                    stop_timeout = until - time.monotonic()
                    if stop_timeout > 0:
                        subprocess.run(
                            ["/usr/bin/sudo", "-n", "--", _LAUNCHER, "stop", self.instance], env=_ENV,
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            timeout=stop_timeout, check=False,
                        )
                    wait_timeout = until - time.monotonic()
                    if wait_timeout > 0:
                        self.process.wait(timeout=wait_timeout)
                except (OSError, subprocess.SubprocessError):
                    pass
            return False
        observation = _manager_state(self.unit, until - time.monotonic())
        if code != 0:
            if (self.failure_reason is None and observation["InvocationID"] == self.invocation
                    and observation["ExecMainCode"] == "1" and observation["ExecMainStatus"] == "1"):
                self.failure_reason = "invalid_pdf"
            # 非零有可能是 CLI 遺失回覆。以已識別的實例和同步 stop 證明其已終結。
            subprocess.run(
                ["/usr/bin/sudo", "-n", "--", _LAUNCHER, "stop", self.instance], env=_ENV,
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                timeout=max(0, until - time.monotonic()), check=True,
            )
            observation = _manager_state(self.unit, until - time.monotonic())
        if (observation["Job"] or observation["ActiveState"] not in ("inactive", "failed")
                or observation["InvocationID"] not in ("", "0" * 32, self.invocation)
                or observation["ControlGroup"] not in ("", self.cgroup)):
            return False
        subprocess.run(
            ["/usr/bin/sudo", "-n", "--", _LAUNCHER, "check-empty", self.instance], env=_ENV,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            timeout=max(0, until - time.monotonic()), check=True,
        )
        self.process.wait(timeout=max(0, until - time.monotonic()))
        self.fence.clear()
        self.pending = False
        return True

    def kill_and_reap(self, timeout: float) -> bool:
        if self.channel is not None:
            self.channel.close()
            self.channel = None
        if not self.pending:
            return True
        try:
            return self._reap(time.monotonic() + timeout, None)
        except (OSError, subprocess.SubprocessError, TimeoutError, RuntimeError):
            return False

    def read_result(self) -> bytes:
        if self.pending or self.sent != len(self.pdf):
            raise RuntimeError("parser result unconfirmed")
        return bytes(self.output)

    def discard(self) -> None:
        self.pdf.release()
        self.output[:] = b"\x00" * len(self.output)
        self.output.clear()
