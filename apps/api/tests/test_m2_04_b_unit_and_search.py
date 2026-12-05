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


def _pretend_api_is_separate_account(monkeypatch, *, broker_uid=None, api_euid=None):
    """單一帳號的測試環境下模擬「API 與 Broker 為不同 OS 帳號」。

    以目前 euid 作為可信 Broker UID（測試用 socket／目錄皆由本帳號擁有），
    並透過 `api_euid` 注入不同的 API 帳號，使帳號分離檢查可在無第二帳號時驗證。
    """
    import os

    from src import knowledge_search
    from src.qdrant_token_broker import validate_trusted_broker_endpoint as real_validate
    from src.settings import settings as app_settings

    uid = os.geteuid() if broker_uid is None else broker_uid
    fake_api = uid + 1 if api_euid is None else api_euid
    monkeypatch.setattr(app_settings, "qdrant_token_broker_uid", uid)
    monkeypatch.setattr(
        knowledge_search,
        "validate_trusted_broker_endpoint",
        lambda raw, trusted: real_validate(raw, trusted, api_euid=fake_api),
    )


def _bound_socket(tmp_path):
    """在 tmp_path 建立一個真實 UDS socket 檔（僅綁定，不需接受連線）。"""
    import os
    import socket

    os.chmod(tmp_path, 0o700)
    sock_path = tmp_path / "b.sock"
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.bind(str(sock_path))
    os.chmod(sock_path, 0o600)
    return s, sock_path


def _assert_deidentified(excinfo, *forbidden):
    text = str(excinfo.value)
    # `from None`：不保留 __cause__，且隱藏 __context__，避免原始例外內容外洩
    assert excinfo.value.__cause__ is None
    assert excinfo.value.__suppress_context__ or excinfo.value.__context__ is None
    for item in forbidden:
        assert str(item) not in text


def test_broker_uid_unset_or_invalid_fails_closed_with_503(monkeypatch, tmp_path):
    from src.knowledge_search import KnowledgeDependencyUnavailable, _fetch_readonly_qdrant_token
    from src.settings import settings as app_settings

    s, sock_path = _bound_socket(tmp_path)
    try:
        monkeypatch.setattr(app_settings, "qdrant_token_broker_socket", str(sock_path))
        for bad_uid in (None, 0, -1, 65534):
            monkeypatch.setattr(app_settings, "qdrant_token_broker_uid", bad_uid)
            with pytest.raises(KnowledgeDependencyUnavailable) as ei:
                _fetch_readonly_qdrant_token(uuid4(), HYBRID_V1_HASH, expected_collection="c")
            _assert_deidentified(ei, sock_path, bad_uid)
    finally:
        s.close()


@pytest.mark.parametrize("raw", ["", "   "])
def test_blank_broker_uid_from_env_loads_as_unset_and_search_fails_closed(monkeypatch, tmp_path, raw):
    """`.env.example` 的 `QDRANT_TOKEN_BROKER_UID=` 不得讓 API 設定載入崩潰；應視為未設定並回 503。"""
    from src.knowledge_search import KnowledgeDependencyUnavailable, _fetch_readonly_qdrant_token
    from src import settings as settings_module

    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://u:p@127.0.0.1:1/x")
    monkeypatch.setenv("QDRANT_TOKEN_BROKER_UID", raw)
    loaded = settings_module.Settings(_env_file=None)
    assert loaded.qdrant_token_broker_uid is None

    env_file = tmp_path / "blank.env"
    env_file.write_text(f"DATABASE_URL=postgresql+psycopg://u:p@127.0.0.1:1/x\nQDRANT_TOKEN_BROKER_UID={raw}\n")
    monkeypatch.delenv("QDRANT_TOKEN_BROKER_UID")
    assert settings_module.Settings(_env_file=str(env_file)).qdrant_token_broker_uid is None

    s, sock_path = _bound_socket(tmp_path)
    try:
        monkeypatch.setattr(settings_module.settings, "qdrant_token_broker_socket", str(sock_path))
        monkeypatch.setattr(settings_module.settings, "qdrant_token_broker_uid", loaded.qdrant_token_broker_uid)
        with pytest.raises(KnowledgeDependencyUnavailable) as ei:
            _fetch_readonly_qdrant_token(uuid4(), HYBRID_V1_HASH, expected_collection="c")
        _assert_deidentified(ei, sock_path)
    finally:
        s.close()


