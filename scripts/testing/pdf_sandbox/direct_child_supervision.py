"""單一合成 Linux 直接子程序實驗，無 Docker、網路或資料操作。"""

import math
import select
import socket
import subprocess
import sys
import time

from cleanup_checkpoint_store import StoreUnavailable, persist_direct_child_intent
from cleanup_experiment import DirectChildSupervisor


def supervise_once(control: socket.socket, dir_fd: int, deadline: float) -> str:
    """受信任測試程式先啟動此程序，Broker 僅持獨占的對端 FD。

    同一個私有 scope 只接受一筆固定要求。同步 pending 後才建立唯一
    直接子程序；程序返回後由本程序獨占 wait 與 pidfd 回收。回傳字串只
    描述本次結果，不能用來恢復未確認的意圖。
    """
    if (
        sys.platform != "linux"
        or control.family != socket.AF_UNIX
        or control.type != socket.SOCK_SEQPACKET
        or type(deadline) is not float
        or not math.isfinite(deadline)
        or not 0 < deadline - time.monotonic() <= 10.0
    ):
        return "blocked"
    try:
        if not select.select([control], [], [], max(0.0, deadline - time.monotonic()))[0]:
            return "blocked"
        if control.recv(2) != b"S" or time.monotonic() >= deadline:
            return "blocked"
        persist_direct_child_intent(dir_fd)
        # 期間若收到第二個 frame 或已斷線，保留 marker 並拒絕啟動。
        if select.select([control], [], [], 0)[0] or time.monotonic() >= deadline:
            return "blocked"
    except (OSError, StoreUnavailable):
        return "blocked"

    child = DirectChildSupervisor()
    try:
        if not child.start(
            [sys.executable, "-I", "-B", "-S", "-c",
             "import sys,time; time.sleep(max(0.0,float(sys.argv[1])-time.monotonic()))",
             str(deadline)],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            env={}, close_fds=True,
        ):
            return "cleanup_unknown"
    except (OSError, RuntimeError, AssertionError):
        return "cleanup_unknown"

    reason = "deadline"
    try:
        if select.select([control], [], [], max(0.0, deadline - time.monotonic()))[0]:
            # Linux SEQPACKET 的空記錄與 EOF 在 recv() 皆回傳 b""。
            reason = "control_closed_or_empty" if control.recv(2) == b"" else "protocol_rejected"
    except OSError:
        reason = "control_unknown"

    try:
        if not child.reap():
            try:
                child.request_stop()
            except (OSError, AssertionError):
                # 子程序可能恰好自然退出，仍只用已持有的 wait ownership 核對。
                pass
            if not child.reap(timeout=1.0):
                return "cleanup_unknown"
    except (OSError, RuntimeError, AssertionError):
        return "cleanup_unknown"
    return reason + "_reaped"
