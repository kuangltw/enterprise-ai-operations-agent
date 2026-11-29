"""獨立監督合成 Launcher 四個 SIGKILL 時點；僅供 WSL/Linux 實驗。"""

import argparse
import ctypes
from dataclasses import dataclass
import os
from pathlib import Path
import platform
import select
import signal
import subprocess
import sys
import tempfile
import time
import unittest

from experiment import pdf_fixture

ROOT = Path(__file__).resolve().parent
WHEEL = None
STAGES = ("startup", "ready", "parsing", "output")
_OWNED_CHILDREN = {}  # 強參考避免 Popen 在未確認回收前觸發自動清理。


@dataclass(frozen=True)
class ProcessIdentity:
    """發現時的 PID、起始時間與父程序世代，不能只依 PID 判斷。"""

    pid: int
    start: str
    parent: int
    parent_start: str | None


@dataclass(frozen=True)
class VerifiedHandle:
    """僅代表通過取得前後檢查的 identity 與 pidfd 配對。"""

    identity: ProcessIdentity
    fd: int


@dataclass(frozen=True)
class DirectChildHandle:
    """僅限此 supervisor 自行 Popen、未回收的直接子程序。"""

    process: subprocess.Popen
    fd: int
    owner_pid: int


def _sigchld_flags():
    """透過原生 sigaction 同時驗證實際 handler 與 SA_NOCLDWAIT。"""
    if sys.platform != "linux" or platform.machine() not in ("x86_64", "amd64"):
        raise AssertionError("unsupported sigaction ABI")

    class Sigaction(ctypes.Structure):
        _fields_ = [("handler", ctypes.c_void_p), ("mask", ctypes.c_ulong * 16),
                    ("flags", ctypes.c_int), ("restorer", ctypes.c_void_p)]

    libc = ctypes.CDLL(None, use_errno=True)
    libc.sigaction.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.POINTER(Sigaction)]
    libc.sigaction.restype = ctypes.c_int
    action = Sigaction()
    if libc.sigaction(signal.SIGCHLD, None, ctypes.byref(action)) != 0 or action.handler is not None:
        raise AssertionError("SIGCHLD disposition not safely observable")
    return action.flags


def _task_count():
    return sum(entry.name.isdecimal() for entry in Path("/proc/self/task").iterdir())


def _check_reaper_state():
    """不允許忽略 SIGCHLD、自動回收或其他執行緒並行回收子程序。"""
    if (signal.getsignal(signal.SIGCHLD) != signal.SIG_DFL
            or _sigchld_flags() & 2  # Linux SA_NOCLDWAIT
            or _task_count() != 1):
        raise AssertionError("sole child wait ownership not established")


def _pidfd_pid(fd):
    fields = [line.split(":", 1)[1].strip() for line in
              Path(f"/proc/self/fdinfo/{fd}").read_text(encoding="ascii").splitlines()
              if line.startswith("Pid:")]
    if len(fields) != 1 or not fields[0].isdecimal() or int(fields[0]) <= 0:
        raise AssertionError("pidfd identity unavailable")
    return int(fields[0])


def _pidfd_alive(fd):
    poller = select.poll()
    poller.register(fd, select.POLLIN)
    return not poller.poll(0)


def _waitid_nonreaping(fd):
    return os.waitid(os.P_PIDFD, fd, os.WEXITED | os.WNOHANG | os.WNOWAIT)


def _waitid_pid_nonreaping(pid):
    """在未能取得 pidfd 時，以 WNOWAIT 非破壞性觀察直接子程序是否已退出。"""
    return os.waitid(os.P_PID, pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)


def _expected_exitcode(info):
    """將 siginfo_t 退出原因轉成與 os.waitstatus_to_exitcode 一致的結果。"""
    if info.si_code == os.CLD_EXITED:
        return info.si_status
    if info.si_code in (os.CLD_KILLED, os.CLD_DUMPED):
        return -info.si_status
    return None


class PinCleanupUnconfirmed(RuntimeError):
    """固定身分失敗且 pidfd 關閉結果不明；不得重試該 fd 或宣告清理完成。"""