def test_non_integer_broker_uid_still_rejected_at_settings_load(monkeypatch):
    """非空且非整數的 UID 屬錯誤組態，必須在設定載入時明確失敗，不可靜默視為未設定。"""
    from pydantic import ValidationError
    from src import settings as settings_module

    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://u:p@127.0.0.1:1/x")
    monkeypatch.setenv("QDRANT_TOKEN_BROKER_UID", "broker")
    with pytest.raises(ValidationError):
        settings_module.Settings(_env_file=None)


def test_broker_uid_equal_to_api_euid_is_rejected(monkeypatch, tmp_path):
    import os

    from src.knowledge_search import KnowledgeDependencyUnavailable, _fetch_readonly_qdrant_token
    from src.settings import settings as app_settings

    s, sock_path = _bound_socket(tmp_path)
    try:
        uid = os.geteuid()
        monkeypatch.setattr(app_settings, "qdrant_token_broker_socket", str(sock_path))
        _pretend_api_is_separate_account(monkeypatch, broker_uid=uid, api_euid=uid)
        with pytest.raises(KnowledgeDependencyUnavailable) as ei:
            _fetch_readonly_qdrant_token(uuid4(), HYBRID_V1_HASH, expected_collection="c")
        _assert_deidentified(ei, sock_path, uid)
    finally:
        s.close()


def test_socket_or_directory_owner_mismatch_is_rejected(monkeypatch, tmp_path):
    import os

    from src.knowledge_search import KnowledgeDependencyUnavailable, _fetch_readonly_qdrant_token
    from src.settings import settings as app_settings

    s, sock_path = _bound_socket(tmp_path)
    try:
        real_uid = os.geteuid()
        monkeypatch.setattr(app_settings, "qdrant_token_broker_socket", str(sock_path))
        # 可信 UID 與實際擁有者不同：socket 與目錄擁有者皆不符
        other_uid = real_uid + 12345
        _pretend_api_is_separate_account(monkeypatch, broker_uid=other_uid, api_euid=real_uid)
        with pytest.raises(KnowledgeDependencyUnavailable) as ei:
            _fetch_readonly_qdrant_token(uuid4(), HYBRID_V1_HASH, expected_collection="c")
        _assert_deidentified(ei, sock_path, other_uid)

        # 僅目錄擁有者不符：偽造 lstat 讓目錄回報他人擁有，socket 仍為可信帳號
        import src.qdrant_token_broker as broker_mod

        real_lstat = os.lstat
        parent = str(sock_path.parent)

        def fake_lstat(p, *a, **kw):
            st = real_lstat(p, *a, **kw)
            if str(p) == parent:
                values = list(st)
                values[4] = real_uid + 777
                return os.stat_result(values)
            return st

        _pretend_api_is_separate_account(monkeypatch, broker_uid=real_uid, api_euid=real_uid + 1)
        monkeypatch.setattr(broker_mod.os, "lstat", fake_lstat)
        with pytest.raises(KnowledgeDependencyUnavailable) as ei:
            _fetch_readonly_qdrant_token(uuid4(), HYBRID_V1_HASH, expected_collection="c")
        _assert_deidentified(ei, sock_path, real_uid)
    finally:
        s.close()


def test_lstat_permission_error_returns_503_without_path_or_uid(monkeypatch, tmp_path):
    import os

    import src.qdrant_token_broker as broker_mod
    from src.knowledge_search import KnowledgeDependencyUnavailable, _fetch_readonly_qdrant_token
    from src.settings import settings as app_settings

    s, sock_path = _bound_socket(tmp_path)
    try:
        monkeypatch.setattr(app_settings, "qdrant_token_broker_socket", str(sock_path))
        _pretend_api_is_separate_account(monkeypatch)
        real_lstat = os.lstat

        def deny(p, *a, **kw):
            if str(p) == str(sock_path):
                raise PermissionError(13, "denied", str(p))
            return real_lstat(p, *a, **kw)

        monkeypatch.setattr(broker_mod.os, "lstat", deny)
        with pytest.raises(KnowledgeDependencyUnavailable) as ei:
            _fetch_readonly_qdrant_token(uuid4(), HYBRID_V1_HASH, expected_collection="c")
        _assert_deidentified(ei, sock_path, os.geteuid())
        assert ei.value.__cause__ is None
        assert ei.value.__suppress_context__ is True

        # 端到端：經真實 get_qdrant_search_store 工廠，Search API 回 503 去識別訊息，不是 500
        monkeypatch.setattr(app_settings, "qdrant_url", "http://127.0.0.1:6333")
        monkeypatch.setattr("src.auth.settings.jwt_signing_key", "synthetic-unit-test-jwt-signing-key-only")
        from src.knowledge_search import get_qdrant_search_store

        with pytest.raises(KnowledgeDependencyUnavailable):
            get_qdrant_search_store(uuid4(), HYBRID_V1_HASH)

        tenant_id, user_id, session_id = uuid4(), uuid4(), uuid4()

        class _Embedder:
            def count_tokens(self, query):
                return 3

            def embed_query(self, query, *, expected_model_spec_hash):
                return HybridEmbedding(dense=[0.1] * 1024, sparse=SparseVector((10,), (0.5,)))

        pub = AuthorizedPublication(uuid4(), uuid4(), 1, uuid4(), 1, HYBRID_V1_HASH)
        monkeypatch.setattr("src.knowledge_search.list_authorized_publications", lambda db, t, u, s: [pub])
        app.dependency_overrides[get_current_user] = lambda: Principal(
            user_id=user_id, session_id=session_id, email="u@example.invalid"
        )
        app.dependency_overrides[get_tenant_context] = lambda: TenantContext(
            tenant_id=tenant_id, user_id=user_id, name="T1", role="viewer"
        )
        app.dependency_overrides[get_db] = lambda: MagicMock()
        app.dependency_overrides[get_query_embedder] = lambda: _Embedder()
        try:
            resp = TestClient(app).post("/api/v1/knowledge/search", json={"query": "ok"})
        finally:
            app.dependency_overrides.clear()
        assert resp.status_code == 503
        assert resp.json()["error"]["code"] == "KNOWLEDGE_SERVICE_UNAVAILABLE"
        assert str(sock_path) not in resp.text
        assert str(os.geteuid()) not in resp.text
    finally:
        s.close()


