"""Qdrant v1.13.6 向量寫入與全量讀回對帳客戶端。

契約重點：
1. 每租戶、每模型獨立實體 collection，僅使用該 collection scoped prw JWT（無 admin key）。
2. 建立或重用 collection 時讀回確認 dimensions 與 Dot 距離；不符即拒絕，禁止自動改寫。
3. 寫入後必須依凍結 manifest 逐點讀回驗證 point ID、完整 payload 與 float32 位元一致性；
   任何缺點、mismatch 或讀取失敗均不得宣告完成。
"""

from dataclasses import dataclass
import hashlib
import http.client
import json
import re
import struct
from typing import Any, Mapping, Sequence
from urllib import error as urllib_error
from urllib import request as urllib_request

from .vector_manifest import Manifest, ManifestChunk


class QdrantStoreError(RuntimeError):
    """Qdrant 連線或協定錯誤。"""


class QdrantAuthorizationError(QdrantStoreError):
    """Qdrant 授權失效或權限拒絕（HTTP 401/403），不得誤判為可重試或混淆為 DB 撤權。"""


class QdrantCollectionMismatchError(QdrantStoreError):
    """Collection 維度、距離設定、請求結構或租戶綁定不符（含 HTTP 400/404/422）。"""


class QdrantCollectionNotFoundError(QdrantCollectionMismatchError):
    """Qdrant collection 或資源不存在（HTTP 404）。"""


class QdrantConflictError(QdrantStoreError):
    """Qdrant 資源建立衝突（HTTP 409）。"""


class QdrantWriteUnknownError(QdrantStoreError):
    """寫入逾時、連線中斷、暫時性服務異常（408/429/5xx）或回覆不明，必須先對帳。"""


@dataclass(frozen=True)
class QdrantCollectionConfig:
    """不可變 Qdrant collection 規格。"""

    collection_name: str
    tenant_id: str
    model_spec_hash: str
    dimensions: int
    distance: str = "Dot"
    profile_version: str = "dense_v1"

    def __post_init__(self) -> None:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", self.collection_name):
            raise ValueError("invalid collection_name")
        if not self.tenant_id.strip() or not self.model_spec_hash.strip():
            raise ValueError("collection_name, tenant_id, and model_spec_hash are required")
        if self.distance != "Dot":
            raise ValueError("only Dot distance is supported")
        if type(self.dimensions) is not int or not 1 <= self.dimensions <= 65536:
            raise ValueError("invalid dimensions")
        if self.profile_version not in ("dense_v1", "hybrid_v1"):
            raise ValueError("invalid profile_version")


@dataclass(frozen=True)
class QdrantReconcileResult:
    """Qdrant 讀回對帳結果，對應 0020 operations 狀態轉移。"""

    next_state: str  # 'reconciled' | 'unknown' | 'mismatch'
    readback_outcome: str  # 'matched' | 'missing_points' | 'read_failed' | 'point_mismatch' | 'collection_mismatch'
    verified_point_count: int | None
    verification_hash: str | None


def _float32_list_from_bytes(raw: bytes) -> list[float]:
    count = len(raw) // 4
    return [struct.unpack("<f", raw[i * 4 : (i + 1) * 4])[0] for i in range(count)]


def _float32_bytes_from_floats(values: list[Any]) -> bytes:
    out = bytearray()
    for v in values:
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            raise ValueError("non-numeric vector value in Qdrant readback")
        out.extend(struct.pack("<f", float(v)))
    return bytes(out)


def _strict_json_equal(left: Any, right: Any) -> bool:
    """嚴格比對 JSON 結構，避免 Python 將 bool(True/False) 與 int(1/0) 視為相等。"""
    if type(left) is not type(right):
        return False
    if isinstance(left, dict):
        if left.keys() != right.keys():
            return False
        return all(_strict_json_equal(left[k], right[k]) for k in left)
    if isinstance(left, list):
        if len(left) != len(right):
            return False
        return all(_strict_json_equal(a, b) for a, b in zip(left, right))
    return left == right


