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
class UploadAttempt:
    """一次提交的鍵與世代。只有首次確認提交的 put 授權可發送寫入。"""

    document_id: UUID
    version_id: UUID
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


def claim_upload(db: Session, request: UploadRequest, *, replace: UUID | None = None) -> UploadAttempt:
    """提交新 attempt 或取得對帳資訊。提交結果不明時不回傳 PUT 授權。"""
    pdf = request.pdf
    if (not request.title or len(request.title) > 255 or "\x00" in request.title
            or pdf.size != len(pdf.data) or pdf.size > MAX_PDF_BYTES
            or not pdf.data.startswith(b"%PDF-") or sha256(pdf.data).hexdigest() != pdf.sha256):
        raise ValueError("上傳標題或 PDF 內容不符")
    row = _run_transaction(db, """
        SELECT * FROM upload_recovery.claim(:tenant, :actor, :session, :request_id,
                                             :title, :digest, :size, :replace)
    """, {**_scope(request), "title": request.title, "digest": pdf.sha256, "size": pdf.size,
          "replace": replace})
    return UploadAttempt(**row)


def finish_upload(db: Session, request: UploadRequest, attempt: UploadAttempt, *, verified: bool) -> None:
    """重新授權並以版本、世代和 attempt 完成或記錄結果未明。"""
    _run_transaction(db, """
        SELECT upload_recovery.finish(:tenant, :actor, :session, :request_id,
                                      :version, :generation, :attempt, :verified)
    """, {**_scope(request), "version": attempt.version_id, "generation": attempt.generation,
          "attempt": attempt.attempt_id, "verified": verified})


def store_document_upload(db: Session, client: Minio, bucket: str, request: UploadRequest) -> UploadAttempt:
    """確認完整 PDF 後提交儲存與索引工作。已領用鍵只讀回對帳，不直接重送 PUT。"""
    attempt = claim_upload(db, request)
    pdf = request.pdf

    def verify(current: UploadAttempt) -> bool:
        return verify_stored_pdf(client, bucket, request.tenant_id, current.document_id,
                                 current.version_id, current.storage_key, pdf.sha256, pdf.size)

    if attempt.action == "verify":
        if verify(attempt):
            finish_upload(db, request, attempt, verified=True)
            return attempt
        if attempt.attempt_id is None:
            raise StoredObjectMissing("舊版已儲存物件不存在")
        attempt = claim_upload(db, request, replace=attempt.attempt_id)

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