def test_valid_trusted_endpoint_yields_token(monkeypatch, tmp_path):
    import os
    import threading

    from src.knowledge_search import _fetch_readonly_qdrant_token
    from src.qdrant_token_broker import QdrantTokenBrokerServer
    from src.settings import settings as app_settings

    os.chmod(tmp_path, 0o700)
    sock_path = tmp_path / "b.sock"
    broker = QdrantTokenBrokerServer(
        socket_path=sock_path,
        jwt_secret="synthetic-qdrant-broker-test-secret-32b!",
        allowed_model_spec_hashes=frozenset({HYBRID_V1_HASH}),
    )
    t = threading.Thread(target=broker.serve_forever, daemon=True)
    t.start()
    try:
        tid = uuid4()
        monkeypatch.setattr(app_settings, "qdrant_token_broker_socket", str(sock_path))
        monkeypatch.setattr(app_settings, "knowledge_search_timeout_seconds", 5.0)
        _pretend_api_is_separate_account(monkeypatch)
        token = _fetch_readonly_qdrant_token(
            tid, HYBRID_V1_HASH, expected_collection=f"vec_{tid.hex}_{HYBRID_V1_HASH[:12]}"
        )
        assert token.count(".") == 2
    finally:
        broker.shutdown()
        t.join(timeout=2.0)


