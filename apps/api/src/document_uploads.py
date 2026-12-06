"""上傳交易與物件對帳。資料庫授權綁定單一世代，外部 I/O 不持資料庫鎖。"""

from dataclasses import dataclass
from hashlib import sha256
from uuid import UUID

from minio import Minio
from minio.error import MinioException
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session
from urllib3.exceptions import HTTPError

from .object_storage import MAX_PDF_BYTES, PreparedPdf, store_prepared_pdf, verify_stored_pdf


class UploadForbidden(PermissionError):
    """交易內重驗工作階段、租戶或成員資格失敗。"""


class IdempotencyConflict(ValueError):
    """預約身分、內容、ACL 或預期世代不符。"""


class StoredObjectMissing(FileNotFoundError):
    """物件尚無法驗證，呼叫者可用同一冪等鍵重新對帳。"""


class DocumentNotFound(LookupError):
    """租戶、文件或版本不存在，或呼叫者無存取權限。"""


class ActionForbidden(PermissionError):
    """文件可見，但呼叫者不具該操作所需的擁有者或角色資格。"""


class SessionUnauthorized(PermissionError):
    """交易內重驗使用者或工作階段已失效。"""


class KnowledgeContextChanged(ValueError):
    """知識查詢選定的發布版本、建置或授權於處理期間變更。"""


@dataclass(frozen=True)
class UploadRequest:
    """由已驗證的 API context 建立，包含 DB 重新授權及核對內容所需欄位。"""

    tenant_id: UUID
    user_id: UUID
    session_id: UUID
    request_id: UUID
    title: str
    pdf: PreparedPdf


@dataclass(frozen=True)
class VersionUploadRequest:
    """既有文件新版本的上傳請求，綁定目標文件與冪等鍵。"""

    tenant_id: UUID
    user_id: UUID
    session_id: UUID
    document_id: UUID
    request_id: UUID
    pdf: PreparedPdf


@dataclass(frozen=True)
class UploadAttempt:
    """一次提交的鍵與世代。只有首次確認提交的 put 授權可發送寫入。"""

    document_id: UUID
    version_id: UUID
    storage_key: str
    generation: UUID
    attempt_id: UUID | None
    action: str


@dataclass(frozen=True)
class VersionUploadAttempt:
    """既有文件新版本的單次提交鍵與世代，包含配置後的版本號。"""

    document_id: UUID
    version_id: UUID
    version: int
    storage_key: str
    generation: UUID
    attempt_id: UUID | None
    action: str


def _run_transaction(db: Session, statement: str, parameters: dict):
    """執行單一資料庫操作並提交；失敗回滾，將已知 SQLSTATE 轉為領域例外。"""
    # 外部物件 I/O 由呼叫端在交易之外執行。
    try:
        result = db.execute(text(statement), parameters)
        row = result.mappings().one()
        db.commit()
        return row
    except DBAPIError as exc:
        db.rollback()
        domain_error = {
            "P1201": UploadForbidden,
            "P1202": IdempotencyConflict,
            "P1203": StoredObjectMissing,
            "P1204": DocumentNotFound,
            "P1205": ActionForbidden,
            "P1206": SessionUnauthorized,
            "P1207": KnowledgeContextChanged,
        }.get(getattr(exc.orig, "sqlstate", None))
        if domain_error is not None:
            raise domain_error("上傳授權、狀態或世代驗證未通過") from exc
        raise
    except Exception:
        db.rollback()
        raise


def _scope(request: UploadRequest) -> dict:
    """集中傳遞租戶、操作者、工作階段及冪等識別供資料庫重驗。"""
    return {
        "tenant": request.tenant_id,
        "actor": request.user_id,
        "session": request.session_id,
        "request_id": request.request_id,
    }


def _validate_pdf_bytes(pdf: PreparedPdf) -> None:
    """檢查記憶體中的 PDF 大小、檔頭與 SHA-256 一致性。"""
    if (pdf.size != len(pdf.data) or pdf.size > MAX_PDF_BYTES
            or not pdf.data.startswith(b"%PDF-") or sha256(pdf.data).hexdigest() != pdf.sha256):
        raise ValueError("上傳 PDF 內容或雜湊不符")


