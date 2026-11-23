"""供受隔離容器透過 stdin 解析合成 PDF；不可直接當成安全沙箱。"""

import io
import json
import logging
import sys

from pypdf import PdfReader

logging.disable(logging.CRITICAL)

MAX_BYTES = 10 * 1024 * 1024
MAX_PAGES = 100
MAX_TEXT = 2_000_000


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
    raise SystemExit(main())