def test_qdrant_token_broker_isolates_secret_and_enforces_whitelist(monkeypatch):
    import http.client
    import socket
    import tempfile
    import threading
    from pathlib import Path

    import jwt
    from src.knowledge_search import KnowledgeDependencyUnavailable, get_qdrant_search_store
    from src.qdrant_token_broker import (
        QdrantBrokerConfigurationError,
        QdrantTokenBrokerServer,
        QdrantTokenBrokerSettings,
    )
    from src.settings import Settings, settings as app_settings

    # 1. API Settings 絕不可持有 Qdrant 管理主密鑰
    assert not hasattr(app_settings, "qdrant_jwt_secret")
    assert "qdrant_jwt_secret" not in Settings.model_fields
    assert QdrantTokenBrokerSettings.model_config.get("env_file") is None

    # 2. Broker 啟動必須拒絕弱密鑰、空白名單與 nobody 授權
    with tempfile.TemporaryDirectory(prefix="eaia-qb-") as tmp_dir:
        sock_path = Path(tmp_dir) / "b.sock"
        secret = "synthetic-qdrant-broker-test-secret-32b!"
        with pytest.raises(QdrantBrokerConfigurationError):
            QdrantTokenBrokerServer(
                socket_path=sock_path,
                jwt_secret="short-secret",
                allowed_model_spec_hashes=frozenset({HYBRID_V1_HASH}),
            )
        with pytest.raises(QdrantBrokerConfigurationError):
            QdrantTokenBrokerServer(
                socket_path=sock_path,
                jwt_secret=secret,
                allowed_model_spec_hashes=frozenset(),
            )
        with pytest.raises(QdrantBrokerConfigurationError):
            QdrantTokenBrokerServer(
                socket_path=sock_path,
                jwt_secret=secret,
                allowed_model_spec_hashes=frozenset({HYBRID_V1_HASH}),
                allowed_peer_uids=frozenset({65534}),
            )

        broker = QdrantTokenBrokerServer(
            socket_path=sock_path,
            jwt_secret=secret,
            allowed_model_spec_hashes=frozenset({HYBRID_V1_HASH}),
        )
        t = threading.Thread(target=broker.serve_forever, daemon=True)
        t.start()
        try:
            tid = uuid4()
            monkeypatch.setattr(app_settings, "qdrant_url", "http://127.0.0.1:6333")
            monkeypatch.setattr(app_settings, "qdrant_token_broker_socket", str(sock_path))
            monkeypatch.setattr(app_settings, "knowledge_search_timeout_seconds", 5.0)
            _pretend_api_is_separate_account(monkeypatch)

            store = get_qdrant_search_store(tid, HYBRID_V1_HASH)
            decoded = jwt.decode(store._api_token, secret, algorithms=["HS256"])
            expected_col = f"vec_{tid.hex}_{HYBRID_V1_HASH[:12]}"
            assert decoded["access"] == [{"collection": expected_col, "access": "r"}]

            # 直接向 UDS 挑戰非法欄位與未授權 model_spec_hash
            for bad_body, expected_status in [
                (b'{"tenant_id":"' + str(tid).encode() + b'","model_spec_hash":"' + HYBRID_V1_HASH.encode() + b'","access":"rw"}', 400),
                (b'{"tenant_id":"' + str(tid).upper().encode() + b'","model_spec_hash":"' + HYBRID_V1_HASH.encode() + b'"}', 400),
                (b'{"tenant_id":"' + str(tid).encode() + b'","model_spec_hash":"' + ("a" * 64).encode() + b'"}', 403),
            ]:
                s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                s.settimeout(2.0)
                s.connect(str(sock_path))
                req = (
                    f"POST /v1/tokens/read HTTP/1.1\r\nHost: localhost\r\n"
                    f"Content-Type: application/json\r\nContent-Length: {len(bad_body)}\r\n"
                    f"Connection: close\r\n\r\n"
                ).encode() + bad_body
                s.sendall(req)
                raw_resp = s.recv(4096)
                s.close()
                assert f" {expected_status} ".encode() in raw_resp.splitlines()[0]

            # 非本機 HTTP Qdrant URL 與超出上限逾時必 fail-closed
            monkeypatch.setattr(app_settings, "qdrant_url", "http://qdrant.example.com:6333")
            with pytest.raises(KnowledgeDependencyUnavailable):
                get_qdrant_search_store(tid, HYBRID_V1_HASH)
            monkeypatch.setattr(app_settings, "qdrant_url", "http://127.0.0.1:6333")
            monkeypatch.setattr(app_settings, "knowledge_search_timeout_seconds", 30.0)
            with pytest.raises(KnowledgeDependencyUnavailable):
                get_qdrant_search_store(tid, HYBRID_V1_HASH)
        finally:
            broker.shutdown()
            t.join(timeout=2.0)

        # Socket 關閉／失聯時必 fail-closed
        monkeypatch.setattr(app_settings, "knowledge_search_timeout_seconds", 5.0)
        with pytest.raises(KnowledgeDependencyUnavailable):
            get_qdrant_search_store(uuid4(), HYBRID_V1_HASH)


