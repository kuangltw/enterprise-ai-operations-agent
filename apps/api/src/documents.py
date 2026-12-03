"""文件上傳、中繼資料與狀態查詢。

Tenant Context 先從資料庫重驗成員資格；每個文件 SQL 同時再查目前
User／Tenant／Membership 與 ACL，避免兩次查詢間撤權或改角色後沿用舊角色。
"""

from datetime import datetime
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Request
from minio.error import MinioException
from pydantic import BaseModel, ConfigDict, Field, StrictInt
from python_multipart.exceptions import FormParserError
from python_multipart.multipart import parse_options_header
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile
from starlette.formparsers import MultiPartException, MultiPartParser
from urllib3.exceptions import HTTPError

from .auth import AuthError, Principal, get_current_user, get_db
from .document_store import DocumentStoreUnavailable, get_document_store
from .document_uploads import (
    ActionForbidden, DocumentNotFound, IdempotencyConflict, SessionUnauthorized,
    UploadForbidden, UploadRequest, VersionUploadRequest, _run_transaction,
    store_document_upload, store_document_version_upload,
)
from .object_storage import (
    MAX_PDF_BYTES, InvalidPdf, PdfTooLarge, StoredPdfMismatch, prepare_pdf,
)
from .role_policy import allows
from .tenant_context import TenantContext, get_tenant_context

router = APIRouter(prefix="/api/v1/documents", tags=["文件"])

# 三種讀取共用目前成員與 ACL 的 SQL 條件，避免新增端點時遺漏租戶隔離。
_ACCESS_JOINS = """
    FROM documents AS d
    JOIN memberships AS m ON m.tenant_id = d.tenant_id AND m.user_id = :user_id
    JOIN tenants AS t ON t.id = d.tenant_id AND t.status = 'active'
    JOIN users AS u ON u.id = m.user_id AND u.status = 'active'
"""
_ACCESS_FILTER = """
    WHERE d.tenant_id = :tenant_id AND d.status = 'active'
      AND (
        EXISTS (SELECT 1 FROM document_acl AS acl
                WHERE acl.tenant_id = d.tenant_id AND acl.document_id = d.id
                  AND acl.role = m.role)
        OR EXISTS (SELECT 1 FROM document_user_acl AS ua
                   WHERE ua.tenant_id = d.tenant_id AND ua.document_id = d.id
                     AND ua.user_id = :user_id)
      )
"""


class DocumentMetadata(BaseModel):
    """只含可公開給已授權成員的文件中繼資料。"""
    id: UUID
    tenant_id: UUID
    title: str
    current_version: int | None
    created_at: datetime


class DocumentList(BaseModel):
    """授權篩選後的一頁文件及下一頁游標。"""
    items: list[DocumentMetadata]
    next_cursor: UUID | None


class DocumentStatus(BaseModel):
    """ACL 可見文件的版本進度與發布資訊；build 識別僅回傳給具發布資格的 Owner。"""

    document_id: UUID
    current_version: int | None
    latest_version: int | None
    storage_status: str | None
    indexing_status: str | None
    publication_revision: int
    published_build_id: UUID | None
    publishable_build_id: UUID | None


class DocumentUploadAccepted(BaseModel):
    """已確認原始檔儲存且已持久登錄處理工作時回傳的識別。"""

    document_id: UUID
    version_id: UUID


class DocumentVersionUploadAccepted(BaseModel):
    """既有文件新版本已確認儲存且已持久登錄解析工作時回傳的識別。"""

    document_id: UUID
    version_id: UUID
    version: int


class PublishDocumentRequest(BaseModel):
    """受控發布請求；禁止夾帶任何來源信任或掃描宣告欄位。"""

    model_config = ConfigDict(extra="forbid")

    build_id: UUID
    expected_publication_revision: StrictInt = Field(ge=0, le=9_223_372_036_854_775_807)


class DocumentPublishResult(BaseModel):
    """受控發布完成後的不可變發布關聯摘要。"""

    document_id: UUID
    version_id: UUID
    version: int
    build_id: UUID
    publication_revision: int


_MAX_UPLOAD_BODY = MAX_PDF_BYTES + 64 * 1024


async def _bounded_upload_body(request: Request):
    """完整計量再交給解析器，涵蓋沒有 Content-Length 的請求。"""
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > _MAX_UPLOAD_BODY:
            raise AuthError(413, "PDF_TOO_LARGE", "上傳請求超過大小限制")
        body.extend(chunk)
    yield bytes(body)


