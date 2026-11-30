"""純 Embedding 介面及僅供測試的確定性假實作。

此模組不負責資料授權、模型服務連線或索引發布；呼叫端必須另行執行這些契約。
"""

from dataclasses import dataclass
import hashlib
import json
import math
from typing import Protocol, Sequence


@dataclass(frozen=True)
class ModelSpec:
    """指定模型識別與向量維度；部署時須核對 revision 的不可變性。"""

    provider: str
    model: str
    revision: str
    dimensions: int
    input_policy: str = "reject_over_limit"
    normalization: str = "l2-float32"

    def __post_init__(self) -> None:
        if any(not isinstance(v, str) or not v.strip() for v in (self.provider, self.model, self.revision, self.input_policy, self.normalization)):
            raise ValueError("model identity must be specified")
        if self.revision.lower() == "latest":
            raise ValueError("model revision must be immutable")
        if type(self.dimensions) is not int or not 1 <= self.dimensions <= 65536:
            raise ValueError("invalid dimensions")

    @property
    def spec_hash(self) -> str:
        """回傳涵蓋所有設定欄位的穩定 SHA-256；部署層仍須驗證 revision。"""
        value = {"provider": self.provider, "model": self.model, "revision": self.revision,
                 "dimensions": self.dimensions, "input_policy": self.input_policy,
                 "normalization": self.normalization}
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
