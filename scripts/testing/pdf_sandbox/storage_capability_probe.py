"""一次性 /tmp 合成儲存能力探針；不提供 checkpoint store 或正式隔離證據。

預設不執行。僅在 Linux x86_64、可信 ext4 /tmp 與明確 --execute 下進行；
身分、子程序或清理不確定時保留產物，不依數字 PID 補發信號。
"""

import argparse
import ctypes
import errno
import fcntl
import os
import platform
import secrets
import stat
import subprocess
import sys


_ALLOWED_FILES = ("writer.lock", "record.tmp", "record.json")
_PROC_SUPER_MAGIC = 0x9FA0
_EXT_SUPER_MAGIC = 0xEF53
_FIXED_PROBE_REASONS = frozenset({
    "preflight_rejected",
    "private_directory_rejected",
    "file_rejected",
    "exclusive_creation_failed",
    "lock_identity_changed",
    "lock_conflict_unconfirmed",
    "lock_release_unconfirmed",
    "short_write",
    "new_content_mismatch",
    "old_content_mismatch",
    "probe_operation_failed",
})


class ProbeError(RuntimeError):
    """前置條件不符合或無法確認；不包含底層例外或原始資料。"""


class _StepFailure(RuntimeError):
    """內部步驟失敗訊號，只攜帶固定白名單原因碼。"""

    def __init__(self, reason_code, *, identity_suspect=False):
        super().__init__(reason_code)
        self.reason_code = reason_code
        self.identity_suspect = identity_suspect


def _acl_absent(fd):
    """只接受明確的 ENODATA；無法判斷 ACL 時拒絕。"""
    for name in ("system.posix_acl_access", "system.posix_acl_default"):
        try:
            os.getxattr(fd, name)
        except OSError as exc:
            if exc.errno == errno.ENODATA:
                continue
            return False
        return False
    return True


def _fstatfs_magic(fd):
    """透過 libc fstatfs 取得檔案系統 magic；失敗回傳 None。"""
    libc = ctypes.CDLL(None, use_errno=True)
    libc.fstatfs.argtypes = (ctypes.c_int, ctypes.c_void_p)
    libc.fstatfs.restype = ctypes.c_int
    # x86_64 使用超過 statfs 結構大小且具 long 對齊的儲存區。
    buffer = (ctypes.c_long * 64)()
    if libc.fstatfs(fd, ctypes.byref(buffer)) != 0:
        return None
    return buffer[0]


def _read_proc_mountinfo():
    """以無跟隨、非阻塞且驗證 procfs magic 的方式有界讀取 /proc/self/mountinfo。"""
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
    mfd = os.open("/proc/self/mountinfo", flags)
    try:
        info = os.fstat(mfd)
        if not stat.S_ISREG(info.st_mode) or _fstatfs_magic(mfd) != _PROC_SUPER_MAGIC:
            return None
        chunks = []
        total = 0
        while total <= 1048576:
            chunk = os.read(mfd, 1048577 - total)
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
        if total > 1048576:
            return None
        return b"".join(chunks)
    finally:
        os.close(mfd)


def _verify_ext4(root_fd, tmp_fd):
    """使用 fstatfs 加固定路徑 mountinfo 證據，不能僅憑共用 magic。"""
    for fd in (root_fd, tmp_fd):
        if _fstatfs_magic(fd) != _EXT_SUPER_MAGIC:
            return False
    data = _read_proc_mountinfo()
    if data is None:
        return False
    entries = []
    for line in data.splitlines():
        before, separator, after = line.partition(b" - ")
        left, right = before.split(), after.split()
        if not separator or len(left) < 6 or len(right) < 3:
            return False
        mountpoint = left[4]
        # 只辨識不需跳脫的根與 /tmp，遇相關不明掛載時拒絕。
        if mountpoint in (b"/", b"/tmp"):
            entries.append((mountpoint, left[2], right[0]))
    for path, fd in ((b"/", root_fd), (b"/tmp", tmp_fd)):
        matches = [item for item in entries if item[0] in ((b"/", b"/tmp") if path == b"/tmp" else (b"/",))]
        if not matches:
            return False
        preferred = [item for item in matches if item[0] == path]
        chosen_set = preferred if preferred else [item for item in matches if item[0] == b"/"]
        if len(chosen_set) != 1:
            return False
        chosen = chosen_set[0]
        info = os.fstat(fd)
        expected_device = f"{os.major(info.st_dev)}:{os.minor(info.st_dev)}".encode("ascii")
        if chosen[1] != expected_device or chosen[2] != b"ext4":
            return False
    return True


