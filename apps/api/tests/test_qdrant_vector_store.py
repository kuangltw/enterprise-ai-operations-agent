"""Qdrant 向量寫入與全量讀回對帳單元測試。"""
import json
import struct
from uuid import uuid4

import pytest

from src.embedding_provider import FakeEmbeddingProvider, ModelSpec
from src.qdrant_vector_store import (
    QdrantAuthorizationError,
    QdrantCollectionConfig,
    QdrantCollectionMismatchError,
    QdrantCollectionNotFoundError,
    QdrantStoreError,
    QdrantVectorStore,
    QdrantWriteUnknownError,
    expected_point_payload,
)
from src.vector_manifest import Chunk, build_manifest


def _sample_manifest():
    spec = ModelSpec(provider="fake", model="bge-m3-fake", revision="rev-1", dimensions=4)
    provider = FakeEmbeddingProvider(spec)
    vecs = provider.embed(["段落零", "段落一"])
    chunks = [
        Chunk(0, 1, 1, "0" * 64, vecs[0]),
        Chunk(1, 2, 2, "1" * 64, vecs[1]),
    ]
    return build_manifest(
        uuid4(),
        tenant_id=str(uuid4()),
        document_id=str(uuid4()),
        version_id=str(uuid4()),
        storage_generation=str(uuid4()),
        model_spec=spec,
        source_completion_hash="a" * 64,
        parser_version="pypdf-1",
        chunker_version="chunker-1",
        expected_indices=[0, 1],
        chunks=chunks,
    )


def test_reconcile_detects_missing_mismatch_and_exact_match(monkeypatch):
    manifest = _sample_manifest()
    cfg = QdrantCollectionConfig(
        collection_name="t_col",
        tenant_id=manifest.tenant_id,
        model_spec_hash=manifest.model_spec_hash,
        dimensions=4,
        distance="Dot",
    )
    store = QdrantVectorStore(base_url="http://qdrant.local:6333", api_token="tok", config=cfg)

    stored = {}

    def fake_req(method, path, body=None):
        if method == "GET" and path == "/collections/t_col":
            return {"status": "ok", "result": {"config": {"params": {"vectors": {"size": 4, "distance": "Dot"}}}}}
        if method == "PUT" and "/points" in path:
            for p in body["points"]:
                stored[p["id"]] = p
            return {"status": "ok", "result": {"status": "completed"}}
        if method == "POST" and path == "/collections/t_col/points":
            return {"status": "ok", "result": [stored[pid] for pid in body["ids"] if pid in stored]}
        raise AssertionError((method, path))

    monkeypatch.setattr(store, "_request", fake_req)
    store.ensure_collection_verified(create_if_missing=False)
    store.upsert_manifest_batch(manifest, 0, 1)

    ok = store.reconcile_manifest_batch(manifest, 0, 1)
    assert ok.next_state == "reconciled" and ok.readback_outcome == "matched" and ok.verified_point_count == 2
    assert ok.verification_hash is not None

    # 缺點 -> unknown(missing_points)
    first_pid = str(manifest.chunks[0].point_id)
    saved = stored.pop(first_pid)
    miss = store.reconcile_manifest_batch(manifest, 0, 1)
    assert miss.next_state == "unknown" and miss.readback_outcome == "missing_points" and miss.verified_point_count == 1
    stored[first_pid] = saved

    # payload 竄改 -> mismatch(point_mismatch)
    stored[first_pid] = {**saved, "payload": {**expected_point_payload(manifest, manifest.chunks[0]), "chunk_index": 99}}
    bad = store.reconcile_manifest_batch(manifest, 0, 1)
    assert bad.next_state == "mismatch" and bad.readback_outcome == "point_mismatch"

    # collection 設定錯配 -> QdrantCollectionMismatchError / mismatch
    monkeypatch.setattr(
        store,
        "_request",
        lambda m, p, b=None: {"status": "ok", "result": {"config": {"params": {"vectors": {"size": 4, "distance": "Cosine"}}}}},
    )
    with pytest.raises(QdrantCollectionMismatchError):
        store.ensure_collection_verified(create_if_missing=False)
    cm = store.reconcile_manifest_batch(manifest, 0, 1)
    assert cm.next_state == "mismatch" and cm.readback_outcome == "collection_mismatch"


