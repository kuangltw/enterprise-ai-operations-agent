"""建立與儲存無關、可重現的向量清單。"""

from dataclasses import dataclass
import hashlib
import json
import math
import re
import struct
from typing import Sequence
from uuid import UUID, uuid5

from .embedding_provider import ModelSpec


@dataclass(frozen=True)
class Chunk:
    """索引片段的來源資訊與尚未正規化的向量。"""

    index: int
    page_start: int
    page_end: int
    content_hash: str
    vector: Sequence[float]


@dataclass(frozen=True)
class ManifestChunk:
    """以明確 byte order 保存的向量及其穩定識別。"""

    index: int
    page_start: int
    page_end: int
    content_hash: str
    point_id: UUID
    vector_bytes: bytes


@dataclass(frozen=True)
class Manifest:
    """清單雜湊涵蓋建置範圍與全部片段，且不包含自身。"""

    build_id: UUID
    tenant_id: str
    document_id: str
    version_id: str
    storage_generation: str
    model_spec_hash: str
    dimensions: int
    source_completion_hash: str
    parser_version: str
    chunker_version: str
    chunks: tuple[ManifestChunk, ...]
    manifest_hash: str


def encode_vector(vector: Sequence[float]) -> bytes:
    """L2 正規化後輸出小端 float32；非法值或零向量引發 ValueError。"""
    values = []
    try:
        for value in vector:
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError('invalid vector value')
            number = float(value)
            if not math.isfinite(number):
                raise ValueError('invalid vector value')
            # 輸入也必須可用 float32 表示，避免正規化掩蓋溢位。
            struct.pack('<f', number)
            values.append(number)
        scale = max((abs(value) for value in values), default=0.0)
        if scale == 0:
            raise ValueError('invalid vector norm')
        scaled = [value / scale for value in values]
        norm = math.hypot(*scaled)
        result = bytearray()
        for value in scaled:
            encoded = struct.pack('<f', value / norm)
            if struct.unpack('<f', encoded)[0] == 0:
                encoded = b'\x00' * 4
            result.extend(encoded)
        return bytes(result)
    except (OverflowError, struct.error) as exc:
        raise ValueError('invalid vector value') from exc


def _canonical(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)


def _is_sha256(value: object) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def build_manifest(build_id: UUID, *, tenant_id: str, document_id: str, version_id: str,
                   storage_generation: str, model_spec: ModelSpec, source_completion_hash: str,
                   parser_version: str, chunker_version: str, expected_indices: Sequence[int],
                   chunks: Sequence[Chunk]) -> Manifest:
    """綁定可信來源與模型規格；片段必須完整符合呼叫端提供的預期索引。"""
    if not isinstance(build_id, UUID) or not isinstance(model_spec, ModelSpec):
        raise ValueError('invalid build or model spec')
    if model_spec.normalization != 'l2-float32':
        raise ValueError('unsupported normalization')
    scope = [tenant_id, version_id, storage_generation, model_spec.spec_hash]
    if any(not isinstance(item, str) or not item.strip() for item in
           [tenant_id, document_id, version_id, storage_generation, parser_version, chunker_version]):
        raise ValueError('invalid source scope')
    if not _is_sha256(source_completion_hash) or not _is_sha256(model_spec.spec_hash):
        raise ValueError('invalid hash')
    expected = list(expected_indices)
    if (not 1 <= len(expected) <= 65536 or any(type(index) is not int or index < 0 for index in expected)
            or len(set(expected)) != len(expected)):
        raise ValueError('invalid expected indices')
    result = []
    seen = set()
    for chunk in chunks:
        if type(chunk.index) is not int or chunk.index < 0 or chunk.index in seen:
            raise ValueError('invalid or duplicate chunk index')
        if (type(chunk.page_start) is not int or type(chunk.page_end) is not int
                or chunk.page_start < 1 or chunk.page_end < chunk.page_start
                or not _is_sha256(chunk.content_hash)):
            raise ValueError('invalid chunk metadata')
        if len(chunk.vector) != model_spec.dimensions:
            raise ValueError('invalid vector dimensions')
        seen.add(chunk.index)
        point_id = uuid5(build_id, _canonical([*scope, chunk.index]))
        result.append(ManifestChunk(chunk.index, chunk.page_start, chunk.page_end, chunk.content_hash,
                                    point_id, encode_vector(chunk.vector)))
    if seen != set(expected):
        raise ValueError('incomplete or unexpected chunks')
    result.sort(key=lambda item: item.index)
    payload = {'build_id': str(build_id), 'tenant_id': tenant_id, 'document_id': document_id,
               'version_id': version_id, 'storage_generation': storage_generation,
               'model_spec_hash': model_spec.spec_hash, 'dimensions': model_spec.dimensions,
               'source_completion_hash': source_completion_hash, 'parser_version': parser_version,
               'chunker_version': chunker_version,
               'chunks': [{'index': c.index, 'page_start': c.page_start, 'page_end': c.page_end,
                           'content_hash': c.content_hash, 'point_id': str(c.point_id),
                           'vector_bytes': c.vector_bytes.hex()} for c in result]}
    digest = hashlib.sha256(_canonical(payload).encode('utf-8')).hexdigest()
    return Manifest(build_id, tenant_id, document_id, version_id, storage_generation,
                    model_spec.spec_hash, model_spec.dimensions, source_completion_hash,
                    parser_version, chunker_version, tuple(result), digest)


