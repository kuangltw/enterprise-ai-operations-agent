"""純 Embedding 介面及僅供測試的確定性假實作。

此模組不負責資料授權、模型服務連線或索引發布；呼叫端必須另行執行這些契約。
"""

from dataclasses import dataclass
import hashlib
import json
import math
from typing import Protocol, Sequence


@dataclass(frozen=True)
class SparseVector:
    """不可變稀疏詞彙向量（嚴格遞增索引與有限正數權重）。"""

    indices: tuple[int, ...]
    values: tuple[float, ...]


@dataclass(frozen=True)
class HybridEmbedding:
    """單一文字的雙向量推論結果（Dense + Sparse）。"""

    dense: list[float]
    sparse: SparseVector


@dataclass(frozen=True)
class ModelSpec:
    """指定模型識別與向量維度；部署時須核對 revision 的不可變性。"""

    provider: str
    model: str
    revision: str
    dimensions: int
    input_policy: str = "reject_over_limit"
    normalization: str = "l2-float32"
    profile_version: str = "dense_v1"
    vocab_size: int | None = None

    def __post_init__(self) -> None:
        if any(not isinstance(v, str) or not v.strip() for v in (self.provider, self.model, self.revision, self.input_policy, self.normalization)):
            raise ValueError("model identity must be specified")
        if self.revision.lower() == "latest":
            raise ValueError("model revision must be immutable")
        if type(self.dimensions) is not int or not 1 <= self.dimensions <= 65536:
            raise ValueError("invalid dimensions")
        if self.profile_version not in ("dense_v1", "hybrid_v1"):
            raise ValueError("invalid profile_version")
        if self.profile_version == "dense_v1":
            if self.vocab_size is not None:
                raise ValueError("dense_v1 must not set vocab_size")
        elif type(self.vocab_size) is not int or not 1 <= self.vocab_size <= 2_000_000:
            raise ValueError("hybrid_v1 requires valid vocab_size")

    @property
    def spec_hash(self) -> str:
        """回傳涵蓋所有設定欄位的穩定 SHA-256；部署層仍須驗證 revision。"""
        value: dict[str, object] = {
            "provider": self.provider,
            "model": self.model,
            "revision": self.revision,
            "dimensions": self.dimensions,
            "input_policy": self.input_policy,
            "normalization": self.normalization,
        }
        if self.profile_version == "hybrid_v1":
            value["profile_version"] = self.profile_version
            value["vocab_size"] = self.vocab_size
            value["sparse_format"] = "bge-m3-lexical-v1"
        raw = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
        return hashlib.sha256(raw).hexdigest()


class EmbeddingProvider(Protocol):
    """批次輸出須與輸入順序一致；輸出仍需由呼叫端驗證。"""

    spec: ModelSpec

    def embed(self, texts: Sequence[str]) -> list[list[float]]: ...


def validate_embeddings(vectors: Sequence[Sequence[float]], *, expected_count: int, dimensions: int) -> None:
    """檢查筆數、維度及有限值；float32 與零範數仍須在 manifest 階段驗證。"""
    if type(expected_count) is not int or not 1 <= expected_count <= 65536:
        raise ValueError("invalid expected count")
    if type(dimensions) is not int or not 1 <= dimensions <= 65536:
        raise ValueError("invalid dimensions")
    if len(vectors) != expected_count:
        raise ValueError("unexpected vector count")
    try:
        for vector in vectors:
            if len(vector) != dimensions or any(
                isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value)
                for value in vector
            ):
                raise ValueError("invalid vector")
    except OverflowError as exc:
        raise ValueError("invalid vector") from exc


def validate_sparse_vector(sparse: SparseVector, *, vocab_size: int, max_entries: int = 512) -> None:
    """驗證稀疏向量索引嚴格遞增、在詞彙範圍內，且權重為有限正數。"""
    if not isinstance(sparse, SparseVector):
        raise ValueError("invalid sparse vector")
    if type(vocab_size) is not int or not 1 <= vocab_size <= 2_000_000:
        raise ValueError("invalid vocab_size")
    if len(sparse.indices) != len(sparse.values) or len(sparse.indices) > max_entries:
        raise ValueError("invalid sparse vector length")
    prev = -1
    for idx, val in zip(sparse.indices, sparse.values):
        if type(idx) is not int or idx <= prev or idx < 0 or idx >= vocab_size:
            raise ValueError("invalid or unsorted sparse index")
        if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(float(val)) or float(val) <= 0.0:
            raise ValueError("invalid sparse value")
        prev = idx


class FakeEmbeddingProvider:
    """可重現的測試替身；沒有語意，不可用於正式索引。"""

    def __init__(self, spec: ModelSpec) -> None:
        if spec.provider != "fake":
            raise ValueError("fake provider requires fake identity")
        self.spec = spec

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        result = []
        for text in texts:
            seed = text.encode("utf-8")
            vector = []
            for index in range(self.spec.dimensions):
                digest = hashlib.sha256(index.to_bytes(4, "big") + seed).digest()
                vector.append(int.from_bytes(digest[:4], "big") / 0xFFFFFFFF * 2 - 1)
            result.append(vector)
        return result

    def embed_hybrid(self, texts: Sequence[str]) -> list[HybridEmbedding]:
        """產生確定性測試用雙向量（僅供測試，無真實語意）。"""
        if self.spec.profile_version != "hybrid_v1" or self.spec.vocab_size is None:
            raise ValueError("embed_hybrid requires hybrid_v1 ModelSpec")
        dense_list = self.embed(texts)
        results: list[HybridEmbedding] = []
        for text, dense in zip(texts, dense_list):
            seed = text.encode("utf-8")
            pairs: dict[int, float] = {}
            for slot in range(4):
                digest = hashlib.sha256(b"sparse:" + slot.to_bytes(2, "big") + seed).digest()
                tok_id = 4 + (int.from_bytes(digest[:4], "big") % max(1, self.spec.vocab_size - 4))
                weight = round(0.1 + (int.from_bytes(digest[4:8], "big") / 0xFFFFFFFF) * 2.0, 6)
                if weight > pairs.get(tok_id, 0.0):
                    pairs[tok_id] = weight
            sorted_items = sorted(pairs.items())
            sparse = SparseVector(
                indices=tuple(k for k, _ in sorted_items),
                values=tuple(v for _, v in sorted_items),
            )
            results.append(HybridEmbedding(dense=dense, sparse=sparse))
        return results