def test_reconcile_mixed_missing_and_payload_or_vector_mismatch(monkeypatch):
    """混合缺點與既有點 payload/向量不一致時，必須回傳 mismatch(point_mismatch)，絕不可回傳 missing_points。"""
    manifest = _sample_manifest()
    cfg = QdrantCollectionConfig("t_col", manifest.tenant_id, manifest.model_spec_hash, 4)
    store = QdrantVectorStore(base_url="http://qdrant.local:6333", api_token="tok", config=cfg)

    stored = {}

    def fake_req(method, path, body=None):
        if method == "GET" and path == "/collections/t_col":
            return {"status": "ok", "result": {"config": {"params": {"vectors": {"size": 4, "distance": "Dot"}}}}}
        if method == "POST" and path == "/collections/t_col/points":
            return {"status": "ok", "result": [stored[pid] for pid in body["ids"] if pid in stored]}
        raise AssertionError((method, path))

    monkeypatch.setattr(store, "_request", fake_req)

    c0, c1 = manifest.chunks[0], manifest.chunks[1]
    p0_id = str(c0.point_id)
    valid_vec0 = [struct.unpack("<f", c0.vector_bytes[i * 4 : (i + 1) * 4])[0] for i in range(4)]

    # 1. c1 缺點 + c0 payload 不一致 (含 bool vs int 型別差異) -> mismatch
    stored[p0_id] = {
        "id": p0_id,
        "vector": valid_vec0,
        "payload": {**expected_point_payload(manifest, c0), "chunk_index": True},
    }
    res_payload = store.reconcile_manifest_batch(manifest, 0, 1)
    assert res_payload.next_state == "mismatch"
    assert res_payload.readback_outcome == "point_mismatch"

    # 2. c1 缺點 + c0 向量不一致 -> mismatch
    bad_vec = list(valid_vec0)
    bad_vec[0] = -bad_vec[0] if bad_vec[0] != 0.0 else 1.0
    stored[p0_id] = {
        "id": p0_id,
        "vector": bad_vec,
        "payload": expected_point_payload(manifest, c0),
    }
    res_vec = store.reconcile_manifest_batch(manifest, 0, 1)
    assert res_vec.next_state == "mismatch"
    assert res_vec.readback_outcome == "point_mismatch"

    # 3. 僅有缺點（c0 完全一致，c1 缺點）-> unknown(missing_points)
    stored[p0_id] = {
        "id": p0_id,
        "vector": valid_vec0,
        "payload": expected_point_payload(manifest, c0),
    }
    res_miss = store.reconcile_manifest_batch(manifest, 0, 1)
    assert res_miss.next_state == "unknown"
    assert res_miss.readback_outcome == "missing_points"
    assert res_miss.verified_point_count == 1


def test_reconcile_detects_extra_or_duplicate_points(monkeypatch):
    """讀回出現預期外 point ID 或重複 point ID 時，必須回傳 mismatch(extra_points)，不可靜默忽略。"""
    manifest = _sample_manifest()
    cfg = QdrantCollectionConfig("t_col", manifest.tenant_id, manifest.model_spec_hash, 4)
    store = QdrantVectorStore(base_url="http://qdrant.local:6333", api_token="tok", config=cfg)

    c0, c1 = manifest.chunks[0], manifest.chunks[1]
    p0 = {
        "id": str(c0.point_id),
        "vector": [struct.unpack("<f", c0.vector_bytes[i * 4 : (i + 1) * 4])[0] for i in range(4)],
        "payload": expected_point_payload(manifest, c0),
    }
    p1 = {
        "id": str(c1.point_id),
        "vector": [struct.unpack("<f", c1.vector_bytes[i * 4 : (i + 1) * 4])[0] for i in range(4)],
        "payload": expected_point_payload(manifest, c1),
    }
    extra = {**p0, "id": str(uuid4())}

    def fake_req(method, path, body=None):
        if method == "GET":
            return {"status": "ok", "result": {"config": {"params": {"vectors": {"size": 4, "distance": "Dot"}}}}}
        return {"status": "ok", "result": [p0, p1, extra]}

    monkeypatch.setattr(store, "_request", fake_req)
    res = store.reconcile_manifest_batch(manifest, 0, 1)
    assert res.next_state == "mismatch"
    assert res.readback_outcome == "extra_points"