def test_b4_auth_and_tenant_context_db_outage_returns_503(monkeypatch):
    from sqlalchemy.exc import OperationalError
    from src.auth import get_current_user, get_db
    from src.settings import settings as app_settings
    from src.tokens import issue_access_token

    monkeypatch.setattr(
        app_settings,
        "jwt_signing_key",
        "synthetic_jwt_signing_key_for_m2_04_b_test_only_123456",
    )
    valid_tok = issue_access_token(uuid4(), uuid4(), app_settings.jwt_signing_key).token
    headers = {"Authorization": f"Bearer {valid_tok}", "X-Tenant-ID": str(uuid4())}

    class _BrokenExecuteSession:
        def execute(self, *args, **kwargs):
            raise OperationalError("SELECT 1", {}, Exception("pg-secret-dsn-down"))

        def rollback(self):
            pass

    def _broken_execute_db():
        yield _BrokenExecuteSession()

    # 1. get_current_user 階段 DB 失聯 -> 503（無內部錯誤字串洩漏）
    app.dependency_overrides[get_db] = _broken_execute_db
    try:
        client = TestClient(app, raise_server_exceptions=False)
        r_auth_db = client.post("/api/v1/knowledge/search", headers=headers, json={"query": "庫存"})
        assert r_auth_db.status_code == 503
        assert r_auth_db.json()["error"]["details"] == {}
        assert "pg-secret-dsn-down" not in r_auth_db.text

        # 無效憑證在 DB 故障時仍應優先回 401（不碰失效 DB）
        r_bad_tok = client.post(
            "/api/v1/knowledge/search",
            headers={"Authorization": "Bearer invalid.jwt.token", "X-Tenant-ID": str(uuid4())},
            json={"query": "庫存"},
        )
        assert r_bad_tok.status_code == 401
    finally:
        app.dependency_overrides.clear()

    # 2. get_tenant_context 階段 DB 失聯 -> 503（不誤回 404 或 500）
    uid = uuid4()
    sid = uuid4()
    app.dependency_overrides[get_current_user] = lambda: Principal(uid, sid, "u@example.invalid")
    app.dependency_overrides[get_db] = _broken_execute_db
    try:
        client = TestClient(app, raise_server_exceptions=False)
        r_tenant_db = client.post("/api/v1/knowledge/search", headers=headers, json={"query": "庫存"})
        assert r_tenant_db.status_code == 503
        assert r_tenant_db.json()["error"]["details"] == {}
        assert "pg-secret-dsn-down" not in r_tenant_db.text
    finally:
        app.dependency_overrides.clear()

    # 3. get_db 本身連線建立即拋 OperationalError -> 由全域 SQLAlchemyError 兜底回 503
    def _broken_connect_db():
        raise OperationalError("CONNECT", {}, Exception("pg-connect-refused"))

    app.dependency_overrides[get_db] = _broken_connect_db
    try:
        client = TestClient(app, raise_server_exceptions=False)
        r_conn = client.post("/api/v1/knowledge/search", headers=headers, json={"query": "庫存"})
        assert r_conn.status_code == 503
        assert r_conn.json()["error"]["details"] == {}
        assert "pg-connect-refused" not in r_conn.text
    finally:
        app.dependency_overrides.clear()


def test_qdrant_token_broker_peer_credentials_fail_closed_and_hardening(monkeypatch, tmp_path):
    """Broker 對端身分缺失、nobody/nogroup、過寬 socket_mode 與 symlink 路徑皆必須封閉失敗。"""
    import os
    import socket

    from src import qdrant_token_broker as qb

    class _Conn:
        def __init__(self, uid, gid):
            import struct
            self._raw = struct.pack("iII", 1, uid, gid)

        def getsockopt(self, *_args):
            return self._raw

    # 缺少 SO_PEERCRED 時不得放行
    monkeypatch.delattr(socket, "SO_PEERCRED", raising=False)
    assert qb._check_peer_credentials(_Conn(1000, 1000), frozenset({1000}), frozenset()) is False
    monkeypatch.setattr(socket, "SO_PEERCRED", 17, raising=False)
    assert qb._check_peer_credentials(_Conn(1000, 1000), frozenset({1000}), frozenset()) is True
    assert qb._check_peer_credentials(_Conn(1001, 1001), frozenset({1000}), frozenset()) is False
    assert qb._check_peer_credentials(_Conn(65534, 1000), frozenset({65534}), frozenset()) is False
    assert qb._check_peer_credentials(_Conn(1000, 65534), frozenset({1000}), frozenset({65534})) is False

    # nogroup 授權與過寬 socket_mode 於組態階段被拒
    base = {"jwt_secret": "x" * 32, "allowed_model_spec_hashes": "a" * 64, "socket_path": str(tmp_path / "s.sock")}
    with pytest.raises(qb.QdrantBrokerConfigurationError):
        qb.QdrantTokenBrokerSettings(**base, allowed_peer_gids="65534").validated_peer_ids()
    with pytest.raises(qb.QdrantBrokerConfigurationError):
        qb.QdrantTokenBrokerSettings(**base, socket_mode=0o666).validated_socket_mode()
    assert "x" * 32 not in repr(qb.QdrantTokenBrokerSettings(**base))

    # UDS 路徑：相對路徑、symlink、非 socket 檔皆拒絕
    regular = tmp_path / "plain"
    regular.write_text("x")
    link = tmp_path / "link"
    os.symlink(regular, link)
    for bad in ("rel.sock", str(link), str(regular), "/tmp/" + "a" * 120):
        with pytest.raises(qb.QdrantBrokerConfigurationError):
            qb.validate_uds_path(bad, must_exist=True)
    # TTL 上限
    with pytest.raises(qb.QdrantBrokerConfigurationError):
        qb.QdrantTokenIssuer(jwt_secret="x" * 32, allowed_model_spec_hashes=frozenset({"a" * 64}), ttl_seconds=61)
