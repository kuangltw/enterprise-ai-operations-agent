"""M2-04-B 受控混合知識檢索 API（Qdrant 1.13.6 RRF + PostgreSQL 權威授權重驗）。

安全契約：
1. 僅以 PostgreSQL `list_authorized_publications` 取得授權發布清單作為 Qdrant `prefetch` 過濾白名單。
2. 多租戶 API 對 Qdrant 僅使用單一 collection 唯讀權限（`access: "r"`），禁止 admin key 或寫刪能力。
3. 回應內容與中繼資料一律取自 PostgreSQL `verify_query_chunks`，回傳前再以 `strict_all=True` 獨立複驗。
"""

from collections.abc import Callable
from dataclasses import dataclass
import http.client
import json
import math
from pathlib import Path
import re
import socket
import threading
from typing import Any, Protocol
from urllib.parse import urlparse
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict, Field, StrictInt
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from .auth import AuthError, Principal, get_current_user, get_db
from .document_uploads import (
    ActionForbidden,
    DocumentNotFound,
    KnowledgeContextChanged,
    SessionUnauthorized,
)
from .embedding_provider import HybridEmbedding, ModelSpec
from .knowledge_auth import (
    MAX_VERIFY_CHUNKS,
    QueryAuthority,
    AuthorizedChunk,
    AuthorizedPublication,
    ChunkAuthorizationRef,
    list_authorized_publications,
    verify_query_chunks,
)
from .qdrant_token_broker import QdrantBrokerConfigurationError, validate_trusted_broker_endpoint
from .qdrant_vector_store import (
    QdrantCollectionConfig,
    QdrantStoreError,
    QdrantVectorStore,
)
from .role_policy import allows
from .settings import settings
from .tenant_context import TenantContext, get_tenant_context
from .vector_embedding_runner import ModelArtifactManifest, OnnxBgeM3Provider

router = APIRouter(prefix="/api/v1/knowledge", tags=["知識庫"])

MAX_QUERY_CHARS = 1000
MAX_QUERY_TOKENS = 512
DEFAULT_MODEL_DIMENSIONS = 1024
DEFAULT_VOCAB_SIZE = 250002


class KnowledgeDependencyUnavailable(RuntimeError):
    """檢索相依服務（Embedder / Qdrant / DB）不可用或回傳異常。"""


class QueryEmbedder(Protocol):
    """受控查詢向量產生器介面（不可由請求參數覆寫模型或端點）。"""

    def count_tokens(self, query: str) -> int: ...

    def embed_query(self, query: str, *, expected_model_spec_hash: str) -> HybridEmbedding: ...


class KnowledgeSearchRequest(BaseModel):
    """知識庫混合檢索請求；嚴禁夾帶未定義或模型覆寫欄位。"""

    model_config = ConfigDict(extra="forbid")

    query: str = Field(max_length=4096)
    top_k: StrictInt = Field(default=5, ge=1, le=20)


class KnowledgeSearchItem(BaseModel):
    """單筆授權檢索結果；所有中繼資料與摘錄皆源自 PostgreSQL 權威資料。"""

    document_id: UUID
    version_id: UUID
    version: int
    chunk_index: int
    page_start: int
    page_end: int
    excerpt: str
    score: float


class KnowledgeSearchResponse(BaseModel):
    """知識庫混合檢索回應。"""

    items: list[KnowledgeSearchItem]
    trace_id: str


@dataclass(frozen=True)
class _ValidatedHit:
    version_id: UUID
    build_id: UUID
    document_id: UUID
    chunk_index: int
    point_id: UUID
    publication_revision: int
    score: float