def _preflight():
    """固定並驗證 root 與 tmp dirfd；呼叫者負責各關閉一次。"""
    uid = os.getuid()
    gid = os.getgid()
    if uid == 0 or os.geteuid() != uid or gid == 0 or os.getegid() != gid:
        raise ProbeError("preflight rejected")
    if hasattr(os, "getresuid"):
        ruid, euid, suid = os.getresuid()
        if ruid != uid or euid != uid or suid != uid:
            raise ProbeError("preflight rejected")
    if sys.platform != "linux" or platform.machine() not in ("x86_64", "amd64"):
        raise ProbeError("preflight rejected")
    opened = []
    failed = False
    try:
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
        root = os.open("/", flags)
        opened.append(root)
        tmp = os.open("tmp", flags, dir_fd=root)
        opened.append(tmp)
        for fd, mode in ((root, 0o755), (tmp, 0o1777)):
            info = os.fstat(fd)
            if (not stat.S_ISDIR(info.st_mode) or info.st_uid != 0
                    or info.st_gid != 0 or stat.S_IMODE(info.st_mode) != mode):
                raise ValueError("directory rejected")
            if not _acl_absent(fd):
                raise ValueError("acl rejected")
        if not _verify_ext4(root, tmp):
            raise ValueError("filesystem rejected")
    except Exception:
        failed = True
    if failed:
        for fd in reversed(opened):
            try:
                os.close(fd)
            except OSError:
                pass
        raise ProbeError("preflight rejected") from None
    return root, tmp


_CHILD = r'''import fcntl, os, stat, sys
fd = int(sys.argv[1]); device = int(sys.argv[2]); inode = int(sys.argv[3]); expect = sys.argv[4]
lock = os.open("writer.lock", os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=fd)
info = os.fstat(lock)
if not stat.S_ISREG(info.st_mode) or info.st_dev != device or info.st_ino != inode or info.st_nlink != 1 or info.st_uid != os.getuid():
    os._exit(3)
try:
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
except BlockingIOError:
    os._exit(0 if expect == "blocked" else 4)
os._exit(0 if expect == "available" else 5)
'''


