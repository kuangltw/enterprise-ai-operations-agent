"""實驗用 Linux 解析 bootstrap；只由專用測試 launcher 執行。"""

import ctypes
import io
import json
import logging
import os
import sys

sys.path.insert(0, "/pypdf.whl")
from pypdf import PdfReader
import pypdf.filters  # 延後匯入會讓 subprocess/selectors 於讀取 PDF 後探測 epoll。

logging.disable(logging.CRITICAL)
ALLOW = (
    "read", "write", "close", "fstat", "newfstatat", "lseek",
    "munmap", "brk", "rt_sigaction", "rt_sigprocmask", "rt_sigreturn", "ioctl",
    "pread64", "readv", "writev", "access", "fcntl", "readlink", "readlinkat",
    "getrandom", "futex", "clock_gettime", "getpid", "gettid", "getuid", "geteuid",
    "getgid", "getegid", "getcwd", "statx", "openat", "fadvise64", "madvise",
    "getdents64", "prlimit64", "exit", "exit_group", "arch_prctl", "set_tid_address",
    "set_robust_list", "rseq", "getrusage", "uname", "sysinfo",
)


def install_filter():
    """預載完成後僅允許固定 x86-64 syscall；不允許 exec、程序或 socket。"""
    sec = ctypes.CDLL("libseccomp.so.2", use_errno=True)
    sec.seccomp_arch_native.restype = ctypes.c_uint32
    if sec.seccomp_arch_native() != 0xC000003E:
        raise RuntimeError("unsupported architecture")
    sec.seccomp_init.argtypes = [ctypes.c_uint32]
    sec.seccomp_init.restype = ctypes.c_void_p
    sec.seccomp_syscall_resolve_name.argtypes = [ctypes.c_char_p]
    sec.seccomp_syscall_resolve_name.restype = ctypes.c_int
    sec.seccomp_rule_add.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_int, ctypes.c_uint]
    class ArgCmp(ctypes.Structure):
        _fields_ = [("arg", ctypes.c_uint), ("op", ctypes.c_int),
                    ("datum_a", ctypes.c_uint64), ("datum_b", ctypes.c_uint64)]
    sec.seccomp_rule_add_array.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_int,
                                          ctypes.c_uint, ctypes.POINTER(ArgCmp)]
    sec.seccomp_load.argtypes = [ctypes.c_void_p]
    sec.seccomp_release.argtypes = [ctypes.c_void_p]
    ctx = sec.seccomp_init(0x80000000)  # SCMP_ACT_KILL_PROCESS
    if not ctx:
        raise RuntimeError("seccomp unavailable")
    try:
        for name in ALLOW:
            nr = sec.seccomp_syscall_resolve_name(name.encode("ascii"))
            if nr < 0 or sec.seccomp_rule_add(ctx, 0x7FFF0000, nr, 0):
                raise RuntimeError("seccomp rule unavailable")
        # mmap/mprotect 的第三個參數為 prot；不允許在讀取文件後新增 PROT_EXEC。
        comparison = ArgCmp(2, 7, 4, 0)  # SCMP_CMP_MASKED_EQ(prot & PROT_EXEC, 0)
        for name in ("mmap", "mprotect"):
            nr = sec.seccomp_syscall_resolve_name(name.encode("ascii"))
            if nr < 0 or sec.seccomp_rule_add_array(ctx, 0x7FFF0000, nr, 1, ctypes.byref(comparison)):
                raise RuntimeError("seccomp memory rule unavailable")
        if sec.seccomp_load(ctx):
            raise RuntimeError("seccomp load failed")
    finally:
        sec.seccomp_release(ctx)


def read_exact(count):
    # 管線單次讀取可能不足指定長度；提早 EOF 必須拒絕，不接受截斷封包。
    data = bytearray()
    while len(data) < count:
        chunk = os.read(0, min(65536, count - len(data)))
        if not chunk:
            raise ValueError("short input")
        data.extend(chunk)
    return bytes(data)


def write_all(data):
    # 部分寫入時保留未傳送區段，直到完整封包寫出。
    view = memoryview(data)
    while view:
        sent = os.write(1, view)
        if sent <= 0:
            raise ValueError("short output")
        view = view[sent:]


def main():
    install_filter()
    os.write(1, b"R")  # 只有成功套用 allowlist 才能要求輸入。
    try:
        size = int.from_bytes(read_exact(4), "big")
        if not 5 <= size <= 10 * 1024 * 1024:
            raise ValueError("size")
        data = read_exact(size)
        if not data.startswith(b"%PDF-"):
            raise ValueError("header")
        reader = PdfReader(io.BytesIO(data), strict=True)
        if reader.is_encrypted or len(reader.pages) > 100:
            raise ValueError("pages")
        pages = []
        count = 0
        for page in reader.pages:
            value = page.extract_text() or ""
            count += len(value)
            if count > 2_000_000:
                raise ValueError("text")
            pages.append(value)
        if not any(page.strip() for page in pages):
            raise ValueError("empty")
        output = json.dumps({"pages": pages, "parser_version": "pypdf-7.1.0"}, ensure_ascii=True).encode("ascii")
        if len(output) > 12_000_000:
            raise ValueError("output")
        write_all(b"S" + len(output).to_bytes(4, "big") + output)
        return 0
    except Exception:
        os.write(1, b"E")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