class LocalOnnxQueryEmbedder:
    """本機離線固定版本 BGE-M3 ONNX 查詢向量產生器（不共用 Worker 單機鎖）。"""

    def __init__(self, *, model_dir: Path, manifest_path: Path, max_tokens: int = MAX_QUERY_TOKENS) -> None:
        self._model_dir = model_dir
        self._manifest_path = manifest_path
        self._max_tokens = max_tokens
        self._lock = threading.Lock()
        self._provider: OnnxBgeM3Provider | None = None

    def _get_provider(self) -> OnnxBgeM3Provider:
        if self._provider is not None:
            return self._provider
        with self._lock:
            if self._provider is None:
                try:
                    raw = json.loads(self._manifest_path.read_text(encoding="utf-8"))
                    profile_version = raw.get("profile_version", "dense_v1")
                    vocab_size = int(raw["vocab_size"]) if raw.get("vocab_size") is not None else None
                    manifest = ModelArtifactManifest(
                        model_id=raw["model_id"],
                        revision=raw["revision"],
                        dimensions=int(raw["dimensions"]),
                        files=raw["files"],
                        profile_version=profile_version,
                        vocab_size=vocab_size,
                    )
                    spec = ModelSpec(
                        provider=raw["provider"],
                        model=raw["model_id"],
                        revision=raw["revision"],
                        dimensions=int(raw["dimensions"]),
                        input_policy=raw.get("input_policy", "reject_over_limit"),
                        normalization=raw.get("normalization", "l2-float32"),
                        profile_version=profile_version,
                        vocab_size=vocab_size,
                    )
                    if spec.profile_version != "hybrid_v1":
                        raise ValueError("query embedder requires hybrid_v1 model manifest")
                    self._provider = OnnxBgeM3Provider(
                        self._model_dir, manifest, spec, max_tokens=self._max_tokens
                    )
                except Exception as exc:
                    raise KnowledgeDependencyUnavailable("查詢向量模型尚未就緒") from exc
            return self._provider

    def count_tokens(self, query: str) -> int:
        provider = self._get_provider()
        try:
            with self._lock:
                return provider.count_tokens(query)
        except ValueError:
            raise
        except Exception as exc:
            raise KnowledgeDependencyUnavailable("查詢詞彙計算失敗") from exc

    def embed_query(self, query: str, *, expected_model_spec_hash: str) -> HybridEmbedding:
        provider = self._get_provider()
        if provider.spec.spec_hash != expected_model_spec_hash:
            raise KnowledgeDependencyUnavailable("查詢向量模型規格與發布版本不符")
        try:
            with self._lock:
                results = provider.embed_hybrid([query])
        except ValueError:
            raise
        except Exception as exc:
            raise KnowledgeDependencyUnavailable("查詢向量推論失敗") from exc
        if len(results) != 1:
            raise KnowledgeDependencyUnavailable("查詢向量推論輸出筆數異常")
        return results[0]


class _UnconfiguredQueryEmbedder:
    """尚未設定模型路徑時的延遲失敗替身，確保 401/403/404 驗證優先於依賴檢查。"""

    def count_tokens(self, query: str) -> int:
        raise KnowledgeDependencyUnavailable("尚未設定查詢向量模型路徑")

    def embed_query(self, query: str, *, expected_model_spec_hash: str) -> HybridEmbedding:
        raise KnowledgeDependencyUnavailable("尚未設定查詢向量模型路徑")


_embedder_lock = threading.Lock()
_cached_embedder: LocalOnnxQueryEmbedder | None = None
_cached_embedder_key: tuple[str, str] | None = None


def get_query_embedder() -> QueryEmbedder:
    """取得伺服器端受控的查詢向量產生器；設定缺失時於呼叫端回傳依賴不可用。"""
    global _cached_embedder, _cached_embedder_key
    model_dir = settings.knowledge_embedding_model_dir
    manifest_path = settings.knowledge_embedding_manifest_path
    if not model_dir or not manifest_path:
        return _UnconfiguredQueryEmbedder()
    key = (model_dir, manifest_path)
    with _embedder_lock:
        if _cached_embedder is None or _cached_embedder_key != key:
            _cached_embedder = LocalOnnxQueryEmbedder(
                model_dir=Path(model_dir),
                manifest_path=Path(manifest_path),
            )
            _cached_embedder_key = key
        return _cached_embedder


_JWS_COMPACT_RE = re.compile(r"^[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+$")
_MAX_BROKER_RESPONSE_BYTES = 4096
_MAX_SEARCH_TIMEOUT_SECONDS = 25.0
_BROKER_IO_MAX_TIMEOUT_SECONDS = 2.0
_ALLOWED_PLAIN_QDRANT_HOSTS = frozenset({"qdrant", "localhost", "127.0.0.1", "::1"})


