"""受限文字區塊切分；PDF 解碼必須由獨立、無憑證的隔離環境執行。

此模組不執行 PDF 解析，也不授權或發布區塊。呼叫者必須在持久化前
以資料庫交易重驗租戶、文件、有效世代及工作租約。
"""

from dataclasses import dataclass
from hashlib import sha256
from uuid import UUID

CHUNKER_VERSION = "page-char-v1"
MAX_PAGES = 100
MAX_CHARS_PER_CHUNK = 4096
MAX_CHUNKS = 1000
MAX_DOCUMENT_CHARS = 2_000_000


class ChunkLimitError(ValueError):
    """輸入超過固定資源上限，不應發布部分結果。"""


@dataclass(frozen=True)
class Source:
    """由可信交易取得的來源身分；不得依文件內容產生。"""

    tenant_id: UUID
    document_id: UUID
    document_version_id: UUID
    generation: UUID


@dataclass(frozen=True)
class Chunk:
    """切分後的來源、頁碼、內容摘要及版本資訊；不代表已授權持久化。"""
    source: Source
    chunk_index: int
    page_start: int
    page_end: int
    content: str
    content_hash: str
    parser_version: str
    chunker_version: str = CHUNKER_VERSION


def chunk_pages(
    pages: list[str],
    source: Source,
    *,
    parser_version: str,
    max_chars: int = MAX_CHARS_PER_CHUNK,
    max_chunks: int = MAX_CHUNKS,
    max_pages: int = MAX_PAGES,
) -> tuple[Chunk, ...]:
    """依頁碼與固定字元上限切分文字；失敗時不回傳部分區塊。

    頁碼從 1 起算，區塊不跨頁，依 Unicode 字元順序切分並移除片段
    前後空白；摘要是內容 UTF-8 位元組的 SHA-256。PDF 文字一律視為
    不可信資料，這個函式不解讀任何文件指令。
    """
    if (not isinstance(pages, list) or not isinstance(source, Source)
            or not isinstance(parser_version, str) or not parser_version
            or len(parser_version) > 100):
        raise ValueError("invalid input")
    for value, upper in ((max_chars, MAX_CHARS_PER_CHUNK),
                         (max_chunks, MAX_CHUNKS), (max_pages, MAX_PAGES)):
        if type(value) is not int or not 1 <= value <= upper:
            raise ValueError("invalid limit")
    if len(pages) > max_pages:
        raise ChunkLimitError("page limit exceeded")
    if any(not isinstance(page, str) for page in pages):
        raise ValueError("invalid page")
    if sum(map(len, pages)) > MAX_DOCUMENT_CHARS:
        raise ChunkLimitError("document text limit exceeded")

    chunks: list[Chunk] = []
    for page_number, page in enumerate(pages, 1):
        for offset in range(0, len(page), max_chars):
            content = page[offset:offset + max_chars].strip()
            if not content:
                continue
            if len(chunks) >= max_chunks:
                raise ChunkLimitError("chunk limit exceeded")
            try:
                digest = sha256(content.encode("utf-8")).hexdigest()
            except UnicodeEncodeError as exc:
                raise ValueError("invalid unicode") from exc
            chunks.append(Chunk(source, len(chunks), page_number, page_number,
                                content, digest, parser_version))
    if not chunks:
        raise ValueError("document contains no text")
    return tuple(chunks)