def _execute_upload_with_error_mapping(action):
    """統一將上傳與資料庫領域例外轉換為 HTTP 錯誤，避免洩漏內部細節。"""
    try:
        return action()
    except PdfTooLarge as exc:
        raise AuthError(413, "PDF_TOO_LARGE", "PDF 超過大小限制") from exc
    except InvalidPdf as exc:
        raise AuthError(415, "INVALID_PDF", "檔案格式不符 PDF") from exc
    except SessionUnauthorized as exc:
        raise AuthError(401, "UNAUTHORIZED", "尚未登入或工作階段已失效") from exc
    except DocumentNotFound as exc:
        raise AuthError(404, "DOCUMENT_NOT_FOUND", "文件不存在或無法存取") from exc
    except (ActionForbidden, UploadForbidden) as exc:
        raise AuthError(403, "DOCUMENT_UPLOAD_FORBIDDEN", "沒有上傳文件的權限") from exc
    except IdempotencyConflict as exc:
        raise AuthError(409, "IDEMPOTENCY_CONFLICT", "無法以此冪等鍵完成上傳") from exc
    except (DocumentStoreUnavailable, MinioException, HTTPError, OSError,
            DBAPIError, StoredPdfMismatch) as exc:
        raise AuthError(503, "DOCUMENT_UPLOAD_UNAVAILABLE", "目前無法確認文件已儲存") from exc


def _store_upload(db: Session, context: TenantContext, principal: Principal, idempotency_key: UUID,
                  title: str, file: UploadFile) -> DocumentUploadAccepted:
    """驗證檔頭後委派既有交易；失敗時保留可用同鍵對帳的預約。"""
    def run() -> DocumentUploadAccepted:
        prepared = prepare_pdf(file.file)
        store = get_document_store()
        reserved = store_document_upload(
            db, store.client, store.bucket,
            UploadRequest(context.tenant_id, principal.user_id, principal.session_id,
                          idempotency_key, title, prepared),
        )
        return DocumentUploadAccepted(document_id=reserved.document_id, version_id=reserved.version_id)

    return _execute_upload_with_error_mapping(run)


def _store_version_upload(db: Session, context: TenantContext, principal: Principal, document_id: UUID,
                          idempotency_key: UUID, file: UploadFile) -> DocumentVersionUploadAccepted:
    """驗證檔頭後委派既有文件新版上傳交易；可見性與資格於資料庫鎖下判定。"""
    def run() -> DocumentVersionUploadAccepted:
        prepared = prepare_pdf(file.file)
        store = get_document_store()
        reserved = store_document_version_upload(
            db, store.client, store.bucket,
            VersionUploadRequest(context.tenant_id, principal.user_id, principal.session_id,
                                 document_id, idempotency_key, prepared),
        )
        return DocumentVersionUploadAccepted(
            document_id=reserved.document_id,
            version_id=reserved.version_id,
            version=reserved.version,
        )

    return _execute_upload_with_error_mapping(run)