class _UnixHTTPConnection(http.client.HTTPConnection):
    """透過受控 Unix Domain Socket 與獨立 Qdrant Token Broker 通訊。"""

    def __init__(self, socket_path: Path, timeout: float) -> None:
        super().__init__("localhost", timeout=timeout)
        self._socket_path = socket_path

    def connect(self) -> None:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        try:
            sock.connect(str(self._socket_path))
        except Exception:
            sock.close()
            raise
        self.sock = sock


def _validated_search_timeout() -> float:
    timeout = settings.knowledge_search_timeout_seconds
    if not isinstance(timeout, (int, float)) or isinstance(timeout, bool):
        raise KnowledgeDependencyUnavailable("知識庫查詢逾時設定無效")
    timeout_f = float(timeout)
    if not math.isfinite(timeout_f) or timeout_f <= 0.0 or timeout_f > _MAX_SEARCH_TIMEOUT_SECONDS:
        raise KnowledgeDependencyUnavailable("知識庫查詢逾時設定超出安全上限")
    return timeout_f


def _validated_qdrant_url() -> str:
    raw_url = settings.qdrant_url
    if not raw_url or not raw_url.strip():
        raise KnowledgeDependencyUnavailable("尚未設定 Qdrant 服務位址")
    parsed = urlparse(raw_url.strip())
    host = (parsed.hostname or "").lower()
    if parsed.scheme == "http" and host not in _ALLOWED_PLAIN_QDRANT_HOSTS:
        raise KnowledgeDependencyUnavailable("非本機 Qdrant 連線必須使用 HTTPS")
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise KnowledgeDependencyUnavailable("Qdrant 服務位址格式無效")
    return raw_url.strip()


