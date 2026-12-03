"""M2-04-B 單元測試、Qdrant 雙向量協議與 Search API 契約測試（B1/B2/B3/B4 邏輯邊界）。"""

from datetime import datetime, timezone
import json
import math
import struct
from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import UUID, uuid4

from fastapi.testclient import TestClient
import pytest

from src.auth import Principal, get_current_user, get_db
from src.document_uploads import KnowledgeContextChanged
from src.embedding_provider import (
    FakeEmbeddingProvider,
    HybridEmbedding,
    ModelSpec,
    SparseVector,
    validate_sparse_vector,
)
from src.knowledge_auth import AuthorizedChunk, AuthorizedPublication
from src.knowledge_search import (
    KnowledgeDependencyUnavailable,
    get_qdrant_search_store_factory,
    get_query_embedder,
)
from src.main import app
from src.qdrant_vector_store import (
    QdrantCollectionConfig,
    QdrantVectorStore,
    QdrantWriteUnknownError,
    expected_point_payload,
)
from src.tenant_context import TenantContext, get_tenant_context
from src.vector_manifest import (
    Chunk,
    PersistedChunk,
    build_manifest,
    encode_sparse_vector,
    rebuild_manifest_from_persisted,
)

DENSE_V1_HASH = "416983be0c46060c5ef1831578ca758911ecc5ee262f79fc46c5326fc8d9c137"
HYBRID_V1_HASH = "8907de79dd1c0c60e7593f3cd6b628f43cd4318ffe535136f89a81d34096725d"


def _hybrid_spec(provider: str = "onnx-local") -> ModelSpec:
    return ModelSpec(
        provider=provider,
        model="BAAI/bge-m3",
        revision="5617a9f61b028005a4858fdac845db406aefb181",
        dimensions=1024 if provider == "onnx-local" else 8,
        profile_version="hybrid_v1",
        vocab_size=250002,
    )


def test_b1_model_spec_preserves_dense_v1_and_isolates_hybrid_v1():
    dense = ModelSpec(
        provider="onnx-local",
        model="BAAI/bge-m3",
        revision="5617a9f61b028005a4858fdac845db406aefb181",
        dimensions=1024,
    )
    assert dense.spec_hash == DENSE_V1_HASH

    hybrid = _hybrid_spec("onnx-local")
    assert hybrid.spec_hash == HYBRID_V1_HASH
    assert hybrid.spec_hash != dense.spec_hash


def test_b1_sparse_validation_and_manifest_roundtrip_including_empty():
    spec = _hybrid_spec("fake")
    provider = FakeEmbeddingProvider(spec)
    emb = provider.embed_hybrid(["測試合成文字"])[0]
    assert len(emb.dense) == spec.dimensions
    validate_sparse_vector(emb.sparse, vocab_size=250002)

    # 非法稀疏向量皆須拒絕
    with pytest.raises(ValueError):
        encode_sparse_vector([10, 10], [0.5, 0.5], vocab_size=250002)  # 重複
    with pytest.raises(ValueError):
        encode_sparse_vector([20, 10], [0.5, 0.5], vocab_size=250002)  # 未排序
    with pytest.raises(ValueError):
        encode_sparse_vector([250002], [0.5], vocab_size=250002)  # 超出詞彙
    with pytest.raises(ValueError):
        encode_sparse_vector([10], [math.nan], vocab_size=250002)  # 非有限
    with pytest.raises(ValueError):
        encode_sparse_vector([10], [0.0], vocab_size=250002)  # 非正數
    with pytest.raises(ValueError):
        encode_sparse_vector([True], [0.5], vocab_size=250002)  # bool 索引

    # 合法空 sparse 與非空 sparse 皆可建置與重建，缺省 None 必拒
    bid = uuid4()
    ch_hash = "a" * 64
    src_hash = "b" * 64
    tid, did, vid, gen = str(uuid4()), str(uuid4()), str(uuid4()), str(uuid4())
    with pytest.raises(ValueError):
        build_manifest(
            bid,
            tenant_id=tid,
            document_id=did,
            version_id=vid,
            storage_generation=gen,
            model_spec=spec,
            source_completion_hash=src_hash,
            parser_version="pdf-v1",
            chunker_version="chunk-v1",
            expected_indices=[0],
            chunks=[Chunk(0, 1, 1, ch_hash, emb.dense)],  # 缺少 sparse
        )

    m = build_manifest(
        bid,
        tenant_id=tid,
        document_id=did,
        version_id=vid,
        storage_generation=gen,
        model_spec=spec,
        source_completion_hash=src_hash,
        parser_version="pdf-v1",
        chunker_version="chunk-v1",
        expected_indices=[0, 1],
        chunks=[
            Chunk(0, 1, 1, ch_hash, emb.dense, emb.sparse.indices, emb.sparse.values),
            Chunk(1, 2, 2, ch_hash, emb.dense, (), ()),  # 合法空 sparse
        ],
    )
    rebuilt = rebuild_manifest_from_persisted(
        bid,
        tenant_id=tid,
        document_id=did,
        version_id=vid,
        storage_generation=gen,
        model_spec=spec,
        source_completion_hash=src_hash,
        parser_version="pdf-v1",
        chunker_version="chunk-v1",
        expected_point_count=2,
        expected_manifest_hash=m.manifest_hash,
        chunks=[
            PersistedChunk(
                c.index,
                c.page_start,
                c.page_end,
                c.content_hash,
                c.point_id,
                c.vector_bytes,
                c.sparse_indices,
                c.sparse_values_bytes,
            )
            for c in m.chunks
        ],
    )
    assert rebuilt.manifest_hash == m.manifest_hash


