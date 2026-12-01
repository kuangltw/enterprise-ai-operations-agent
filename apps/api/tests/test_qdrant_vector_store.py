"""Qdrant 向量寫入與全量讀回對帳單元測試。"""
import struct
from uuid import uuid4

import pytest

from src.embedding_provider import FakeEmbeddingProvider, ModelSpec
from src.qdrant_vector_store import (
    QdrantCollectionConfig,
    QdrantCollectionMismatchError,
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
            return {"result": {"config": {"params": {"vectors": {"size": 4, "distance": "Dot"}}}}}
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
        lambda m, p, b=None: {"result": {"config": {"params": {"vectors": {"size": 4, "distance": "Cosine"}}}}},
    )
    with pytest.raises(QdrantCollectionMismatchError):
        store.ensure_collection_verified(create_if_missing=False)
    cm = store.reconcile_manifest_batch(manifest, 0, 1)
    assert cm.next_state == "mismatch" and cm.readback_outcome == "collection_mismatch"


def test_upsert_timeout_raises_unknown(monkeypatch):
    manifest = _sample_manifest()
    cfg = QdrantCollectionConfig("t_col", manifest.tenant_id, manifest.model_spec_hash, 4)
    store = QdrantVectorStore(base_url="http://qdrant.local:6333", api_token="tok", config=cfg)
    monkeypatch.setattr(store, "_request", lambda *a, **kw: (_ for _ in ()).throw(QdrantWriteUnknownError("timeout")))
    with pytest.raises(QdrantWriteUnknownError):
        store.upsert_manifest_batch(manifest, 0, 1)