def _fetch_readonly_qdrant_token(tenant_id: UUID, model_spec_hash: str, *, expected_collection: str) -> str:
    """自獨立 Unix Domain Socket Broker 取得單一 collection 之短效唯讀 JWT。

    設計理由：Qdrant 主密鑰只存在 Broker 端；若 API 能替換或冒充 Broker 端點，
    隔離即失效。因此連線前必須以 `validate_trusted_broker_endpoint` 核對
    可信 Broker UID、socket／目錄擁有者與權限。

    不變條件：
    - API 與 Broker 必須是不同 OS 帳號（由 validate_trusted_broker_endpoint 強制）。
    - 未設定 socket 或可信 UID 時一律 fail-closed，不退回只檢查路徑。
    - 查核階段可預期的 QdrantBrokerConfigurationError／OSError（含權限不足、
      競態下檔案消失）統一轉成去識別的 KnowledgeDependencyUnavailable（503），
      訊息與例外鏈結不外洩路徑或 UID（`from None` 切斷原始例外內容）。
    """
    raw_socket = settings.qdrant_token_broker_socket
    if not raw_socket:
        raise KnowledgeDependencyUnavailable("尚未設定 Qdrant 唯讀權杖 Broker")
    trusted_uid = settings.qdrant_token_broker_uid
    if type(trusted_uid) is not int or trusted_uid <= 0:
        raise KnowledgeDependencyUnavailable("尚未設定可信 Qdrant 權杖 Broker 帳號")
    try:
        socket_path = validate_trusted_broker_endpoint(raw_socket, trusted_uid)
    except (QdrantBrokerConfigurationError, OSError):
        raise KnowledgeDependencyUnavailable("Qdrant 唯讀權杖通道設定無效") from None

    search_timeout = _validated_search_timeout()
    io_timeout = min(_BROKER_IO_MAX_TIMEOUT_SECONDS, search_timeout)
    payload = json.dumps(
        {"tenant_id": str(tenant_id).lower(), "model_spec_hash": model_spec_hash},
        separators=(",", ":"),
    ).encode("utf-8")

    conn = _UnixHTTPConnection(socket_path, timeout=io_timeout)
    try:
        conn.request(
            "POST",
            "/v1/tokens/read",
            body=payload,
            headers={
                "Content-Type": "application/json",
                "Content-Length": str(len(payload)),
                "Connection": "close",
            },
        )
        resp = conn.getresponse()
        raw_body = resp.read(_MAX_BROKER_RESPONSE_BYTES + 1)
    except Exception as exc:
        raise KnowledgeDependencyUnavailable("無法自 Qdrant 權杖 Broker 取得憑證") from exc
    finally:
        conn.close()

    if resp.status != 200 or len(raw_body) > _MAX_BROKER_RESPONSE_BYTES:
        raise KnowledgeDependencyUnavailable("Qdrant 權杖 Broker 拒絕或回應異常")
    try:
        data = json.loads(raw_body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise KnowledgeDependencyUnavailable("Qdrant 權杖 Broker 回應格式無效") from exc
    if not isinstance(data, dict):
        raise KnowledgeDependencyUnavailable("Qdrant 權杖 Broker 回應結構異常")
    token = data.get("token")
    collection = data.get("collection")
    if type(token) is not str or not _JWS_COMPACT_RE.fullmatch(token):
        raise KnowledgeDependencyUnavailable("Qdrant 唯讀權杖格式無效")
    if type(collection) is not str or collection != expected_collection:
        raise KnowledgeDependencyUnavailable("Qdrant 唯讀權杖集合綁定不符")
    return token


def get_qdrant_search_store(tenant_id: UUID, model_spec_hash: str) -> QdrantVectorStore:
    """建立僅綁定單一租戶、單一 Hybrid Collection 與受限唯讀憑證的 Qdrant 客戶端。"""
    base_url = _validated_qdrant_url()
    timeout_seconds = _validated_search_timeout()
    collection_name = f"vec_{tenant_id.hex}_{model_spec_hash[:12]}"
    token = _fetch_readonly_qdrant_token(
        tenant_id,
        model_spec_hash,
        expected_collection=collection_name,
    )
    config = QdrantCollectionConfig(
        collection_name=collection_name,
        tenant_id=str(tenant_id),
        model_spec_hash=model_spec_hash,
        dimensions=DEFAULT_MODEL_DIMENSIONS,
        distance="Dot",
        profile_version="hybrid_v1",
    )
    return QdrantVectorStore(
        base_url=base_url,
        api_token=token,
        config=config,
        timeout_seconds=timeout_seconds,
    )


def get_qdrant_search_store_factory() -> Callable[[UUID, str], QdrantVectorStore]:
    """提供可覆寫的 Qdrant 唯讀查詢客戶端工廠，便於測試注入與執行期依賴解耦。"""
    return get_qdrant_search_store


def _trace_id_for_request(request: Request) -> str:
    request_id = request.headers.get("X-Request-ID", "")
    try:
        return str(UUID(request_id))
    except ValueError:
        return str(uuid4())


def _map_auth_or_db_error(exc: Exception) -> AuthError:
    if isinstance(exc, SessionUnauthorized):
        return AuthError(401, "UNAUTHORIZED", "尚未登入或工作階段已失效")
    if isinstance(exc, DocumentNotFound):
        return AuthError(404, "TENANT_NOT_FOUND", "找不到指定的租戶或資源")
    if isinstance(exc, ActionForbidden):
        return AuthError(403, "FORBIDDEN", "沒有知識庫查詢權限")
    if isinstance(exc, KnowledgeContextChanged):
        return AuthError(409, "KNOWLEDGE_CONTEXT_CHANGED", "查詢來源或發布版本已變更，請重新查詢")
    return AuthError(503, "KNOWLEDGE_SERVICE_UNAVAILABLE", "知識庫查詢服務暫時無法使用")


def _build_qdrant_filter(tenant_id: UUID, pubs: list[AuthorizedPublication]) -> dict[str, Any]:
    return {
        "must": [
            {"key": "tenant_id", "match": {"value": str(tenant_id)}},
            {
                "should": [
                    {
                        "must": [
                            {"key": "document_id", "match": {"value": str(pub.document_id)}},
                            {"key": "version_id", "match": {"value": str(pub.version_id)}},
                            {"key": "build_id", "match": {"value": str(pub.build_id)}},
                        ]
                    }
                    for pub in pubs
                ]
            },
        ]
    }


def _validate_and_dedupe_hits(
    hits: list[dict[str, Any]],
    *,
    tenant_id: UUID,
    pubs: list[AuthorizedPublication],
) -> list[_ValidatedHit]:
    pub_by_vb = {(pub.version_id, pub.build_id): pub for pub in pubs}
    best_by_pair: dict[tuple[UUID, int], _ValidatedHit] = {}
    for hit in hits:
        payload = hit["payload"]
        try:
            point_id = UUID(hit["id"])
            if payload.get("tenant_id") != str(tenant_id):
                raise ValueError("tenant_id mismatch")
            doc_id = UUID(str(payload["document_id"]))
            ver_id = UUID(str(payload["version_id"]))
            bld_id = UUID(str(payload["build_id"]))
            chunk_idx = payload["chunk_index"]
            if type(chunk_idx) is not int or chunk_idx < 0:
                raise ValueError("invalid chunk_index")
        except (KeyError, ValueError, TypeError) as exc:
            raise KnowledgeDependencyUnavailable("Qdrant 回傳點位中繼資料異常") from exc

        pub = pub_by_vb.get((ver_id, bld_id))
        if pub is None or pub.document_id != doc_id:
            raise KnowledgeDependencyUnavailable("Qdrant 回傳未授權清單外點位")

        candidate = _ValidatedHit(
            version_id=ver_id,
            build_id=bld_id,
            document_id=doc_id,
            chunk_index=chunk_idx,
            point_id=point_id,
            publication_revision=pub.publication_revision,
            score=float(hit["score"]),
        )
        pair = (ver_id, chunk_idx)
        existing = best_by_pair.get(pair)
        if existing is None or (
            (-candidate.score, str(candidate.version_id), candidate.chunk_index, str(candidate.point_id))
            < (-existing.score, str(existing.version_id), existing.chunk_index, str(existing.point_id))
        ):
            best_by_pair[pair] = candidate

    ordered = sorted(
        best_by_pair.values(),
        key=lambda item: (-item.score, str(item.version_id), item.chunk_index, str(item.point_id)),
    )
    return ordered[:MAX_VERIFY_CHUNKS]


@dataclass(frozen=True)
class ScoredChunk:
    """通過候選驗權（strict_all=False）的 Chunk 與其 RRF 排序分數。"""

    chunk: AuthorizedChunk
    score: float


def validate_knowledge_query(raw_query: str, embedder: QueryEmbedder) -> str:
    """正規化查詢文字並檢查字元與固定模型 token 上限；不合格回 422、模型不可用回 503。"""
    clean_query = raw_query.strip()
    if not clean_query or len(clean_query) > MAX_QUERY_CHARS or "\x00" in clean_query:
        raise AuthError(422, "VALIDATION_ERROR", "請求資料不符規定")
    try:
        token_count = embedder.count_tokens(clean_query)
    except KnowledgeDependencyUnavailable as exc:
        raise AuthError(503, "KNOWLEDGE_SERVICE_UNAVAILABLE", "知識庫查詢服務暫時無法使用") from exc
    except ValueError as exc:
        raise AuthError(422, "VALIDATION_ERROR", "請求資料不符規定") from exc
    if token_count <= 0 or token_count > MAX_QUERY_TOKENS:
        raise AuthError(422, "VALIDATION_ERROR", "請求資料不符規定")
    return clean_query


def verify_chunks_or_raise(
    db: Session,
    context: TenantContext,
    principal: Principal,
    chunks: list[AuthorizedChunk],
    authority: QueryAuthority | None = None,
) -> list[AuthorizedChunk]:
    """以新短交易 strict_all=True 重驗固定來源集合（含預期 revision 與 point_id）。

    任一來源失效即整批失敗：工作階段失效 401、不可見租戶或成員資格不存在 404、
    功能權限不足 403、來源或發布變更 409、資料庫結果不明 503（沿用 `_map_auth_or_db_error`）。供 Search 最終放行與 Ask 的 R1／R2 共用，錯誤對應一致。
    """
    refs = [
        ChunkAuthorizationRef(
            version_id=chunk.version_id,
            chunk_index=chunk.chunk_index,
            build_id=chunk.build_id,
            publication_revision=chunk.publication_revision,
            point_id=chunk.point_id,
        )
        for chunk in chunks
    ]
    try:
        if authority is not None:
            return authority.verify_chunks(db, refs, strict_all=True)
        return verify_query_chunks(
            db,
            context.tenant_id,
            principal.user_id,
            principal.session_id,
            refs,
            strict_all=True,
        )
    except (SessionUnauthorized, DocumentNotFound, ActionForbidden, KnowledgeContextChanged, SQLAlchemyError) as exc:
        raise _map_auth_or_db_error(exc) from exc


def retrieve_authorized_candidates(
    db: Session,
    context: TenantContext,
    principal: Principal,
    clean_query: str,
    top_k: int,
    embedder: QueryEmbedder,
    store_factory: Callable[[UUID, str], QdrantVectorStore],
    authority: QueryAuthority | None = None,
) -> list[ScoredChunk]:
    """執行授權前置過濾的混合檢索與候選驗權（strict_all=False），回傳排名前 top_k 筆。

    呼叫端須已完成 `knowledge.ask` 角色與查詢驗證。本函式不做最終放行：Search 與 Ask
    必須各自以 `verify_chunks_or_raise` 對要回傳或送出的固定來源集合再重驗。
    錯誤以 AuthError 回報（401／403／404／409／503），不揭露文件資訊。
    `authority` 未提供時以 `principal` 的身分查詢；Agent Worker 必須提供，其登入無權使用預設路徑。
    """
    try:
        pubs = authority.list_publications(db) if authority is not None else list_authorized_publications(
            db, context.tenant_id, principal.user_id, principal.session_id
        )
    except (SessionUnauthorized, DocumentNotFound, ActionForbidden, KnowledgeContextChanged, SQLAlchemyError) as exc:
        raise _map_auth_or_db_error(exc) from exc

    if not pubs:
        return []

    pubs_by_model: dict[str, list[AuthorizedPublication]] = {}
    for pub in pubs:
        pubs_by_model.setdefault(pub.model_spec_hash, []).append(pub)

    candidate_limit = min(max(top_k * 4, 20), MAX_VERIFY_CHUNKS)
    all_validated_hits: list[_ValidatedHit] = []
    for model_spec_hash, group_pubs in pubs_by_model.items():
        try:
            q_emb = embedder.embed_query(clean_query, expected_model_spec_hash=model_spec_hash)
            store = store_factory(context.tenant_id, model_spec_hash)
            raw_hits = store.query_hybrid(
                dense_vector=q_emb.dense,
                sparse_indices=q_emb.sparse.indices,
                sparse_values=q_emb.sparse.values,
                qdrant_filter=_build_qdrant_filter(context.tenant_id, group_pubs),
                limit=candidate_limit,
                candidate_limit=candidate_limit,
            )
            all_validated_hits.extend(
                _validate_and_dedupe_hits(raw_hits, tenant_id=context.tenant_id, pubs=group_pubs)
            )
        except (KnowledgeDependencyUnavailable, QdrantStoreError, ValueError) as exc:
            raise AuthError(503, "KNOWLEDGE_SERVICE_UNAVAILABLE", "知識庫查詢服務暫時無法使用") from exc

    if not all_validated_hits:
        return []

    # 跨 model 群組（若有）再次依 (version_id, chunk_index) 去重並保留最高分（最小排序鍵）
    best_by_pair: dict[tuple[UUID, int], _ValidatedHit] = {}
    for hit in all_validated_hits:
        pair = (hit.version_id, hit.chunk_index)
        existing = best_by_pair.get(pair)
        if existing is None or (
            (-hit.score, str(hit.version_id), hit.chunk_index, str(hit.point_id))
            < (-existing.score, str(existing.version_id), existing.chunk_index, str(existing.point_id))
        ):
            best_by_pair[pair] = hit
    deduped = sorted(
        best_by_pair.values(),
        key=lambda item: (-item.score, str(item.version_id), item.chunk_index, str(item.point_id)),
    )[:MAX_VERIFY_CHUNKS]

    candidate_refs = [
        ChunkAuthorizationRef(
            version_id=h.version_id,
            chunk_index=h.chunk_index,
            build_id=h.build_id,
            publication_revision=h.publication_revision,
            point_id=h.point_id,
        )
        for h in deduped
    ]
    score_by_key = {(h.version_id, h.chunk_index, h.build_id): h.score for h in deduped}

    try:
        fetched = authority.verify_chunks(
            db, candidate_refs, strict_all=False
        ) if authority is not None else verify_query_chunks(
            db,
            context.tenant_id,
            principal.user_id,
            principal.session_id,
            candidate_refs,
            strict_all=False,
        )
    except (SessionUnauthorized, DocumentNotFound, ActionForbidden, KnowledgeContextChanged, SQLAlchemyError) as exc:
        raise _map_auth_or_db_error(exc) from exc

    # 同分時以內容決定先後。識別碼每次匯入都會重新產生，若用來排序，同一批文件會取到不同來源或順序，
    # 使回答與驗收結果無法比較。必須在驗權之後排序：只有通過核對的內容才有雜湊可用。
    ranked = [
        ScoredChunk(chunk=chunk, score=score_by_key[(chunk.version_id, chunk.chunk_index, chunk.build_id)])
        for chunk in fetched
    ]
    ranked.sort(key=lambda item: (
        -item.score, item.chunk.content_hash, item.chunk.chunk_index, str(item.chunk.version_id),
    ))
    return ranked[:top_k]


@router.post(
    "/search",
    response_model=KnowledgeSearchResponse,
    summary="ACL 篩選混合知識檢索",
    responses={
        401: {"description": "尚未登入或工作階段已失效"},
        403: {"description": "沒有知識庫查詢權限或缺少 Cookie CSRF 標頭"},
        404: {"description": "找不到指定的租戶或資源"},
        409: {"description": "查詢來源或發布版本於處理中變更"},
        422: {"description": "請求參數或查詢 token 數不符規定"},
        503: {"description": "檢索相依服務暫時無法使用"},
    },
)
def search_knowledge(
    request: Request,
    payload: KnowledgeSearchRequest,
    principal: Principal = Depends(get_current_user),
    context: TenantContext = Depends(get_tenant_context),
    db: Session = Depends(get_db),
    embedder: QueryEmbedder = Depends(get_query_embedder),
    store_factory: Callable[[UUID, str], QdrantVectorStore] = Depends(get_qdrant_search_store_factory),
) -> KnowledgeSearchResponse:
    """執行租戶與 ACL 權威過濾的 Dense + Sparse 混合檢索，並於回覆前二次複驗來源有效性。"""
    trace_id = _trace_id_for_request(request)
    if not allows(context.role, "knowledge.ask"):
        raise AuthError(403, "FORBIDDEN", "沒有知識庫查詢權限")
    clean_query = validate_knowledge_query(payload.query, embedder)
    selected = retrieve_authorized_candidates(
        db, context, principal, clean_query, payload.top_k, embedder, store_factory
    )
    if not selected:
        return KnowledgeSearchResponse(items=[], trace_id=trace_id)

    score_by_key = {
        (item.chunk.version_id, item.chunk.chunk_index, item.chunk.build_id): item.score for item in selected
    }
    verified = verify_chunks_or_raise(db, context, principal, [item.chunk for item in selected])

    items = [
        KnowledgeSearchItem(
            document_id=chunk.document_id,
            version_id=chunk.version_id,
            version=chunk.version,
            chunk_index=chunk.chunk_index,
            page_start=chunk.page_start,
            page_end=chunk.page_end,
            excerpt=chunk.content,
            score=score_by_key[(chunk.version_id, chunk.chunk_index, chunk.build_id)],
        )
        for chunk in verified
    ]
    return KnowledgeSearchResponse(items=items, trace_id=trace_id)