def test_b2_qdrant_reconcile_distinguishes_empty_sparse_from_missing_and_mismatch():
    spec = _hybrid_spec("fake")
    provider = FakeEmbeddingProvider(spec)
    emb = provider.embed_hybrid(["測試對帳"])[0]
    bid = uuid4()
    tid = str(uuid4())
    m = build_manifest(
        bid,
        tenant_id=tid,
        document_id=str(uuid4()),
        version_id=str(uuid4()),
        storage_generation=str(uuid4()),
        model_spec=spec,
        source_completion_hash="c" * 64,
        parser_version="pdf-v1",
        chunker_version="chunk-v1",
        expected_indices=[0],
        chunks=[Chunk(0, 1, 1, "d" * 64, emb.dense, (), ())],
    )
    c0 = m.chunks[0]
    cfg = QdrantCollectionConfig(
        collection_name=f"vec_{tid.replace('-', '')}_{spec.spec_hash[:12]}",
        tenant_id=tid,
        model_spec_hash=spec.spec_hash,
        dimensions=spec.dimensions,
        profile_version="hybrid_v1",
    )
    store = QdrantVectorStore(base_url="http://qdrant.invalid:6333", api_token="tok", config=cfg)

    def _mock_info_and_points(points_result):
        def _req(method, path, body=None):
            if method == "GET":
                return {
                    "status": "ok",
                    "result": {
                        "config": {
                            "params": {
                                "vectors": {"dense": {"size": spec.dimensions, "distance": "Dot"}},
                                "sparse_vectors": {"sparse": {}},
                            }
                        }
                    },
                }
            return {"status": "ok", "result": points_result}

        store._request = _req  # type: ignore[method-assign]

    dense_list = [struct.unpack("<f", c0.vector_bytes[i * 4 : (i + 1) * 4])[0] for i in range(spec.dimensions)]
    # 1. 合法空 sparse 讀回一致
    _mock_info_and_points(
        [
            {
                "id": str(c0.point_id),
                "payload": expected_point_payload(m, c0),
                "vector": {"dense": dense_list, "sparse": {"indices": [], "values": []}},
            }
        ]
    )
    ok_res = store.reconcile_manifest_batch(m, 0, 0)
    assert ok_res.next_state == "reconciled"
    assert ok_res.verification_hash is not None

    # 2. 缺少 sparse 鍵不可當作合法空值 -> point_mismatch
    _mock_info_and_points(
        [
            {
                "id": str(c0.point_id),
                "payload": expected_point_payload(m, c0),
                "vector": {"dense": dense_list},
            }
        ]
    )
    missing_sp = store.reconcile_manifest_batch(m, 0, 0)
    assert missing_sp.next_state == "mismatch"
    assert missing_sp.readback_outcome == "point_mismatch"

    # 3. 溢位浮點值 -> point_mismatch（不得拋未捕獲 OverflowError）
    bad_dense = list(dense_list)
    bad_dense[0] = 1e40
    _mock_info_and_points(
        [
            {
                "id": str(c0.point_id),
                "payload": expected_point_payload(m, c0),
                "vector": {"dense": bad_dense, "sparse": {"indices": [], "values": []}},
            }
        ]
    )
    ovf_res = store.reconcile_manifest_batch(m, 0, 0)
    assert ovf_res.next_state == "mismatch"
    assert ovf_res.readback_outcome == "point_mismatch"


