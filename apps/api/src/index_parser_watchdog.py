"""Parser 監督器的 Linux 絕對計時基礎；未接入啟動或文件資料通道。

此組件只建立計時器，不能證明程序隔離、資料放行或容器回收。
呼叫端須以可信通道提供同一監督工作取得的時鐘身分；不符即拒絕。
"""

from dataclasses import dataclass
import ctypes
import math
import os
import select
import sys
import time
from uuid import UUID


@dataclass(frozen=True)
class ClockIdentity:
    """Linux kernel boot 與 time namespace 的識別，不含文件或租約資料。"""

    boot_id: str
    namespace_device: int
    namespace_inode: int


def read_clock_identity() -> ClockIdentity:
    """讀取本程序時鐘域；無法判讀時失敗，不猜測時鐘是否相同。"""
    if sys.platform != "linux":
        raise RuntimeError("Linux clock identity required")
    with open("/proc/sys/kernel/random/boot_id", "r", encoding="ascii") as boot_file:
        raw = boot_file.read(38)
    boot_id = raw.strip()
    if len(raw) > 37 or str(UUID(boot_id)) != boot_id:
        raise ValueError("invalid kernel boot identity")
    ns = os.stat("/proc/self/ns/time")
    if ns.st_ino <= 0:
        raise ValueError("invalid time namespace identity")
    return ClockIdentity(boot_id, ns.st_dev, ns.st_ino)


class _Timespec(ctypes.Structure):
    _fields_ = [("tv_sec", ctypes.c_long), ("tv_nsec", ctypes.c_long)]


class _Itimerspec(ctypes.Structure):
    _fields_ = [("it_interval", _Timespec), ("it_value", _Timespec)]


def _timerfd_create() -> int:
    libc = ctypes.CDLL(None, use_errno=True)
    call = libc.timerfd_create
    call.argtypes = [ctypes.c_int, ctypes.c_int]
    call.restype = ctypes.c_int
    fd = call(time.CLOCK_MONOTONIC, os.O_CLOEXEC | os.O_NONBLOCK)
    if fd < 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))
    return fd


def _timerfd_settime(fd: int, seconds: int, nanoseconds: int) -> None:
    libc = ctypes.CDLL(None, use_errno=True)
    call = libc.timerfd_settime
    call.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.POINTER(_Itimerspec), ctypes.c_void_p]
    call.restype = ctypes.c_int
    spec = _Itimerspec(_Timespec(0, 0), _Timespec(seconds, nanoseconds))
    if call(fd, 1, ctypes.byref(spec), None) != 0:  # TFD_TIMER_ABSTIME
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))


class DeadlineTimer:
    """僅接受同時鐘域的原始絕對截止，不提供續期或重新啟動方法。"""

    def __init__(self, deadline: float, expected_clock: ClockIdentity):
        if sys.platform != "linux" or ctypes.sizeof(ctypes.c_long) != 8:
            raise RuntimeError("unsupported timer platform")
        if not isinstance(expected_clock, ClockIdentity) or read_clock_identity() != expected_clock:
            raise ValueError("clock identity mismatch")
        if type(deadline) not in (int, float) or not math.isfinite(deadline) or deadline <= time.monotonic():
            raise ValueError("invalid monotonic deadline")
        seconds = math.floor(deadline)
        if seconds >= 2**63:
            raise ValueError("invalid monotonic deadline")
        # 向下取整，絕不因浮點轉換把截止延後。
        nanos = math.floor((deadline - seconds) * 1_000_000_000)
        self._fd = _timerfd_create()
        self._fired = False
        try:
            _timerfd_settime(self._fd, seconds, nanos)
        except BaseException:
            os.close(self._fd)
            self._fd = -1
            raise

    def expired(self, timeout: float) -> bool:
        """最多等待 timeout 秒；True 代表 timerfd 實際發出逾期事件。"""
        if self._fd < 0:
            raise RuntimeError("timer closed")
        if type(timeout) not in (int, float) or not math.isfinite(timeout) or timeout < 0:
            raise ValueError("invalid wait timeout")
        if self._fired:
            return True
        if not select.select([self._fd], [], [], timeout)[0]:
            return False
        data = os.read(self._fd, 8)
        if len(data) != 8 or int.from_bytes(data, sys.byteorder) == 0:
            raise RuntimeError("invalid timer event")
        self._fired = True
        return True

    def close(self) -> None:
        """釋放本物件持有的計時器描述子（fd）；重複呼叫不再執行關閉。"""
        if self._fd >= 0:
            os.close(self._fd)
            self._fd = -1

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback):
        self.close()
