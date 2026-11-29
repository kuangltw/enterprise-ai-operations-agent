"""隔離實驗用單筆 checkpoint 儲存，僅提供寫入與重啟觀察。"""

from contextlib import contextmanager
import os
import stat
import sys

from cleanup_checkpoint import CheckpointError, assess_restart, decode_checkpoint


class StoreUnavailable(RuntimeError):
    """儲存拒絕或結果不明。呼叫端不得以重建目錄解除阻擋。"""


_RECORD = "checkpoint"
_PENDING = "checkpoint.pending"
_MAX_BYTES = 4096


@contextmanager
def _locked_directory(dir_fd):
    # 呼叫端提供可信目錄 FD；本 context manager 僅持有自行開啟的 FD 與排他鎖。
    if sys.platform != "linux" or os.geteuid() == 0:
        raise StoreUnavailable("checkpoint store unavailable")
    import fcntl

    # 另開一個檔案描述，確保同程序的競爭呼叫也不會共用同一把鎖。
    fd = os.open(".", os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC, dir_fd=dir_fd)
    try:
        info = os.fstat(fd)
        if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
            raise StoreUnavailable("checkpoint store unavailable")
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield fd
    finally:
        os.close(fd)


def _exists(fd, name):
    # 僅明確不存在可回傳 False；其他查詢錯誤須由呼叫端拒絕。
    try:
        os.stat(name, dir_fd=fd, follow_symlinks=False)
    except FileNotFoundError:
        return False
    return True


def persist_direct_child_intent(dir_fd: int) -> None:
    """同步單一合成 scope 的 pending 標記，任何殘留都阻擋再次建立。

    目錄由可信測試程式先配置。標記保持原樣，沒有跨重啟恢復或解除功能。
    """
    try:
        with _locked_directory(dir_fd) as directory:
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
            fd = os.open("direct-child.pending", flags, 0o600, dir_fd=directory)
            try:
                data = b"synthetic-direct-child/v1:pending\n"
                os.fchmod(fd, 0o600)
                if os.write(fd, data) != len(data):
                    raise StoreUnavailable("direct child intent unavailable")
                os.fsync(fd)
            finally:
                os.close(fd)
            os.fsync(directory)
        return
    except OSError:
        pass
    raise StoreUnavailable("direct child intent unavailable")


def persist_once(dir_fd: int, data: bytes) -> None:
    """將合成 checkpoint 寫入新的私有實驗目錄；任何殘留皆阻擋重寫。

    呼叫端先提供可信的原生 Linux 目錄 FD，且須確保同 UID 的非合作
    程序無法替換目錄內容。本介面不驗證掛載、ACL 或主機快照回滾。
    """
    try:
        decode_checkpoint(data)
        with _locked_directory(dir_fd) as directory:
            if _exists(directory, _RECORD):
                raise StoreUnavailable("checkpoint store unavailable")
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
            pending = os.open(_PENDING, flags, 0o600, dir_fd=directory)
            try:
                os.fchmod(pending, 0o600)
                if os.write(pending, data) != len(data):
                    raise StoreUnavailable("checkpoint store unavailable")
                os.fsync(pending)
            finally:
                os.close(pending)
            os.rename(_PENDING, _RECORD, src_dir_fd=directory, dst_dir_fd=directory)
            os.fsync(directory)
        return
    except (OSError, CheckpointError):
        pass
    raise StoreUnavailable("checkpoint store unavailable")


def recover(dir_fd: int):
    """只產生重啟觀察。可讀紀錄不證明目錄同步成功或清理結案。"""
    try:
        with _locked_directory(dir_fd) as directory:
            if _exists(directory, _PENDING):
                raise StoreUnavailable("checkpoint store unavailable")
            flags = os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC
            fd = os.open(_RECORD, flags, dir_fd=directory)
            try:
                info = os.fstat(fd)
                if (
                    not stat.S_ISREG(info.st_mode)
                    or info.st_uid != os.geteuid()
                    or stat.S_IMODE(info.st_mode) != 0o600
                    or info.st_nlink != 1
                    or not 0 < info.st_size <= _MAX_BYTES
                ):
                    raise StoreUnavailable("checkpoint store unavailable")
                data = os.read(fd, _MAX_BYTES + 1)
                if len(data) != info.st_size:
                    raise StoreUnavailable("checkpoint store unavailable")
            finally:
                os.close(fd)
            return assess_restart(decode_checkpoint(data))
    except (OSError, CheckpointError):
        pass
    raise StoreUnavailable("checkpoint store unavailable")