@router.post(
    "", status_code=202, response_model=DocumentUploadAccepted,
    responses={
        401: {"description": "尚未登入或工作階段失效"},
        403: {"description": "角色無上傳權限"},
        404: {"description": "租戶不存在或無法存取"},
        409: {"description": "無法以此冪等鍵完成上傳"},
        413: {"description": "PDF 或 multipart 請求超過大小限制"},
        415: {"description": "媒體類型或 PDF 檔頭不符"},
        422: {"description": "請求資料不符規定"},
        503: {"description": "目前無法確認文件已儲存，可使用相同冪等鍵重試對帳"},
    },
    openapi_extra={"requestBody": {"required": True, "content": {
        "multipart/form-data": {"schema": {
            "type": "object", "required": ["title", "file"],
            "properties": {"title": {"type": "string", "maxLength": 255},
                           "file": {"type": "string", "format": "binary"}},
        }, "encoding": {"file": {"contentType": "application/pdf"}}},
    }}},
)
async def upload_document(
    request: Request,
    idempotency_key: UUID = Header(alias="Idempotency-Key"),
    context: TenantContext = Depends(get_tenant_context),
    principal: Principal = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> DocumentUploadAccepted:
    """授權後收下新文件；202 表示已儲存並待處理，原文仍未發布。"""
    if not allows(context.role, "document.upload"):
        raise AuthError(403, "DOCUMENT_UPLOAD_FORBIDDEN", "沒有上傳文件的權限")
    if parse_options_header(request.headers.get("content-type", ""))[0] != b"multipart/form-data":
        raise AuthError(415, "UNSUPPORTED_MEDIA_TYPE", "上傳須使用 multipart/form-data")
    try:
        form = await MultiPartParser(
            request.headers, _bounded_upload_body(request),
            max_files=1, max_fields=1, max_part_size=4096,
        ).parse()
    except (MultiPartException, FormParserError) as exc:
        raise AuthError(422, "VALIDATION_ERROR", "multipart 請求資料不符規定") from exc

    try:
        title, file = form.get("title"), form.get("file")
        if not isinstance(title, str) or not isinstance(file, UploadFile):
            raise AuthError(422, "VALIDATION_ERROR", "須提供文件標題及 PDF 檔案")
        title = title.strip()
        if not title or len(title) > 255 or "\x00" in title:
            raise AuthError(422, "VALIDATION_ERROR", "文件標題不符規定")
        if file.content_type != "application/pdf":
            raise AuthError(415, "INVALID_PDF", "檔案媒體類型須為 application/pdf")
        return await run_in_threadpool(_store_upload, db, context, principal, idempotency_key, title, file)
    finally:
        await form.close()


@router.get("", response_model=DocumentList)
def list_documents(
    cursor: UUID | None = None,
    context: TenantContext = Depends(get_tenant_context),
    db: Session = Depends(get_db),
) -> DocumentList:
    """列出目前租戶可讀文件；成員與 ACL 篩選先於分頁，避免游標洩漏。"""
    query = f"""
        SELECT d.id, d.tenant_id, d.title, d.current_version, d.created_at
        {_ACCESS_JOINS}
        {_ACCESS_FILTER}
    """
    parameters = {"tenant_id": str(context.tenant_id),
                  "user_id": str(context.user_id)}
    if cursor is not None:
        query += " AND d.id > :cursor"
        parameters["cursor"] = str(cursor)
    rows = db.execute(text(query + " ORDER BY d.id LIMIT 51"), parameters).mappings().all()
    items = [DocumentMetadata.model_validate(row) for row in rows[:50]]
    return DocumentList(items=items, next_cursor=items[-1].id if len(rows) > 50 else None)


@router.get("/{document_id}", response_model=DocumentMetadata)
def get_document_metadata(
    document_id: UUID,
    context: TenantContext = Depends(get_tenant_context),
    db: Session = Depends(get_db),
) -> DocumentMetadata:
    """單筆文件只回 Metadata；無權限與不存在同樣回 404。"""
    row = db.execute(text(f"""
        SELECT d.id, d.tenant_id, d.title, d.current_version, d.created_at
        {_ACCESS_JOINS}
        {_ACCESS_FILTER}
        AND d.id = :document_id
    """), {"tenant_id": str(context.tenant_id), "document_id": str(document_id),
           "user_id": str(context.user_id)}).mappings().first()
    if row is None:
        raise AuthError(404, "DOCUMENT_NOT_FOUND", "文件不存在或無法存取")
    return DocumentMetadata.model_validate(row)


@router.post(
    "/{document_id}/versions", status_code=202, response_model=DocumentVersionUploadAccepted,
    responses={
        401: {"description": "尚未登入或工作階段失效"},
        403: {"description": "僅限具上傳資格與直接 ACL 的現任 Owner 可新增版本"},
        404: {"description": "租戶或文件不存在或無法存取"},
        409: {"description": "冪等鍵衝突或版本狀態不允許此操作"},
        413: {"description": "PDF 或 multipart 請求超過大小限制"},
        415: {"description": "媒體類型或 PDF 檔頭不符"},
        422: {"description": "請求資料不符規定或夾帶未允許欄位"},
        503: {"description": "目前無法確認文件已儲存，可使用相同冪等鍵重試對帳"},
    },
    openapi_extra={"requestBody": {"required": True, "content": {
        "multipart/form-data": {"schema": {
            "type": "object", "required": ["file"], "additionalProperties": False,
            "properties": {"file": {"type": "string", "format": "binary"}},
        }, "encoding": {"file": {"contentType": "application/pdf"}}},
    }}},
)
async def upload_document_version(
    document_id: UUID,
    request: Request,
    idempotency_key: UUID = Header(alias="Idempotency-Key"),
    context: TenantContext = Depends(get_tenant_context),
    principal: Principal = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> DocumentVersionUploadAccepted:
    """上傳既有文件的新版本；不變更原標題、ACL 與目前發布版，202 不代表已發布。"""
    if parse_options_header(request.headers.get("content-type", ""))[0] != b"multipart/form-data":
        raise AuthError(415, "UNSUPPORTED_MEDIA_TYPE", "上傳須使用 multipart/form-data")
    try:
        form = await MultiPartParser(
            request.headers, _bounded_upload_body(request),
            max_files=1, max_fields=0, max_part_size=4096,
        ).parse()
    except (MultiPartException, FormParserError) as exc:
        raise AuthError(422, "VALIDATION_ERROR", "multipart 請求資料不符規定") from exc

    try:
        file = form.get("file")
        if set(form.keys()) != {"file"} or not isinstance(file, UploadFile):
            raise AuthError(422, "VALIDATION_ERROR", "新版上傳僅接受單一 PDF 檔案欄位")
        if file.content_type != "application/pdf":
            raise AuthError(415, "INVALID_PDF", "檔案媒體類型須為 application/pdf")
        return await run_in_threadpool(
            _store_version_upload, db, context, principal, document_id, idempotency_key, file,
        )
    finally:
        await form.close()


@router.get("/{document_id}/status", response_model=DocumentStatus)
def get_document_status(
    document_id: UUID,
    version_id: UUID | None = None,
    context: TenantContext = Depends(get_tenant_context),
    principal: Principal = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> DocumentStatus:
    """透過受控發布視圖查詢版本與發布資訊；build 識別僅回傳給合格 Owner。"""
    try:
        row = _run_transaction(db, """
            SELECT * FROM document_publication.get_document_status_info(
                :tenant, :actor, :session, :document_id, :version_id
            )
        """, {
            "tenant": context.tenant_id,
            "actor": principal.user_id,
            "session": principal.session_id,
            "document_id": document_id,
            "version_id": version_id,
        })
    except SessionUnauthorized as exc:
        raise AuthError(401, "UNAUTHORIZED", "尚未登入或工作階段已失效") from exc
    except DocumentNotFound as exc:
        raise AuthError(404, "DOCUMENT_NOT_FOUND", "文件不存在或無法存取") from exc
    except DBAPIError as exc:
        raise AuthError(503, "DOCUMENT_STATUS_UNAVAILABLE", "目前無法查詢文件狀態") from exc
    return DocumentStatus(
        document_id=document_id,
        current_version=row["current_version"],
        latest_version=row["latest_version"],
        storage_status=row["storage_status"],
        indexing_status=row["indexing_status"],
        publication_revision=row["publication_revision"],
        published_build_id=row["published_build_id"],
        publishable_build_id=row["publishable_build_id"],
    )


@router.post(
    "/{document_id}/versions/{version_id}/publish",
    status_code=200,
    response_model=DocumentPublishResult,
    responses={
        401: {"description": "尚未登入或工作階段失效"},
        403: {"description": "僅限具上傳資格與直接 ACL 的現任 Owner 可發布"},
        404: {"description": "租戶、文件或版本不存在或無法存取"},
        409: {"description": "目標建置不符、未就緒或發布 revision 衝突"},
        422: {"description": "請求資料不符規定或夾帶未允許欄位"},
        503: {"description": "發布狀態無法確認，請先核對目前發布狀態再重試"},
    },
)
def publish_document_version(
    document_id: UUID,
    version_id: UUID,
    payload: PublishDocumentRequest,
    context: TenantContext = Depends(get_tenant_context),
    principal: Principal = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> DocumentPublishResult:
    """由現任合格 Owner 原子切換固定發布關聯與目前版本；不接受外部來源宣告。"""
    try:
        row = _run_transaction(db, """
            SELECT * FROM document_publication.publish(
                :tenant, :actor, :session, :document_id, :version_id,
                :build_id, :expected_revision
            )
        """, {
            "tenant": context.tenant_id,
            "actor": principal.user_id,
            "session": principal.session_id,
            "document_id": document_id,
            "version_id": version_id,
            "build_id": payload.build_id,
            "expected_revision": payload.expected_publication_revision,
        })
    except SessionUnauthorized as exc:
        raise AuthError(401, "UNAUTHORIZED", "尚未登入或工作階段已失效") from exc
    except DocumentNotFound as exc:
        raise AuthError(404, "DOCUMENT_NOT_FOUND", "文件不存在或無法存取") from exc
    except (ActionForbidden, UploadForbidden) as exc:
        raise AuthError(403, "DOCUMENT_PUBLISH_FORBIDDEN", "沒有發布此文件的權限") from exc
    except IdempotencyConflict as exc:
        raise AuthError(409, "PUBLICATION_CONFLICT", "目標建置或發布版本狀態衝突") from exc
    except DBAPIError as exc:
        raise AuthError(503, "DOCUMENT_PUBLISH_UNAVAILABLE", "目前無法確認發布結果") from exc
    return DocumentPublishResult(**row)