@dataclass(frozen=True)
class PersistedChunk:
    """自資料庫取回的不可變區塊與原始 float32 位元組。"""

    index: int
    page_start: int
    page_end: int
    content_hash: str
    point_id: UUID
    vector_bytes: bytes


def rebuild_manifest_from_persisted(
    build_id: UUID,
    *,
    tenant_id: str,
    document_id: str,
    version_id: str,
    storage_generation: str,
    model_spec: ModelSpec,
    source_completion_hash: str,
    parser_version: str,
    chunker_version: str,
    expected_point_count: int,
    expected_manifest_hash: str,
    chunks: Sequence[PersistedChunk],
) -> Manifest:
    """自已持久化的原始 float32 位元組精確重建 Manifest（絕不重新正規化，避免 1-ULP 漂移）。"""
    if not isinstance(build_id, UUID) or not isinstance(model_spec, ModelSpec):
        raise ValueError("invalid build or model spec")
    if model_spec.normalization != "l2-float32":
        raise ValueError("unsupported normalization")
    if any(
        not isinstance(item, str) or not item.strip()
        for item in [tenant_id, document_id, version_id, storage_generation, parser_version, chunker_version]
    ):
        raise ValueError("invalid source scope")
    if not _is_sha256(source_completion_hash) or not _is_sha256(model_spec.spec_hash) or not _is_sha256(expected_manifest_hash):
        raise ValueError("invalid hash")
    if type(expected_point_count) is not int or not 1 <= expected_point_count <= 1000:
        raise ValueError("invalid expected_point_count")

    scope = [tenant_id, version_id, storage_generation, model_spec.spec_hash]
    result: list[ManifestChunk] = []
    seen: set[int] = set()
    for item in chunks:
        if type(item.index) is not int or not 0 <= item.index < expected_point_count or item.index in seen:
            raise ValueError("invalid or duplicate persisted chunk index")
        if (
            type(item.page_start) is not int
            or type(item.page_end) is not int
            or item.page_start < 1
            or item.page_end < item.page_start
            or not _is_sha256(item.content_hash)
        ):
            raise ValueError("invalid persisted chunk metadata")
        raw = bytes(item.vector_bytes)
        if len(raw) != model_spec.dimensions * 4:
            raise ValueError("persisted vector_f32 length mismatch")
        floats = struct.unpack(f"<{model_spec.dimensions}f", raw)
        sq = 0.0
        for val in floats:
            if not math.isfinite(val):
                raise ValueError("non-finite persisted float32")
            sq += val * val
        if sq <= 0.0:
            raise ValueError("zero-norm persisted float32")
        expected_pid = uuid5(build_id, _canonical([*scope, item.index]))
        if item.point_id != expected_pid:
            raise ValueError("persisted point_id mismatch")
        seen.add(item.index)
        result.append(ManifestChunk(item.index, item.page_start, item.page_end, item.content_hash, expected_pid, raw))

    if len(seen) != expected_point_count:
        raise ValueError("incomplete persisted manifest chunks")
    result.sort(key=lambda c: c.index)
    payload = {
        "build_id": str(build_id),
        "tenant_id": tenant_id,
        "document_id": document_id,
        "version_id": version_id,
        "storage_generation": storage_generation,
        "model_spec_hash": model_spec.spec_hash,
        "dimensions": model_spec.dimensions,
        "source_completion_hash": source_completion_hash,
        "parser_version": parser_version,
        "chunker_version": chunker_version,
        "chunks": [
            {
                "index": c.index,
                "page_start": c.page_start,
                "page_end": c.page_end,
                "content_hash": c.content_hash,
                "point_id": str(c.point_id),
                "vector_bytes": c.vector_bytes.hex(),
            }
            for c in result
        ],
    }
    digest = hashlib.sha256(_canonical(payload).encode("utf-8")).hexdigest()
    if digest != expected_manifest_hash:
        raise ValueError("rebuilt manifest_hash mismatch")
    return Manifest(
        build_id,
        tenant_id,
        document_id,
        version_id,
        storage_generation,
        model_spec.spec_hash,
        model_spec.dimensions,
        source_completion_hash,
        parser_version,
        chunker_version,
        tuple(result),
        digest,
    )