def claim_upload(db: Session, request: UploadRequest, *, replace: UUID | None = None) -> UploadAttempt:
    """提交新 attempt 或取得對帳資訊。提交結果不明時不回傳 PUT 授權。"""
    if not request.title or len(request.title) > 255 or "\x00" in request.title:
        raise ValueError("上傳標題不符")
    _validate_pdf_bytes(request.pdf)
    row = _run_transaction(db, """
        SELECT * FROM upload_recovery.claim(:tenant, :actor, :session, :request_id,
                                             :title, :digest, :size, :replace)
    """, {**_scope(request), "title": request.title, "digest": request.pdf.sha256,
          "size": request.pdf.size, "replace": replace})
    return UploadAttempt(**row)


def claim_version_upload(
    db: Session, request: VersionUploadRequest, *, replace: UUID | None = None,
) -> VersionUploadAttempt:
    """預約既有文件的新版本或取得目標版本對帳資訊。"""
    _validate_pdf_bytes(request.pdf)
    row = _run_transaction(db, """
        SELECT * FROM upload_recovery.claim_version(:tenant, :actor, :session, :document_id,
                                                     :request_id, :digest, :size, :replace)
    """, {**_scope(request), "document_id": request.document_id, "digest": request.pdf.sha256,
          "size": request.pdf.size, "replace": replace})
    return VersionUploadAttempt(**row)


def finish_upload(
    db: Session,
    request: UploadRequest | VersionUploadRequest,
    attempt: UploadAttempt | VersionUploadAttempt,
    *,
    verified: bool,
) -> None:
    """重新授權並以版本、世代和 attempt 完成或記錄結果未明。"""
    _run_transaction(db, """
        SELECT upload_recovery.finish(:tenant, :actor, :session, :request_id,
                                      :version, :generation, :attempt, :verified)
    """, {**_scope(request), "version": attempt.version_id, "generation": attempt.generation,
          "attempt": attempt.attempt_id, "verified": verified})


def _execute_verified_upload(
    db: Session,
    client: Minio,
    bucket: str,
    request: UploadRequest | VersionUploadRequest,
    claim_fn,
):
    """共用的受控上傳與換鍵對帳流程；外部 MinIO I/O 不持有資料庫鎖。"""
    attempt = claim_fn(replace=None)
    pdf = request.pdf

    def verify(current) -> bool:
        return verify_stored_pdf(client, bucket, request.tenant_id, current.document_id,
                                 current.version_id, current.storage_key, pdf.sha256, pdf.size)

    if attempt.action == "verify":
        if verify(attempt):
            finish_upload(db, request, attempt, verified=True)
            return attempt
        if attempt.attempt_id is None:
            raise StoredObjectMissing("舊版已儲存物件不存在")
        attempt = claim_fn(replace=attempt.attempt_id)

    try:
        store_prepared_pdf(client, bucket, request.tenant_id, attempt.document_id,
                           attempt.version_id, pdf, attempt.storage_key)
    except (MinioException, HTTPError, OSError):
        # 即使 PUT 報錯，物件仍可能存在。未知結果後只在新世代寫入。
        if not verify(attempt):
            finish_upload(db, request, attempt, verified=False)
            raise
    else:
        if not verify(attempt):
            finish_upload(db, request, attempt, verified=False)
            raise StoredObjectMissing("無法驗證本次寫入")
    finish_upload(db, request, attempt, verified=True)
    return attempt


def store_document_upload(db: Session, client: Minio, bucket: str, request: UploadRequest) -> UploadAttempt:
    """確認完整 PDF 後提交儲存與索引工作。已領用鍵只讀回對帳，不直接重送 PUT。"""
    return _execute_verified_upload(
        db, client, bucket, request,
        lambda *, replace: claim_upload(db, request, replace=replace),
    )


def store_document_version_upload(
    db: Session, client: Minio, bucket: str, request: VersionUploadRequest,
) -> VersionUploadAttempt:
    """為既有文件儲存新版本 PDF 並登錄不可變解析工作，不變更文件標題、ACL 或目前發布版。"""
    return _execute_verified_upload(
        db, client, bucket, request,
        lambda *, replace: claim_version_upload(db, request, replace=replace),
    )