class DirectChildSupervisor:
    """單次使用的直接子程序監督器；身分固定失敗時保留註冊且絕不發訊號。"""

    def __init__(self):
        self.state = "idle"
        self._process = None
        self._handle = None
        self._wait_ownership_lost = False

    def start(self, command, *, pin_failure_wait=0.5, **kwargs):
        """啟動單一直接子程序；僅在身分固定成功時回傳 True。

        一般固定失敗最多等待 pin_failure_wait 秒確認自然退出；fd 清理不明
        或 wait ownership 失效時保留註冊且不再回收。監督器不可重啟。
        """
        if self.state != "idle":
            raise RuntimeError(f"supervisor cannot restart from state {self.state}")
        if not isinstance(command, (list, tuple)) or not command or kwargs.get("shell"):
            raise ValueError("direct argv required")
        _check_reaper_state()
        process = subprocess.Popen(command, **kwargs)
        _OWNED_CHILDREN[id(process)] = process
        self._process = process
        try:
            self._handle = _open_direct_child(process)
        except PinCleanupUnconfirmed:
            self.state = "cleanup_unconfirmed"
            return False
        except ChildProcessError:
            self._wait_ownership_lost = True
            self.state = "unconfirmed"
            return False
        except Exception:
            self._handle = None
            self.state = "unconfirmed"
            self.reap(timeout=pin_failure_wait)
            return False
        self.state = "running"
        return True

    def request_stop(self):
        """只對已通過身分固定的直接子程序送出 SIGKILL。"""
        if self.state != "running" or self._handle is None:
            return False
        _signal_direct_child(self._handle)
        return True

    def reap(self, timeout=0.0):
        """確認退出並回收；任何身分、wait owner 或關閉不確定皆 fail closed。"""
        if self.state == "closed":
            return True
        if self.state in ("idle", "cleanup_unconfirmed") or self._process is None:
            return False
        if self._wait_ownership_lost:
            return False

        _check_reaper_state()
        deadline = time.monotonic() + max(0.0, timeout)
        while True:
            try:
                if self._handle is not None:
                    info = _waitid_nonreaping(self._handle.fd)
                else:
                    info = _waitid_pid_nonreaping(self._process.pid)
            except ChildProcessError:
                # ECHILD 後原子程序的 wait ownership 已失效；不能接受重用 PID 的結果。
                self._wait_ownership_lost = True
                self.state = "unconfirmed"
                return False

            if info is not None:
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            time.sleep(min(0.01, remaining))

        expected_rc = _expected_exitcode(info)
        if getattr(info, "si_pid", None) != self._process.pid or expected_rc is None:
            self.state = "unconfirmed"
            return False

        try:
            pid, status = os.waitpid(self._process.pid, os.WNOHANG)
        except ChildProcessError:
            self._wait_ownership_lost = True
            self.state = "unconfirmed"
            return False
        if pid != self._process.pid or os.waitstatus_to_exitcode(status) != expected_rc:
            self._wait_ownership_lost = True
            self.state = "unconfirmed"
            return False

        self._process.returncode = expected_rc
        if self._handle is not None:
            fd = self._handle.fd
            self._handle = None
            try:
                os.close(fd)
            except OSError:
                self.state = "cleanup_unconfirmed"
                return False

        _OWNED_CHILDREN.pop(id(self._process), None)
        self.state = "closed"
        return True

    @property
    def returncode(self):
        """回傳受監督直接子程序的已知退出碼（只讀）。"""
        return None if self._process is None else self._process.returncode


def _verify_direct_child(handle):
    if (not isinstance(handle, DirectChildHandle) or handle.owner_pid != os.getpid()
            or _OWNED_CHILDREN.get(id(handle.process)) is not handle.process):
        raise AssertionError("signal target is not the owned direct child")
    _check_reaper_state()
    if (handle.process.returncode is not None or _pidfd_pid(handle.fd) != handle.process.pid
            or not _pidfd_alive(handle.fd) or _waitid_nonreaping(handle.fd) is not None):
        raise AssertionError("direct child identity or wait ownership not established")


def _open_direct_child(process):
    """應緊接 Popen 呼叫；無法證明直接子程序或 pidfd 身分時拒絕。

    驗證失敗會嘗試關閉本次 pidfd；若關閉失敗，拋出
    PinCleanupUnconfirmed，呼叫端必須保留未清理狀態且不得重試該 fd。
    """
    _check_reaper_state()
    if _OWNED_CHILDREN.get(id(process)) is not process or process.returncode is not None:
        raise AssertionError("direct child already reaped")
    fd = os.pidfd_open(process.pid, 0)
    try:
        result = DirectChildHandle(process, fd, os.getpid())
        _verify_direct_child(result)
        return result
    except BaseException:
        try:
            os.close(fd)
        except OSError as error:
            # close 失敗後 fd 數字可能已被重用；不可讓一般 pin-failure 回收掩蓋此疑慮。
            raise PinCleanupUnconfirmed("pidfd cleanup could not be confirmed") from error
        raise