def expected_point_payload(manifest: Manifest, chunk: ManifestChunk) -> dict[str, Any]:
    """產生與凍結 manifest 嚴格綁定之不可變 point payload（不含原文）。"""
    return {
        "tenant_id": manifest.tenant_id,
        "document_id": manifest.document_id,
        "version_id": manifest.version_id,
        "storage_generation": manifest.storage_generation,
        "build_id": str(manifest.build_id),
        "model_spec_hash": manifest.model_spec_hash,
        "source_completion_hash": manifest.source_completion_hash,
        "manifest_hash": manifest.manifest_hash,
        "parser_version": manifest.parser_version,
        "chunker_version": manifest.chunker_version,
        "chunk_index": chunk.index,
        "page_start": chunk.page_start,
        "page_end": chunk.page_end,
        "content_hash": chunk.content_hash,
    }


class QdrantVectorStore:
    """使用 collection scoped prw JWT 存取 Qdrant REST API。"""

    def __init__(
        self,
        *,
        base_url: str,
        api_token: str,
        config: QdrantCollectionConfig,
        timeout_seconds: float = 10.0,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self._api_token = api_token
        self.config = config
        self.timeout_seconds = timeout_seconds

    def _request(self, method: str, path: str, body: Mapping[str, Any] | None = None) -> dict[str, Any]:
        url = f"{self.base_url}{path}"
        headers = {
            "Accept": "application/json",
            "api-key": self._api_token,
        }
        data: bytes | None = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(body, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
        req = urllib_request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib_request.urlopen(req, timeout=self.timeout_seconds) as resp:
                raw = resp.read().decode("utf-8")
                parsed = json.loads(raw)
                if not isinstance(parsed, dict):
                    raise QdrantWriteUnknownError("unexpected Qdrant response type")
                return parsed
        except urllib_error.HTTPError as exc:
            code = exc.code
            try:
                exc.close()
            except Exception:
                pass
            if code in (401, 403):
                raise QdrantAuthorizationError(
                    f"Qdrant authorization failed: HTTP {code} on {method} {path}"
                ) from exc
            if code == 404:
                raise QdrantCollectionNotFoundError(
                    f"Qdrant resource not found: HTTP 404 on {method} {path}"
                ) from exc
            if code == 409:
                raise QdrantConflictError(
                    f"Qdrant conflict: HTTP 409 on {method} {path}"
                ) from exc
            if code in (400, 422):
                raise QdrantCollectionMismatchError(
                    f"Qdrant request mismatch: HTTP {code} on {method} {path}"
                ) from exc
            if code in (408, 429, 500, 502, 503, 504):
                raise QdrantWriteUnknownError(
                    f"Qdrant transient/unknown HTTP {code} on {method} {path}"
                ) from exc
            raise QdrantStoreError(f"Qdrant non-retryable HTTP {code} on {method} {path}") from exc
        except (
            urllib_error.URLError,
            http.client.HTTPException,
            TimeoutError,
            json.JSONDecodeError,
            UnicodeDecodeError,
            OSError,
        ) as exc:
            raise QdrantWriteUnknownError(f"Qdrant transport error on {method} {path}") from exc

    def ensure_collection_verified(self, *, create_if_missing: bool = True) -> None:
        """建立（若允許）並讀回確認 collection 維度、距離與向量格式設定完全相符。"""
        col = self.config.collection_name
        is_hybrid = self.config.profile_version == "hybrid_v1"
        try:
            info = self._request("GET", f"/collections/{col}")
        except QdrantCollectionNotFoundError:
            if not create_if_missing:
                raise
            create_body: dict[str, Any]
            if is_hybrid:
                create_body = {
                    "vectors": {"dense": {"size": self.config.dimensions, "distance": self.config.distance}},
                    "sparse_vectors": {"sparse": {}},
                }
            else:
                create_body = {"vectors": {"size": self.config.dimensions, "distance": self.config.distance}}
            try:
                self._request("PUT", f"/collections/{col}", create_body)
            except QdrantConflictError:
                pass
            info = self._request("GET", f"/collections/{col}")

        if info.get("status") != "ok":
            raise QdrantWriteUnknownError(f"unexpected Qdrant collection info status: {info.get('status')!r}")

        result = info.get("result")
        if not isinstance(result, dict):
            raise QdrantWriteUnknownError(
                f"unexpected Qdrant collection info result type: {type(result).__name__}"
            )
        config_obj = result.get("config")
        params_obj = config_obj.get("params") if isinstance(config_obj, dict) else None
        if not isinstance(config_obj, dict) or not isinstance(params_obj, dict):
            raise QdrantWriteUnknownError("malformed Qdrant collection info config/params structure")
        vectors_cfg = params_obj.get("vectors")
        sparse_cfg = params_obj.get("sparse_vectors")
        if is_hybrid:
            dense_cfg = vectors_cfg.get("dense") if isinstance(vectors_cfg, dict) else None
            if (
                not isinstance(dense_cfg, dict)
                or dense_cfg.get("size") != self.config.dimensions
                or dense_cfg.get("distance") != self.config.distance
                or not isinstance(sparse_cfg, dict)
                or "sparse" not in sparse_cfg
                or not isinstance(sparse_cfg.get("sparse"), dict)
            ):
                raise QdrantCollectionMismatchError(
                    f"hybrid collection {col} config mismatch: vectors={vectors_cfg!r}, sparse={sparse_cfg!r}"
                )
        else:
            if (
                not isinstance(vectors_cfg, dict)
                or vectors_cfg.get("size") != self.config.dimensions
                or vectors_cfg.get("distance") != self.config.distance
                or sparse_cfg is not None
            ):
                raise QdrantCollectionMismatchError(
                    f"collection {col} config mismatch: got {vectors_cfg!r}"
                )

    def upsert_manifest_batch(self, manifest: Manifest, batch_start: int, batch_end: int) -> None:
        """將凍結 manifest 指定批次寫入 Qdrant；僅限傳送 float32 向量與無原文 payload。"""
        if batch_start < 0 or batch_end < batch_start:
            raise ValueError("invalid batch range")
        if manifest.tenant_id != self.config.tenant_id or manifest.model_spec_hash != self.config.model_spec_hash:
            raise QdrantCollectionMismatchError("manifest tenant/model does not match collection config")
        if manifest.dimensions != self.config.dimensions or manifest.profile_version != self.config.profile_version:
            raise QdrantCollectionMismatchError("manifest dimensions or profile_version mismatch")
        selected = [c for c in manifest.chunks if batch_start <= c.index <= batch_end]
        if len(selected) != (batch_end - batch_start + 1):
            raise ValueError("incomplete manifest chunks for batch")
        is_hybrid = self.config.profile_version == "hybrid_v1"
        points = []
        for chunk in selected:
            vec_payload: Any
            if is_hybrid:
                if chunk.sparse_indices is None or chunk.sparse_values_bytes is None:
                    raise ValueError("hybrid_v1 chunk missing sparse vector")
                vec_payload = {
                    "dense": _float32_list_from_bytes(chunk.vector_bytes),
                    "sparse": {
                        "indices": list(chunk.sparse_indices),
                        "values": _float32_list_from_bytes(chunk.sparse_values_bytes),
                    },
                }
            else:
                vec_payload = _float32_list_from_bytes(chunk.vector_bytes)
            points.append(
                {
                    "id": str(chunk.point_id),
                    "vector": vec_payload,
                    "payload": expected_point_payload(manifest, chunk),
                }
            )
        res = self._request(
            "PUT",
            f"/collections/{self.config.collection_name}/points?wait=true",
            {"points": points},
        )
        result = res.get("result")
        if res.get("status") != "ok" or not isinstance(result, dict):
            raise QdrantWriteUnknownError(
                f"Qdrant upsert malformed response: status={res.get('status')!r}, result_type={type(result).__name__}"
            )
        status = result.get("status")
        if status not in ("completed", "acknowledged"):
            raise QdrantWriteUnknownError(f"Qdrant upsert unconfirmed status: {status!r}")

    def reconcile_manifest_batch(self, manifest: Manifest, batch_start: int, batch_end: int) -> QdrantReconcileResult:
        """依凍結 manifest 逐點讀回並核對 collection、point ID、完整 payload 與 float32 位元一致性。"""
        if batch_start < 0 or batch_end < batch_start:
            raise ValueError("invalid batch range")
        if (
            manifest.tenant_id != self.config.tenant_id
            or manifest.model_spec_hash != self.config.model_spec_hash
            or manifest.dimensions != self.config.dimensions
            or manifest.profile_version != self.config.profile_version
        ):
            return QdrantReconcileResult("mismatch", "collection_mismatch", None, None)
        selected = [c for c in manifest.chunks if batch_start <= c.index <= batch_end]
        if len(selected) != (batch_end - batch_start + 1):
            raise ValueError("incomplete manifest chunks for batch")

        try:
            self.ensure_collection_verified(create_if_missing=False)
        except QdrantCollectionMismatchError:
            return QdrantReconcileResult("mismatch", "collection_mismatch", None, None)
        except QdrantWriteUnknownError:
            return QdrantReconcileResult("unknown", "read_failed", None, None)

        expected_ids = [str(c.point_id) for c in selected]
        expected_set = set(expected_ids)
        try:
            resp = self._request(
                "POST",
                f"/collections/{self.config.collection_name}/points",
                {"ids": expected_ids, "with_payload": True, "with_vector": True},
            )
        except QdrantCollectionMismatchError:
            return QdrantReconcileResult("mismatch", "collection_mismatch", None, None)
        except QdrantWriteUnknownError:
            return QdrantReconcileResult("unknown", "read_failed", None, None)

        if resp.get("status") != "ok":
            return QdrantReconcileResult("unknown", "read_failed", None, None)
        returned = resp.get("result")
        if not isinstance(returned, list):
            return QdrantReconcileResult("unknown", "read_failed", None, None)

        by_id: dict[str, dict[str, Any]] = {}
        for item in returned:
            if not isinstance(item, dict) or not isinstance(item.get("id"), str):
                return QdrantReconcileResult("unknown", "read_failed", None, None)
            pid = item["id"]
            if pid in by_id or pid not in expected_set:
                return QdrantReconcileResult("mismatch", "extra_points", len(by_id), None)
            by_id[pid] = item

        present_count = sum(1 for pid in expected_ids if pid in by_id)

        is_hybrid = self.config.profile_version == "hybrid_v1"
        # 必須先驗證所有已存在的點位（payload 與 float32 雙向量）完全一致；
        # 若同時存在缺點與既有點不一致，必須回傳 mismatch，絕不可誤判為 missing_points 而重送覆寫。
        hasher = hashlib.sha256()
        for chunk in selected:
            pid = str(chunk.point_id)
            if pid not in by_id:
                continue
            point = by_id[pid]
            if not _strict_json_equal(point.get("payload"), expected_point_payload(manifest, chunk)):
                return QdrantReconcileResult("mismatch", "point_mismatch", present_count, None)
            vec = point.get("vector")
            if is_hybrid:
                if (
                    not isinstance(vec, dict)
                    or set(vec.keys()) != {"dense", "sparse"}
                    or chunk.sparse_indices is None
                    or chunk.sparse_values_bytes is None
                ):
                    return QdrantReconcileResult("mismatch", "point_mismatch", present_count, None)
                dense_vec = vec["dense"]
                sparse_vec = vec["sparse"]
                if (
                    not isinstance(dense_vec, list)
                    or len(dense_vec) != manifest.dimensions
                    or not isinstance(sparse_vec, dict)
                    or set(sparse_vec.keys()) != {"indices", "values"}
                ):
                    return QdrantReconcileResult("mismatch", "point_mismatch", present_count, None)
                sp_idx = sparse_vec["indices"]
                sp_val = sparse_vec["values"]
                if (
                    not isinstance(sp_idx, list)
                    or not isinstance(sp_val, list)
                    or any(type(x) is not int for x in sp_idx)
                    or sp_idx != list(chunk.sparse_indices)
                    or len(sp_val) != len(sp_idx)
                ):
                    return QdrantReconcileResult("mismatch", "point_mismatch", present_count, None)
                try:
                    actual_bytes = _float32_bytes_from_floats(dense_vec)
                    actual_sp_bytes = _float32_bytes_from_floats(sp_val)
                except (ValueError, OverflowError, struct.error):
                    return QdrantReconcileResult("mismatch", "point_mismatch", present_count, None)
                if actual_bytes != chunk.vector_bytes or actual_sp_bytes != chunk.sparse_values_bytes:
                    return QdrantReconcileResult("mismatch", "point_mismatch", present_count, None)
                hasher.update(pid.encode("ascii"))
                hasher.update(actual_bytes)
                hasher.update(json.dumps(sp_idx, separators=(",", ":")).encode("ascii"))
                hasher.update(actual_sp_bytes)
            else:
                if not isinstance(vec, list) or len(vec) != manifest.dimensions:
                    return QdrantReconcileResult("mismatch", "point_mismatch", present_count, None)
                try:
                    actual_bytes = _float32_bytes_from_floats(vec)
                except (ValueError, OverflowError, struct.error):
                    return QdrantReconcileResult("mismatch", "point_mismatch", present_count, None)
                if actual_bytes != chunk.vector_bytes:
                    return QdrantReconcileResult("mismatch", "point_mismatch", present_count, None)
                hasher.update(pid.encode("ascii"))
                hasher.update(actual_bytes)

        if present_count < len(expected_ids):
            return QdrantReconcileResult("unknown", "missing_points", present_count, None)

        return QdrantReconcileResult(
            next_state="reconciled",
            readback_outcome="matched",
            verified_point_count=len(expected_ids),
            verification_hash=hasher.hexdigest(),
        )

    def query_hybrid(
        self,
        *,
        dense_vector: Sequence[float],
        sparse_indices: Sequence[int],
        sparse_values: Sequence[float],
        qdrant_filter: Mapping[str, Any],
        limit: int,
        candidate_limit: int,
    ) -> list[dict[str, Any]]:
        """執行 Qdrant 1.13.6 同集合過濾 prefetch + RRF 混合查詢（無有效 sparse token 時走已定義 dense 候選）。"""
        import math

        if self.config.profile_version != "hybrid_v1":
            raise QdrantCollectionMismatchError("query_hybrid requires hybrid_v1 collection config")
        if len(dense_vector) != self.config.dimensions or len(sparse_indices) != len(sparse_values):
            raise ValueError("invalid query vector dimensions")
        body: dict[str, Any]
        if sparse_indices:
            body = {
                "prefetch": [
                    {
                        "query": list(dense_vector),
                        "using": "dense",
                        "filter": dict(qdrant_filter),
                        "limit": candidate_limit,
                    },
                    {
                        "query": {"indices": list(sparse_indices), "values": list(sparse_values)},
                        "using": "sparse",
                        "filter": dict(qdrant_filter),
                        "limit": candidate_limit,
                    },
                ],
                "query": {"fusion": "rrf"},
                "limit": limit,
                "with_payload": True,
                "with_vector": False,
            }
        else:
            body = {
                "query": list(dense_vector),
                "using": "dense",
                "filter": dict(qdrant_filter),
                "limit": limit,
                "with_payload": True,
                "with_vector": False,
            }
        resp = self._request("POST", f"/collections/{self.config.collection_name}/points/query", body)
        result = resp.get("result")
        points = result.get("points") if isinstance(result, dict) else None
        if resp.get("status") != "ok" or not isinstance(points, list):
            raise QdrantWriteUnknownError("malformed Qdrant hybrid query response")
        validated: list[dict[str, Any]] = []
        for item in points:
            if not isinstance(item, dict) or not isinstance(item.get("id"), str):
                raise QdrantWriteUnknownError("malformed Qdrant query hit id")
            score = item.get("score")
            if isinstance(score, bool) or not isinstance(score, (int, float)) or not math.isfinite(float(score)):
                raise QdrantWriteUnknownError("malformed Qdrant query hit score")
            payload = item.get("payload")
            if not isinstance(payload, dict):
                raise QdrantWriteUnknownError("malformed Qdrant query hit payload")
            validated.append({"id": item["id"], "score": float(score), "payload": payload})
        return validated