def _child_lock_test(directory_fd, identity, expected):
    """只繼承私有 dirfd；等待已確認的直接子程序自然退出。

    若 DirectChildSupervisor.start() 失敗（例如快速退出競態），維持 probe_ok=False，
    並對 unconfirmed 狀態執行有界 reap(timeout=5)，僅在確認 closed 時回傳 child_confirmed=True。
    """
    from cleanup_experiment import DirectChildSupervisor

    supervisor = DirectChildSupervisor()
    started = supervisor.start(
        ["/usr/bin/python3", "-I", "-B", "-c", _CHILD, str(directory_fd),
         str(identity.st_dev), str(identity.st_ino), expected],
        pass_fds=(directory_fd,), close_fds=True,
        cwd="/",
        env={"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"},
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    if not started:
        if supervisor.state == "unconfirmed":
            supervisor.reap(timeout=5)
        return False, supervisor.state == "closed"
    if not supervisor.reap(timeout=5):
        return False, False
    return supervisor.returncode == 0, True


def _same_file(directory_fd, name, expected, uid):
    """以 dirfd 相對不跟隨符號連結核對 regular file 身分與唯一硬連結。"""
    info = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
    return (stat.S_ISREG(info.st_mode) and info.st_uid == uid and info.st_nlink == 1
            and info.st_dev == expected.st_dev and info.st_ino == expected.st_ino)


def _same_fstat(info, expected, uid):
    """核對已開啟檔案 FD 的 fstat 身分與預期紀錄一致。"""
    return (stat.S_ISREG(info.st_mode) and info.st_uid == uid and info.st_nlink == 1
            and info.st_dev == expected.st_dev and info.st_ino == expected.st_ino)


def run_probe():
    """執行一次合成能力實驗；分開回報 probe_outcome、cleanup_outcome 與固定原因碼。

    不變條件：
    - 失敗只回固定原因碼，不含底層例外 payload／鏈或私人資料。
    - 不重試 close、fsync、replace 或清理；不進行遞迴、glob 或掃描清理。
    - 子程序未確認回收、FD 關閉失敗或存在身分疑慮時，保留精確自有路徑並回傳 cleanup_outcome="unknown"。
    """
    root_fd, tmp_fd = _preflight()
    uid = os.getuid()
    name = "codex-storage-probe-" + secrets.token_hex(16)
    directory_fd = None
    directory_info = None
    files = {}
    descriptors = []
    child_confirmed = True
    identity_suspect = False
    probe_ok = False
    probe_reason = None
    cleanup_ok = False
    cleanup_reason = None
    created = False
    try:
        try:
            os.mkdir(name, 0o700, dir_fd=tmp_fd)
            created = True
            directory_fd = os.open(
                name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=tmp_fd
            )
            directory_info = os.fstat(directory_fd)
            named = os.stat(name, dir_fd=tmp_fd, follow_symlinks=False)
            if (not stat.S_ISDIR(directory_info.st_mode) or directory_info.st_uid != uid
                    or stat.S_IMODE(directory_info.st_mode) != 0o700 or not _acl_absent(directory_fd)
                    or (named.st_dev, named.st_ino) != (directory_info.st_dev, directory_info.st_ino)
                    or directory_info.st_dev != os.fstat(tmp_fd).st_dev):
                raise _StepFailure("private_directory_rejected", identity_suspect=True)

            def create_file(filename):
                if filename not in _ALLOWED_FILES:
                    raise _StepFailure("file_rejected", identity_suspect=True)
                fd = os.open(
                    filename, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                    0o600, dir_fd=directory_fd,
                )
                descriptors.append(fd)
                info = os.fstat(fd)
                if (not stat.S_ISREG(info.st_mode) or info.st_uid != uid or info.st_nlink != 1
                        or stat.S_IMODE(info.st_mode) != 0o600 or info.st_dev != directory_info.st_dev
                        or not _same_file(directory_fd, filename, info, uid)):
                    raise _StepFailure("file_rejected", identity_suspect=True)
                files[filename] = info
                return fd

            lock_fd = create_file("writer.lock")
            try:
                duplicate = os.open(
                    "writer.lock", os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                    0o600, dir_fd=directory_fd,
                )
            except FileExistsError:
                pass
            else:
                descriptors.append(duplicate)
                raise _StepFailure("exclusive_creation_failed", identity_suspect=True)
            if not _same_file(directory_fd, "writer.lock", files["writer.lock"], uid):
                raise _StepFailure("lock_identity_changed", identity_suspect=True)
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            child_confirmed = False  # 啟動過程若拋錯，不能假定沒有子程序或已回收。
            ok, child_confirmed = _child_lock_test(directory_fd, files["writer.lock"], "blocked")
            if not ok:
                raise _StepFailure("lock_conflict_unconfirmed")
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
            child_confirmed = False
            ok, child_confirmed = _child_lock_test(directory_fd, files["writer.lock"], "available")
            if not ok:
                raise _StepFailure("lock_release_unconfirmed")
            old_fd = create_file("record.json")
            if os.write(old_fd, b"synthetic A") != len(b"synthetic A"):
                raise _StepFailure("short_write")
            os.fsync(old_fd)
            new_fd = create_file("record.tmp")
            if os.write(new_fd, b"synthetic B") != len(b"synthetic B"):
                raise _StepFailure("short_write")
            os.fsync(new_fd)
            os.replace("record.tmp", "record.json", src_dir_fd=directory_fd, dst_dir_fd=directory_fd)
            files["record.json"] = files.pop("record.tmp")
            os.fsync(directory_fd)
            current = os.open("record.json", os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=directory_fd)
            descriptors.append(current)
            if (not _same_file(directory_fd, "record.json", files["record.json"], uid)
                    or not _same_fstat(os.fstat(current), files["record.json"], uid)):
                raise _StepFailure("file_rejected", identity_suspect=True)
            if os.read(current, 4097) != b"synthetic B":
                raise _StepFailure("new_content_mismatch")
            os.lseek(old_fd, 0, os.SEEK_SET)
            if os.read(old_fd, 4097) != b"synthetic A":
                raise _StepFailure("old_content_mismatch")
            probe_ok = True
        except _StepFailure as exc:
            probe_ok = False
            probe_reason = exc.reason_code if exc.reason_code in _FIXED_PROBE_REASONS else "probe_operation_failed"
            identity_suspect = exc.identity_suspect
        except Exception:
            probe_ok = False
            probe_reason = "probe_operation_failed"
    finally:
        # 確認所有檔案 fd 關閉一次；失敗絕不重試。
        closed = True
        for fd in reversed(descriptors):
            try:
                os.close(fd)
            except OSError:
                closed = False

        unlinked_and_rmdir = False
        if not created:
            unlinked_and_rmdir = True
        elif child_confirmed and closed and not identity_suspect and directory_fd is not None and directory_info is not None:
            try:
                named = os.stat(name, dir_fd=tmp_fd, follow_symlinks=False)
                dir_fstat = os.fstat(directory_fd)
                if ((named.st_dev, named.st_ino) != (directory_info.st_dev, directory_info.st_ino)
                        or (dir_fstat.st_dev, dir_fstat.st_ino) != (directory_info.st_dev, directory_info.st_ino)):
                    cleanup_reason = "identity_suspect"
                elif any(
                    key not in _ALLOWED_FILES or not _same_file(directory_fd, key, value, uid)
                    for key, value in files.items()
                ):
                    cleanup_reason = "identity_suspect"
                else:
                    for key in list(files.keys()):
                        os.unlink(key, dir_fd=directory_fd)
                    os.rmdir(name, dir_fd=tmp_fd)
                    unlinked_and_rmdir = True
            except Exception:
                cleanup_reason = "cleanup_operation_failed"
        else:
            if not child_confirmed:
                cleanup_reason = "child_unconfirmed"
            elif not closed:
                cleanup_reason = "fd_close_failed"
            elif identity_suspect:
                cleanup_reason = "identity_suspect"
            else:
                cleanup_reason = "cleanup_operation_failed"

        # 私有／父目錄 fd 保留至相對清理完成，再依序各關閉一次（絕不重試）。
        all_dirs_closed = True
        for fd in (directory_fd, tmp_fd, root_fd):
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    all_dirs_closed = False

        if unlinked_and_rmdir and all_dirs_closed:
            cleanup_ok = True
            cleanup_reason = None
        else:
            cleanup_ok = False
            if cleanup_reason is None and not all_dirs_closed:
                cleanup_reason = "fd_close_failed"

    return {
        "probe_outcome": "passed" if probe_ok else "unknown",
        "probe_reason": probe_reason,
        "cleanup_outcome": "complete" if cleanup_ok else "unknown",
        "cleanup_reason": cleanup_reason,
        "artifact": None if cleanup_ok or not created else "/tmp/" + name,
    }


def main(argv=None):
    """只有明確 --execute 才執行固定路徑探針；失敗回傳固定原因碼與非零狀態。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--execute", action="store_true")
    options = parser.parse_args(argv)
    if not options.execute:
        print("probe not executed")
        return 0
    try:
        result = run_probe()
    except ProbeError:
        result = {
            "probe_outcome": "rejected",
            "probe_reason": "preflight_rejected",
            "cleanup_outcome": "not_needed",
            "cleanup_reason": None,
            "artifact": None,
        }
        print(result)
        return 1
    print(result)
    return 0 if result["probe_outcome"] == "passed" and result["cleanup_outcome"] == "complete" else 1


if __name__ == "__main__":
    sys.exit(main())