def _spawn_direct_child(command, **kwargs):
    """以單一 wait owner 啟動並立即固定子程序；失敗時不發 signal。"""
    if not isinstance(command, (list, tuple)) or not command or kwargs.get("shell"):
        raise ValueError("direct argv required")
    _check_reaper_state()
    process = subprocess.Popen(command, **kwargs)
    _OWNED_CHILDREN[id(process)] = process
    return _open_direct_child(process)


def _signal_direct_child(handle):
    """僅對經確認的直接子程序 pidfd 發 SIGKILL；不得對觀察後代發訊號。"""
    _verify_direct_child(handle)
    signal.pidfd_send_signal(handle.fd, signal.SIGKILL)


def _replace_once(source, old, new):
    if source.count(old) != 1:
        raise RuntimeError("test instrumentation target is ambiguous")
    return source.replace(old, new)


def _source_for_stage(stage):
    launcher = (ROOT / "launcher.py").read_text(encoding="utf-8")
    bootstrap = (ROOT / "bootstrap.py").read_text(encoding="utf-8")
    launcher = _replace_once(launcher, 'import time\n',
                             'import time\nTEST_FD = int(os.environ["PDF_TEST_CONTROL_FD"])\n')
    launcher = _replace_once(launcher, '        selector = selectors.DefaultSelector()\n',
                             '        os.write(TEST_FD, f"spawn:{proc.pid}\\n".encode())\n'
                             '        selector = selectors.DefaultSelector()\n')
    pause = 'os.write(TEST_FD, b"stage:' + stage + '\\n"); time.sleep(60)'
    if stage == "startup":
        bootstrap = _replace_once(bootstrap, 'import os\n',
                                  'import os\nimport time\nos.write(1, b"T")\ntime.sleep(60)\n')
        launcher = _replace_once(launcher, '                            if block[:1] != b"R":\n',
                                 '                            if block[:1] == b"T":\n'
                                 '                                ' + pause + '\n'
                                 '                            if block[:1] != b"R":\n')
    elif stage == "ready":
        launcher = _replace_once(launcher, '                            ready = True\n',
                                 '                            ' + pause + '\n'
                                 '                            ready = True\n')
    elif stage in ("parsing", "output"):
        launcher = _replace_once(launcher, '                        received.extend(block)\n',
                                 '                        if block[:1] == b"' + ("P" if stage == "parsing" else "O") + '":\n'
                                 '                            ' + pause + '\n'
                                 '                        received.extend(block)\n')
        if stage == "parsing":
            bootstrap = _replace_once(bootstrap, '        reader = PdfReader(io.BytesIO(data), strict=True)\n',
                                      '        def controlled_read(self, stream):\n'
                                      '            os.write(1, b"P")\n'
                                      '            while True: pass\n'
                                      '        PdfReader.read = controlled_read\n'
                                      '        reader = PdfReader(io.BytesIO(data), strict=True)\n')
        else:
            bootstrap = _replace_once(bootstrap, '        output = json.dumps({"pages": pages,',
                                      '        os.write(1, b"O")\n'
                                      '        write_all(b"x" * 4000000)\n'
                                      '        output = json.dumps({"pages": pages,')
    else:
        raise ValueError("unknown stage")
    return launcher, bootstrap


def _proc_info(pid):
    try:
        raw = Path(f"/proc/{pid}/stat").read_text(encoding="ascii").rsplit(")", 1)[1].split()
        return {"state": raw[0], "parent": int(raw[1]), "start": raw[19],
                "ticks": int(raw[11]) + int(raw[12])}
    except (OSError, IndexError, ValueError):
        return None


def _tree_from_snapshot(snapshot, root):
    """將單次 /proc 快照轉成帶完整父子世代的廣度優先清單。"""
    root_info = snapshot.get(root.pid)
    if not root_info or root_info["start"] != root.start or root_info["parent"] != root.parent:
        raise AssertionError("sandbox root generation changed")
    children = {}
    for pid, info in snapshot.items():
        if info["state"] != "Z":
            children.setdefault(info["parent"], []).append(pid)
    result, queue = [], [root]
    seen = {root.pid}
    while queue:
        parent = queue.pop(0)
        for pid in sorted(children.get(parent.pid, [])):
            if pid in seen:
                raise AssertionError("invalid process tree")
            info = snapshot[pid]
            item = ProcessIdentity(pid, info["start"], parent.pid, parent.start)
            seen.add(pid)
            result.append(item)
            queue.append(item)
    return tuple(result)


