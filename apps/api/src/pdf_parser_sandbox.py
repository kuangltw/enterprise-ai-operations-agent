"""只從私有 stdin 讀取 PDF。隔離由外部執行環境提供。"""

import io
import json
import logging
import os
from pathlib import Path
import re
import sys

from pypdf import PdfReader

logging.disable(logging.CRITICAL)

MAX_BYTES = 10 * 1024 * 1024
MAX_PAGES = 100
MAX_TEXT = 2_000_000


def _systemd_ready(args: list[str]) -> None:
    """核心截止與 seccomp 皆生效後，才在該實例的私有資料通道送 READY。"""
    import ctypes

    deadline, boot_id, clock_inode = args
    invocation = os.environ["INVOCATION_ID"]
    if (not re.fullmatch(r"[0-9]{1,19}", deadline)
            or not re.fullmatch(r"[0-9a-f]{32}", invocation)
            or Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip() != boot_id
            or str(os.stat("/proc/self/ns/time").st_ino) != clock_inode):
        raise ValueError("parser clock or invocation identity mismatch")
    guard = ctypes.CDLL("/opt/libindex_parser_guard.so").index_parser_guard
    guard.argtypes = [ctypes.c_uint64]
    guard.restype = ctypes.c_int
    if guard(int(deadline)) != 0:
        raise RuntimeError("parser kernel guard unavailable")
    ready = f"R{invocation}\n".encode("ascii")
    if os.write(1, ready) != len(ready):
        raise RuntimeError("parser readiness unconfirmed")


def main() -> int:
    """讀入有界 PDF 並輸出有界 JSON；詳細例外不洩漏到呼叫端。"""
    try:
        data = sys.stdin.buffer.read(MAX_BYTES + 1)
        if len(data) > MAX_BYTES or not data.startswith(b"%PDF-"):
            raise ValueError("invalid PDF")
        reader = PdfReader(io.BytesIO(data), strict=True)
        if reader.is_encrypted or len(reader.pages) > MAX_PAGES:
            raise ValueError("unsupported PDF")
        pages = []
        total = 0
        for page in reader.pages:
            value = page.extract_text() or ""
            total += len(value)
            if total > MAX_TEXT:
                raise ValueError("text limit exceeded")
            pages.append(value)
        if not any(page.strip() for page in pages):
            raise ValueError("no text")
        # JSON 增長也有上限；ensure_ascii 會在控制字元或非 ASCII 時放大。
        output = json.dumps({"parser_version": "pypdf-7.1.0", "pages": pages},
                            ensure_ascii=True).encode("ascii")
        if len(output) > 12_000_000:
            raise ValueError("output limit exceeded")
        sys.stdout.buffer.write(output)
        return 0
    except Exception:
        sys.stderr.write("invalid_or_unsupported_pdf\n")
        return 1


if __name__ == "__main__":
    if len(sys.argv) != 1:
        try:
            if len(sys.argv) != 5 or sys.argv[1] != "--systemd":
                raise ValueError("invalid parser startup")
            _systemd_ready(sys.argv[2:])
        except Exception:
            raise SystemExit(2) from None
    raise SystemExit(main())