def test_upsert_timeout_raises_unknown(monkeypatch):
    manifest = _sample_manifest()
    cfg = QdrantCollectionConfig("t_col", manifest.tenant_id, manifest.model_spec_hash, 4)
    store = QdrantVectorStore(base_url="http://qdrant.local:6333", api_token="tok", config=cfg)
    monkeypatch.setattr(store, "_request", lambda *a, **kw: (_ for _ in ()).throw(QdrantWriteUnknownError("timeout")))
    with pytest.raises(QdrantWriteUnknownError):
        store.upsert_manifest_batch(manifest, 0, 1)


def test_http_error_classification_and_no_swallowing(monkeypatch):
    """驗證 Qdrant HTTP 錯誤精確分類，且 upsert / reconcile 絕不吞噬授權失效或組態錯配。"""
    import io
    from urllib import error as urllib_error
    from urllib import request as urllib_request

    manifest = _sample_manifest()
    cfg = QdrantCollectionConfig("t_col", manifest.tenant_id, manifest.model_spec_hash, 4)
    store = QdrantVectorStore(base_url="http://qdrant.local:6333", api_token="secret-token-should-not-leak", config=cfg)

    def _http_err(code: int):
        return urllib_error.HTTPError("http://qdrant.local:6333/test", code, "err", {}, io.BytesIO(b"{}"))

    # 1. 401/403 -> QdrantAuthorizationError (不為 QdrantWriteUnknownError / PermissionError)
    for code in (401, 403):
        monkeypatch.setattr(urllib_request, "urlopen", lambda req, timeout=10, c=code: (_ for _ in ()).throw(_http_err(c)))
        with pytest.raises(QdrantAuthorizationError) as ei:
            store.ensure_collection_verified(create_if_missing=True)
        assert not isinstance(ei.value, (QdrantWriteUnknownError, PermissionError))
        assert "secret-token-should-not-leak" not in str(ei.value)
        with pytest.raises(QdrantAuthorizationError):
            store.upsert_manifest_batch(manifest, 0, 1)
        with pytest.raises(QdrantAuthorizationError):
            store.reconcile_manifest_batch(manifest, 0, 1)

    # 2. 400/422 -> QdrantCollectionMismatchError (upsert 原樣拋出，reconcile 回傳 mismatch)
    for code in (400, 422):
        monkeypatch.setattr(urllib_request, "urlopen", lambda req, timeout=10, c=code: (_ for _ in ()).throw(_http_err(c)))
        with pytest.raises(QdrantCollectionMismatchError) as ei:
            store.upsert_manifest_batch(manifest, 0, 1)
        assert not isinstance(ei.value, QdrantWriteUnknownError)
        rec = store.reconcile_manifest_batch(manifest, 0, 1)
        assert rec.next_state == "mismatch" and rec.readback_outcome == "collection_mismatch"

    # 3. 404 -> QdrantCollectionNotFoundError (upsert 原樣拋出，reconcile 回傳 mismatch)
    monkeypatch.setattr(urllib_request, "urlopen", lambda req, timeout=10: (_ for _ in ()).throw(_http_err(404)))
    with pytest.raises(QdrantCollectionNotFoundError):
        store.upsert_manifest_batch(manifest, 0, 1)
    rec404 = store.reconcile_manifest_batch(manifest, 0, 1)
    assert rec404.next_state == "mismatch" and rec404.readback_outcome == "collection_mismatch"

    # 4. 408/429/500/502/503/504 -> QdrantWriteUnknownError
    for code in (408, 429, 500, 502, 503, 504):
        monkeypatch.setattr(urllib_request, "urlopen", lambda req, timeout=10, c=code: (_ for _ in ()).throw(_http_err(c)))
        with pytest.raises(QdrantWriteUnknownError):
            store.ensure_collection_verified(create_if_missing=False)
        with pytest.raises(QdrantWriteUnknownError):
            store.upsert_manifest_batch(manifest, 0, 1)

    # 5. 其他不可恢復 4xx (如 418) -> QdrantStoreError (非 QdrantWriteUnknownError)
    monkeypatch.setattr(urllib_request, "urlopen", lambda req, timeout=10: (_ for _ in ()).throw(_http_err(418)))
    with pytest.raises(QdrantStoreError) as ei418:
        store.upsert_manifest_batch(manifest, 0, 1)
    assert not isinstance(ei418.value, QdrantWriteUnknownError)
    with pytest.raises(QdrantStoreError) as ei418_rec:
        store.reconcile_manifest_batch(manifest, 0, 1)
    assert not isinstance(ei418_rec.value, QdrantWriteUnknownError)

    # 6. PUT /collections 遇 409 Conflict 時重新 GET 讀回驗證
    calls = []

    def _req_409(method, path, body=None):
        calls.append((method, path))
        if len(calls) == 1:
            raise QdrantCollectionNotFoundError("404")
        if method == "PUT":
            from src.qdrant_vector_store import QdrantConflictError
            raise QdrantConflictError("409")
        return {"status": "ok", "result": {"config": {"params": {"vectors": {"size": 4, "distance": "Dot"}}}}}

    monkeypatch.setattr(store, "_request", _req_409)
    store.ensure_collection_verified(create_if_missing=True)
    assert calls == [("GET", "/collections/t_col"), ("PUT", "/collections/t_col"), ("GET", "/collections/t_col")]