def test_b3_b4_search_api_openapi_and_security_contract(monkeypatch):
    monkeypatch.setattr("src.auth.settings.jwt_signing_key", "synthetic-unit-test-jwt-signing-key-only")
    client = TestClient(app)
    schema = client.get("/openapi.json").json()
    assert "/api/v1/knowledge/search" in schema["paths"]

    # 未登入回 401
    unauth = client.post("/api/v1/knowledge/search", json={"query": "缺貨處理"})
    assert unauth.status_code == 401

    tenant_id = uuid4()
    user_id = uuid4()
    session_id = uuid4()

    class _FakeEmbedder:
        def __init__(self, *, token_count: int = 5, fail: bool = False, empty_sparse: bool = False):
            self._tc = token_count
            self._fail = fail
            self._empty_sparse = empty_sparse

        def count_tokens(self, query: str) -> int:
            if self._fail:
                raise KnowledgeDependencyUnavailable("down")
            return self._tc

        def embed_query(self, query: str, *, expected_model_spec_hash: str) -> HybridEmbedding:
            if self._fail:
                raise KnowledgeDependencyUnavailable("down")
            sp = SparseVector((), ()) if self._empty_sparse else SparseVector((10,), (0.5,))
            return HybridEmbedding(dense=[0.1] * 1024, sparse=sp)

    app.dependency_overrides[get_current_user] = lambda: Principal(user_id=user_id, session_id=session_id, email="u@example.invalid")
    app.dependency_overrides[get_tenant_context] = lambda: TenantContext(tenant_id=tenant_id, user_id=user_id, name="T1", role="viewer")
    app.dependency_overrides[get_db] = lambda: MagicMock()
    try:
        # 1. 即使無已發布文件，超長 token 仍必回 422
        app.dependency_overrides[get_query_embedder] = lambda: _FakeEmbedder(token_count=513)
        r422 = client.post("/api/v1/knowledge/search", json={"query": "過長測試", "top_k": 5})
        assert r422.status_code == 422

        # 2. extra 欄位與非 int top_k 回 422
        app.dependency_overrides[get_query_embedder] = lambda: _FakeEmbedder(token_count=5)
        assert client.post("/api/v1/knowledge/search", json={"query": "ok", "model": "evil"}).status_code == 422
        assert client.post("/api/v1/knowledge/search", json={"query": "ok", "top_k": True}).status_code == 422

        # 3. 即使無已發布文件，Embedder 不可用必回 503
        app.dependency_overrides[get_query_embedder] = lambda: _FakeEmbedder(fail=True)
        assert client.post("/api/v1/knowledge/search", json={"query": "ok"}).status_code == 503

        # 4. 空授權清單直接回 200 items: [] 且不呼叫 Qdrant
        app.dependency_overrides[get_query_embedder] = lambda: _FakeEmbedder(token_count=3)
        monkeypatch.setattr("src.knowledge_search.list_authorized_publications", lambda db, t, u, s: [])
        r_empty = client.post("/api/v1/knowledge/search", json={"query": "ok"})
        assert r_empty.status_code == 200
        assert r_empty.json()["items"] == []

        # 5. Qdrant 回傳未授權清單外點位 -> fail-closed 503
        doc_id, ver_id, bld_id, pid = uuid4(), uuid4(), uuid4(), uuid4()
        pub = AuthorizedPublication(doc_id, ver_id, 1, bld_id, 1, HYBRID_V1_HASH)
        monkeypatch.setattr("src.knowledge_search.list_authorized_publications", lambda db, t, u, s: [pub])

        fake_store = MagicMock()
        fake_store.query_hybrid.return_value = [
            {
                "id": str(pid),
                "score": 0.9,
                "payload": {
                    "tenant_id": str(tenant_id),
                    "document_id": str(uuid4()),  # 偽造未授權文件
                    "version_id": str(ver_id),
                    "build_id": str(bld_id),
                    "chunk_index": 0,
                },
            }
        ]
        app.dependency_overrides[get_qdrant_search_store_factory] = lambda: (lambda t, mh: fake_store)
        assert client.post("/api/v1/knowledge/search", json={"query": "ok"}).status_code == 503

        # 6. Qdrant 依賴異常 -> 503
        fake_store.query_hybrid.side_effect = QdrantWriteUnknownError("timeout")
        assert client.post("/api/v1/knowledge/search", json={"query": "ok"}).status_code == 503

        # 7. 回應放行前 strict_all=True 遇撤權 -> 409 KNOWLEDGE_CONTEXT_CHANGED
        fake_store.query_hybrid.side_effect = None
        fake_store.query_hybrid.return_value = [
            {
                "id": str(pid),
                "score": 0.85,
                "payload": {
                    "tenant_id": str(tenant_id),
                    "document_id": str(doc_id),
                    "version_id": str(ver_id),
                    "build_id": str(bld_id),
                    "chunk_index": 0,
                },
            }
        ]
        chunk_row = AuthorizedChunk(doc_id, ver_id, 1, bld_id, 1, 0, 1, 1, "PG 權威條文", "e" * 64, pid)

        def _verify(db, t, u, s, refs, *, strict_all=False):
            if strict_all:
                raise KnowledgeContextChanged("revoked")
            return [chunk_row]

        monkeypatch.setattr("src.knowledge_search.verify_query_chunks", _verify)
        r409 = client.post("/api/v1/knowledge/search", json={"query": "ok"})
        assert r409.status_code == 409
        assert r409.json()["error"]["code"] == "KNOWLEDGE_CONTEXT_CHANGED"
        assert "PG 權威條文" not in r409.text

        # 8. 空 sparse query token 走 Dense 候選且最終重驗通過 -> 200
        app.dependency_overrides[get_query_embedder] = lambda: _FakeEmbedder(token_count=3, empty_sparse=True)
        monkeypatch.setattr("src.knowledge_search.verify_query_chunks", lambda db, t, u, s, refs, *, strict_all=False: [chunk_row])
        r200 = client.post("/api/v1/knowledge/search", json={"query": "ok"})
        assert r200.status_code == 200
        assert r200.json()["items"][0]["excerpt"] == "PG 權威條文"

        # 9. 跨 model 群組同 (version_id, chunk_index) 去重必須保留最高分（P1-1）
        pub_a = AuthorizedPublication(doc_id, ver_id, 1, bld_id, 1, HYBRID_V1_HASH)
        bld_b = uuid4()
        pub_b = AuthorizedPublication(doc_id, ver_id, 1, bld_b, 1, "e" * 64)
        monkeypatch.setattr("src.knowledge_search.list_authorized_publications", lambda db, t, u, s: [pub_a, pub_b])

        class _MultiStore:
            def __init__(self, score, bid):
                self._score = score
                self._bid = bid

            def query_hybrid(self, **kwargs):
                return [
                    {
                        "id": str(pid),
                        "score": self._score,
                        "payload": {
                            "tenant_id": str(tenant_id),
                            "document_id": str(doc_id),
                            "version_id": str(ver_id),
                            "build_id": str(self._bid),
                            "chunk_index": 0,
                        },
                    }
                ]

        app.dependency_overrides[get_qdrant_search_store_factory] = lambda: (
            lambda t, mh: _MultiStore(0.95, bld_id) if mh == HYBRID_V1_HASH else _MultiStore(0.25, bld_b)
        )
        r_dedupe = client.post("/api/v1/knowledge/search", json={"query": "ok"})
        assert r_dedupe.status_code == 200
        assert r_dedupe.json()["items"][0]["score"] == 0.95

        # 10. LocalOnnxQueryEmbedder 推論期非 ValueError 異常必轉 503（P2-1）
        from src.knowledge_search import LocalOnnxQueryEmbedder
        from pathlib import Path

        real_emb = LocalOnnxQueryEmbedder(model_dir=Path("/nonexistent"), manifest_path=Path("/nonexistent"))

        class _BrokenProvider:
            spec = _hybrid_spec("onnx-local")

            def count_tokens(self, q):
                raise RuntimeError("onnx crash")

            def embed_hybrid(self, qs):
                raise RuntimeError("onnx crash")

        real_emb._provider = _BrokenProvider()  # type: ignore[assignment]
        app.dependency_overrides[get_query_embedder] = lambda: real_emb
        assert client.post("/api/v1/knowledge/search", json={"query": "ok"}).status_code == 503
    finally:
        app.dependency_overrides.clear()