def _descendants(root):
    """記錄每個後代及其父程序的世代；快照不等於可發訊號授權。"""
    snapshot = {}
    for entry in Path("/proc").iterdir():
        if entry.name.isdecimal():
            info = _proc_info(int(entry.name))
            if info:
                snapshot[int(entry.name)] = info
    return _tree_from_snapshot(snapshot, root)


def _read_control(fd, expected, deadline):
    data = bytearray()
    while time.monotonic() < deadline:
        ready, _, _ = select.select([fd], [], [], min(0.1, deadline - time.monotonic()))
        if ready:
            byte = os.read(fd, 1)
            if not byte:
                break
            if byte == b"\n":
                line = data.decode("ascii")
                if expected == "spawn" and line.startswith("spawn:"):
                    return int(line.split(":", 1)[1])
                if line == "stage:" + expected:
                    return line
                raise AssertionError("unexpected control marker")
            data.extend(byte)
            if len(data) > 128:
                raise AssertionError("oversized control marker")
    raise AssertionError("stage marker not observed before deadline")


def _check_chain(identity, ancestors, pinned):
    """驗證從可信 supervisor 到目標的每個已固定祖先世代。"""
    if not ancestors or ancestors[0].pid != os.getpid():
        raise AssertionError("missing trusted supervisor")
    chain = (*ancestors, identity)
    for index, item in enumerate(chain):
        if index and (item.parent != chain[index - 1].pid or item.parent_start != chain[index - 1].start):
            raise AssertionError("ancestor generation mismatch")
        if 0 < index < len(chain) - 1:
            prior = pinned.get(item.pid)
            if (not isinstance(prior, VerifiedHandle) or prior.identity != item
                    or not _pidfd_alive(prior.fd) or _pidfd_pid(prior.fd) != item.pid):
                raise AssertionError("ancestor has no matching verified pidfd")
        current = _proc_info(item.pid)
        if (not current or current["state"] == "Z" or current["start"] != item.start
                or current["parent"] != item.parent):
            raise AssertionError("process generation changed")


def _pin_identity(identity, ancestors, pinned):
    """只有發現時與 pidfd 取得前後的完整身分一致，才能回傳 handle。"""
    _check_chain(identity, ancestors, pinned)
    handle = os.pidfd_open(identity.pid, 0)
    try:
        if not _pidfd_alive(handle) or _pidfd_pid(handle) != identity.pid:
            raise AssertionError("observer pidfd identity unavailable")
        _check_chain(identity, ancestors, pinned)
    except BaseException:
        os.close(handle)
        raise
    return VerifiedHandle(identity, handle)


def _discover_child(pid, parent):
    current = _proc_info(pid)
    if not current or current["state"] == "Z" or current["parent"] != parent.pid:
        raise AssertionError("child generation not observable")
    return ProcessIdentity(pid, current["start"], parent.pid, parent.start)


def _pin_descendants(snapshot, ancestors, pinned):
    """依廣度順序固定後代；任一失敗只關閉新 fd，不傳送信號。"""
    if not ancestors:
        raise AssertionError("missing ancestor chain")
    identities = {item.pid: item for item in ancestors}
    if len(identities) != len(ancestors):
        raise AssertionError("duplicate ancestor identity")
    new = {}
    try:
        for item in snapshot:
            if item.pid in identities:
                raise AssertionError("duplicate descendant identity")
            parent = identities.get(item.parent)
            if parent is None or parent.start != item.parent_start:
                raise AssertionError("unverified parent generation")
            chain = []
            current = parent
            while True:
                chain.append(current)
                if current.pid == ancestors[0].pid:
                    break
                current = identities.get(current.parent)
                if current is None or len(chain) > len(identities):
                    raise AssertionError("invalid ancestor chain")
            chain.reverse()
            handle = _pin_identity(item, tuple(chain), {**pinned, **new})
            new[item.pid] = handle
            identities[item.pid] = item
        return new
    except BaseException:
        for handle in new.values():
            os.close(handle.fd)
        raise


def run_stage(stage):
    """真實程序測試保持停用，直到獨立安全審查完成。"""
    raise RuntimeError("direct-child supervision requires independent review; disabled")


class CleanupExperiment(unittest.TestCase):
    def test_four_sigkill_windows(self):
        for stage in STAGES:
            with self.subTest(stage=stage):
                count = run_stage(stage)
                self.assertGreaterEqual(count, 3)
                print(f"{stage}: observed {count} pidfds, all exited", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("wheel", type=Path)
    args, rest = parser.parse_known_args()
    WHEEL = args.wheel.resolve(strict=True)
    unittest.main(argv=[__file__, *rest])