@pytest.mark.parametrize(
    "bad_body",
    [
        {"status": "ok", "result": None},
        {"status": "ok", "result": []},
        {"status": "ok", "result": "ok"},
        {"status": "ok"},
        {"status": "ok", "result": {"status": "failed"}},
    ],
)
def test_upsert_malformed_2xx_result_raises_write_unknown(monkeypatch, bad_body):
    """HTTP 2xx 但 result 為 null/陣列/字串/缺欄時，必須拋出 QdrantWriteUnknownError，絕不可拋出 AttributeError。"""
    import io
    from urllib import request as urllib_request

    manifest = _sample_manifest()
    cfg = QdrantCollectionConfig("t_col", manifest.tenant_id, manifest.model_spec_hash, 4)
    store = QdrantVectorStore(base_url="http://qdrant.local:6333", api_token="tok", config=cfg)

    class _FakeResp:
        def __init__(self, payload: bytes):
            self._bio = io.BytesIO(payload)
        def read(self):
            return self._bio.read()
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return False

    raw = json.dumps(bad_body).encode("utf-8")
    monkeypatch.setattr(urllib_request, "urlopen", lambda req, timeout=10: _FakeResp(raw))
    with pytest.raises(QdrantWriteUnknownError):
        store.upsert_manifest_batch(manifest, 0, 1)


@pytest.mark.parametrize(
    "bad_info",
    [
        {"status": "ok", "result": None},
        {"status": "ok", "result": []},
        {"status": "ok", "result": "bad"},
        {"status": "ok", "result": {"config": None}},
    ],
)
def test_ensure_collection_malformed_2xx_result_raises_write_unknown(monkeypatch, bad_info):
    """ensure_collection_verified 遇 2xx 結構異常時，必須拋出 QdrantWriteUnknownError 而非 AttributeError。"""
    manifest = _sample_manifest()
    cfg = QdrantCollectionConfig("t_col", manifest.tenant_id, manifest.model_spec_hash, 4)
    store = QdrantVectorStore(base_url="http://qdrant.local:6333", api_token="tok", config=cfg)
    monkeypatch.setattr(store, "_request", lambda *a, **kw: bad_info)
    with pytest.raises(QdrantWriteUnknownError):
        store.ensure_collection_verified(create_if_missing=False)
