"""合成 PDF 的 bwrap 實驗；僅限手動執行，不作正式 Worker 放行。"""

import argparse
from pathlib import Path
import re
import unittest
import zlib

from launcher import SandboxFailure, parse_synthetic

WHEEL = None


def pdf_fixture(texts, *, compressed=False):
    # 自行產生合成 PDF 與交叉參照表，不依賴真實企業文件。
    objects = [b"<< /Type /Catalog /Pages 2 0 R >>", None]
    pages = []
    for value in texts:
        page = len(objects) + 1
        pages.append(page)
        stream = f"BT /F1 12 Tf 72 720 Td ({value}) Tj ET".encode("ascii")
        if compressed:
            stream = zlib.compress(stream)
        objects.append(f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 << /Type /Font /Subtype /Type1 /BaseFont /Helvetica >> >> >> /Contents {page + 1} 0 R >>".encode())
        objects.append(b"<< /Length " + str(len(stream)).encode() +
                       (b" /Filter /FlateDecode" if compressed else b"") + b" >>\nstream\n" + stream + b"\nendstream")
    objects[1] = f"<< /Type /Pages /Count {len(pages)} /Kids [{' '.join(f'{p} 0 R' for p in pages)}] >>".encode()
    result = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for index, obj in enumerate(objects, 1):
        offsets.append(len(result))
        result += f"{index} 0 obj\n".encode() + obj + b"\nendobj\n"
    xref = len(result)
    result += f"xref\n0 {len(offsets)}\n0000000000 65535 f \n".encode()
    for offset in offsets[1:]:
        result += f"{offset:010d} 00000 n \n".encode()
    return bytes(result + f"trailer\n<< /Size {len(offsets)} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode())


def cjk_fixture():
    # 以合成 ToUnicode CMap 驗證中文字元映射，而非依賴系統字型。
    cmap = (b"/CIDInit /ProcSet findresource begin\n12 dict begin\nbegincmap\n"
            b"/CIDSystemInfo << /Registry (Synthetic) /Ordering (Synthetic) /Supplement 0 >> def\n"
            b"/CMapName /Synthetic def\n/CMapType 2 def\n"
            b"1 begincodespacerange\n<00> <ff>\nendcodespacerange\n"
            b"2 beginbfchar\n<01> <4e2d>\n<02> <6587>\nendbfchar\n"
            b"endcmap\nCMapName currentdict /CMap defineresource pop\nend\nend")
    content = b"BT /F1 12 Tf 72 720 Td <0102> Tj ET"
    objects = [b"<< /Type /Catalog /Pages 2 0 R >>",
               b"<< /Type /Pages /Count 1 /Kids [3 0 R] >>",
               b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 5 0 R >> >> /Contents 4 0 R >>",
               b"<< /Length " + str(len(content)).encode() + b" >>\nstream\n" + content + b"\nendstream",
               b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /ToUnicode 6 0 R >>",
               b"<< /Length " + str(len(cmap)).encode() + b" >>\nstream\n" + cmap + b"\nendstream"]
    result = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for index, obj in enumerate(objects, 1):
        offsets.append(len(result))
        result += f"{index} 0 obj\n".encode() + obj + b"\nendobj\n"
    xref = len(result)
    result += f"xref\n0 {len(offsets)}\n0000000000 65535 f \n".encode()
    for offset in offsets[1:]:
        result += f"{offset:010d} 00000 n \n".encode()
    return bytes(result + f"trailer\n<< /Size {len(offsets)} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode())


def xref_stream_fixture():
    # 將合成傳統 xref 轉為 PDF 1.5 串流，驗證另一種索引格式。
    original = pdf_fixture(["xref"])
    match = re.search(rb"startxref\n(\d+)\n%%EOF", original)
    if match is None:
        raise AssertionError("synthetic xref missing")
    xref = int(match.group(1))
    prefix = original[:xref].replace(b"%PDF-1.4", b"%PDF-1.5", 1)
    entries = [(0, 0, 65535)]
    for line in original[xref:].splitlines()[3:]:
        if line == b"trailer":
            break
        entries.append((1, int(line[:10]), 0))
    entries.append((1, len(prefix), 0))
    data = zlib.compress(b"".join(bytes([kind]) + offset.to_bytes(4, "big") + generation.to_bytes(2, "big")
                                    for kind, offset, generation in entries))
    number = len(entries) - 1
    stream = (f"{number} 0 obj\n<< /Type /XRef /Size {len(entries)} /W [1 4 2] /Root 1 0 R "
              f"/Filter /FlateDecode /Length {len(data)} >>\nstream\n").encode()
    return prefix + stream + data + b"\nendstream\nendobj\n" + f"startxref\n{len(prefix)}\n%%EOF\n".encode()


class SandboxTest(unittest.TestCase):
    def test_real_parser_single_and_multipage_compressed(self):
        for pages, compressed in ((["hello"], False), (["first", "second"], True)):
            with self.subTest(pages=pages):
                result = parse_synthetic(pdf_fixture(pages, compressed=compressed), WHEEL)
                self.assertEqual(result["pages"], pages)

    def test_rejects_damaged_and_empty_text(self):
        for payload in (b"%PDF-invalid", pdf_fixture([""])):
            with self.subTest(payload_length=len(payload)):
                with self.assertRaises(SandboxFailure) as caught:
                    parse_synthetic(payload, WHEEL)
                self.assertTrue(caught.exception.ready)
                self.assertTrue(caught.exception.rejected)
                self.assertEqual(caught.exception.exit_code, 1)

    def test_cjk_tounicode_and_xref_stream(self):
        self.assertEqual(parse_synthetic(cjk_fixture(), WHEEL)["pages"], ["中文"])
        self.assertEqual(parse_synthetic(xref_stream_fixture(), WHEEL)["pages"], ["xref"])


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("wheel", type=Path)
    args, rest = parser.parse_known_args()
    WHEEL = args.wheel
    unittest.main(argv=[__file__, *rest])
