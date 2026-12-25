"""M2-04 受控知識查詢授權介面。

由 API runtime 透過 `document_publication` SECURITY DEFINER 函式取得可查詢發布識別，
並在短交易內依固定鎖序批次核對候選 Chunk 與最終來源集合，不直接存取原文或向量敏感情資表。
"""

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Protocol
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from .document_uploads import (
    ActionForbidden, DocumentNotFound, KnowledgeContextChanged, SessionUnauthorized,
)

MAX_VERIFY_CHUNKS = 100


@dataclass(frozen=True)
class AuthorizedPublication:
    """目前可查詢的已發布文件版本與建置識別。"""

    document_id: UUID
    version_id: UUID
    version: int
    build_id: UUID
    publication_revision: int
    model_spec_hash: str


@dataclass(frozen=True)
class ChunkAuthorizationRef:
    """送入受控查詢重驗的固定來源識別與預期發布世代。"""

    version_id: UUID
    chunk_index: int
    build_id: UUID
    publication_revision: int
    point_id: UUID | None = None


@dataclass(frozen=True)
class AuthorizedChunk:
    """通過完整授權、發布關聯與雜湊對帳後的授權 Chunk 原文與頁碼。"""

    document_id: UUID
    version_id: UUID
    version: int
    build_id: UUID
    publication_revision: int
    chunk_index: int
    page_start: int
    page_end: int
    content: str
    content_hash: str
    point_id: UUID


class QueryAuthority(Protocol):
    """知識查詢的授權來源。API 以登入者身分查詢；Agent Worker 以執行租約查詢，不能自行指定身分。"""

    def list_publications(self, db: Session) -> list[AuthorizedPublication]: ...

    def verify_chunks(
        self, db: Session, refs: Sequence[ChunkAuthorizationRef], *, strict_all: bool,
    ) -> list[AuthorizedChunk]: ...


def _execute_query_auth(db: Session, statement: str, parameters: dict) -> list[dict]:
    """執行只讀查詢授權交易並轉換已知 SQLSTATE，失敗時一律回滾。"""
    try:
        rows = db.execute(text(statement), parameters).mappings().all()
        db.commit()
        return [dict(row) for row in rows]
    except DBAPIError as exc:
        db.rollback()
        domain_error = {
            "P1204": DocumentNotFound,
            "P1205": ActionForbidden,
            "P1206": SessionUnauthorized,
            "P1207": KnowledgeContextChanged,
        }.get(getattr(exc.orig, "sqlstate", None))
        if domain_error is not None:
            raise domain_error("知識查詢授權驗證未通過") from exc
        raise
    except Exception:
        db.rollback()
        raise


def run_publication_query(db: Session, statement: str, identity: dict) -> list[AuthorizedPublication]:
    """執行列出可查發布的受控函式；`identity` 為該函式用來決定身分的參數。"""
    return [AuthorizedPublication(**row) for row in _execute_query_auth(db, statement, identity)]


def run_chunk_verification(
    db: Session, statement: str, identity: dict, refs: Sequence[ChunkAuthorizationRef], strict_all: bool,
) -> list[AuthorizedChunk]:
    """執行核對來源的受控函式並檢查數量；API 與 Agent Worker 共用，確保檢查一致。"""
    if not refs or len(refs) > MAX_VERIFY_CHUNKS:
        raise ValueError(f"查詢核對來源數量必須介於 1 與 {MAX_VERIFY_CHUNKS} 之間")
    has_point_ids = any(item.point_id is not None for item in refs)
    if has_point_ids and any(item.point_id is None for item in refs):
        raise ValueError("預期 point_id 必須全數提供或全數省略")
    rows = _execute_query_auth(db, statement, {
        **identity,
        "version_ids": [item.version_id for item in refs],
        "chunk_indices": [item.chunk_index for item in refs],
        "build_ids": [item.build_id for item in refs],
        "revisions": [item.publication_revision for item in refs],
        "strict_all": strict_all,
        "point_ids": [item.point_id for item in refs] if has_point_ids else None,
    })
    if strict_all and len(rows) != len(refs):
        raise KnowledgeContextChanged("知識查詢授權來源已變更")
    return [AuthorizedChunk(**row) for row in rows]


def list_authorized_publications(
    db: Session, tenant_id: UUID, user_id: UUID, session_id: UUID,
) -> list[AuthorizedPublication]:
    """取得呼叫者目前具存取權與有效 Hybrid 發布關聯的文件版本清單，供檢索前置過濾。"""
    return run_publication_query(db, """
        SELECT * FROM document_publication.list_authorized_publications(
            :tenant, :actor, :session
        )
    """, {"tenant": tenant_id, "actor": user_id, "session": session_id})


def verify_query_chunks(
    db: Session,
    tenant_id: UUID,
    user_id: UUID,
    session_id: UUID,
    refs: Sequence[ChunkAuthorizationRef],
    *,
    strict_all: bool = False,
) -> list[AuthorizedChunk]:
    """於主庫短交易內核對候選或固定來源集合；strict_all=True 時任一失效即整批失敗。"""
    return run_chunk_verification(db, """
        SELECT * FROM document_publication.verify_query_chunks(
            :tenant, :actor, :session,
            :version_ids, :chunk_indices, :build_ids, :revisions, :strict_all, :point_ids
        )
    """, {"tenant": tenant_id, "actor": user_id, "session": session_id}, refs, strict_all)
