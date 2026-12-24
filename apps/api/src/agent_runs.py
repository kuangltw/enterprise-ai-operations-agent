"""Agent 執行 API：建立、查詢、列表與取消（M3 規格 §7）。

API 只登錄工作與讀取結果，不呼叫模型或 ERP，也不持有 ERP 密鑰。授權由 Migration 0026 的函式在資料庫內執行；
有文件來源的結果另以目前工作階段逐一重驗來源，任一失效即視同不存在。
"""

from datetime import datetime
import hashlib
import json
from typing import Any, Literal
import unicodedata
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Response
from pydantic import BaseModel, ConfigDict, Field, StrictInt, StrictStr
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from .auth import AuthError, Principal, get_current_user, get_db
from .document_uploads import ActionForbidden, DocumentNotFound, KnowledgeContextChanged, SessionUnauthorized
from .knowledge_auth import ChunkAuthorizationRef, verify_query_chunks
from .knowledge_ask import KnowledgeCitation
from .role_policy import allows
from .tenant_context import TenantContext, get_tenant_context

router = APIRouter(prefix="/api/v1/agent/runs", tags=["營運助理"])

MAX_WAREHOUSES = 20
RunStatus = Literal["queued", "running", "completed", "failed", "cancelled"]
Intent = Literal["knowledge", "stock_status", "sales_summary", "open_orders", "replenishment", "unsupported"]

_ERRORS = {
    "P1204": (404, "RESOURCE_NOT_FOUND", "找不到指定的租戶、倉庫或執行紀錄"),
    "P1205": (403, "FORBIDDEN", "沒有執行此操作的權限"),
    "P1206": (401, "UNAUTHORIZED", "尚未登入或工作階段已失效"),
    "P1208": (409, "IDEMPOTENCY_CONFLICT", "此冪等鍵已用於不同內容"),
    "P1209": (429, "TOO_MANY_ACTIVE_RUNS", "最多同時進行 2 個提問，請等候完成或先取消"),
    "P1212": (422, "TOO_MANY_WAREHOUSES", "已授權的倉庫超過 20 個，請指定要查詢的倉庫"),
}
_FAILURES = {
    "AUTHORIZATION_REVOKED": "處理期間登入或權限已變更，請重新登入後再試一次。",
    "NO_WAREHOUSE_ACCESS": "您沒有任何倉庫的查詢權限，請聯絡管理者。",
    "ERP_WAREHOUSE_UNAVAILABLE": "ERP 找不到或無法提供此倉庫的資料，請聯絡管理者。",
    "ERP_UNAVAILABLE": "ERP 暫時無法使用，請稍後再試。",
    "RESULT_TOO_LARGE": "符合的商品超過 500 項，請縮小倉庫範圍或指定商品代碼。",
    "MODEL_UNAVAILABLE": "AI 模型暫時無法使用，請稍後再試。",
    "MODEL_CONTRACT_VIOLATION": "無法判斷問題內容，請換個方式描述，並填寫完整的商品代碼。",
    "KNOWLEDGE_UNAVAILABLE": "知識庫暫時無法使用，請稍後再試。",
    "KNOWLEDGE_CONTEXT_CHANGED": "處理期間文件已變更，請再試一次。",
    "KNOWLEDGE_QUERY_INVALID": "問題過長，請縮短後再試一次。",
    "RUN_TIMEOUT": "處理時間超過上限，請縮小範圍後再試。",
    "QUEUE_TIMEOUT": "等候處理的時間過長，請稍後再試。",
    "WORKER_LOST": "處理程序中斷，請再試一次。",
}
_FAILURE_DEFAULT = "處理時發生錯誤，請稍後再試。"


class RunContext(BaseModel):
    """查詢範圍；只取自畫面欄位，模型無法變更。"""

    model_config = ConfigDict(extra="forbid")

    warehouse_codes: list[StrictStr] | None = Field(default=None, min_length=1, max_length=MAX_WAREHOUSES)
    period_days: StrictInt = Field(default=30, ge=7, le=90)


class RunCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    message: str = Field(min_length=1, max_length=1000)
    context: RunContext = Field(default_factory=RunContext)


class RunAccepted(BaseModel):
    run_id: UUID
    status: RunStatus
    created_at: datetime


class RunSummary(RunAccepted):
    message: str
    intent: Intent | None


class RunList(BaseModel):
    items: list[RunSummary]


class RunCancelled(BaseModel):
    run_id: UUID
    status: RunStatus


class RunStep(BaseModel):
    name: str
    status: Literal["running", "completed", "failed"]
    duration_ms: int | None


class RunError(BaseModel):
    code: str
    message: str
    warehouse_code: str | None


class RunItem(BaseModel):
    """單一倉庫商品的結果；依問題類型填入欄位，數量為三位小數字串，null 代表不適用或無法計算。"""

    warehouse_code: str
    sku: str
    name: str
    unit: str
    row_version: int | None = None
    on_hand: str | None = None
    reserved: str | None = None
    backordered: str | None = None
    available: str | None = None
    quantity: str | None = None
    average_daily_sales: str | None = None
    open_quantity: str | None = None
    order_count: int | None = None
    decision: Literal["replenish", "no_action", "insufficient_data", "policy_inconsistent"] | None = None
    inventory_position: str | None = None
    reorder_point: str | None = None
    raw_quantity: str | None = None
    suggested_quantity: str | None = None
    warnings: list[str] = []
    open_incoming: str | None = None
    sold_quantity: str | None = None
    supplier_name: str | None = None
    lead_time_days: int | None = None
    safety_stock: str | None = None
    target_stock: str | None = None
    moq: str | None = None
    pack_size: str | None = None


class RunDetail(RunSummary):
    """執行狀態與結果；`explanation` 可能由模型產生，前端須以純文字呈現。"""

    warehouse_codes: list[str]
    period_days: int
    cancel_requested: bool
    finished_at: datetime | None
    explanation: str | None = None
    explanation_source: Literal["model", "template", "knowledge"] | None = None
    as_of: str | None = None
    items: list[RunItem] = []
    missing_skus: list[str] = []
    citations: list[KnowledgeCitation] = []
    evidence_status: Literal["supported", "insufficient"] | None = None
    language_mismatch: bool = False
    steps: list[RunStep]
    error: RunError | None


def _call(db: Session, statement: str, **parameters: Any) -> list[dict[str, Any]]:
    """執行受控函式並提交；已知錯誤轉成固定回應，其餘由全域處理回 503。"""
    try:
        rows = [dict(row) for row in db.execute(text(statement), parameters).mappings()]
        db.commit()
        return rows
    except DBAPIError as error:
        db.rollback()
        known = _ERRORS.get(getattr(error.orig, "sqlstate", ""))
        if known:
            raise AuthError(*known) from None
        raise


_login_checked = False


def _require_api_login(db: Session) -> None:
    """API 登入若同時是 Worker 成員，就能領取並寫入任何人的執行；部署錯誤時停用此功能。"""
    global _login_checked
    if _login_checked:
        return
    if _call(db, "SELECT pg_has_role(session_user, 'agent_run_worker', 'MEMBER') AS is_worker")[0]["is_worker"]:
        raise AuthError(503, "AGENT_UNAVAILABLE", "營運助理尚未就緒")
    _login_checked = True


def agent_context(
    response: Response, context: TenantContext = Depends(get_tenant_context), db: Session = Depends(get_db),
) -> TenantContext:
    """所有端點共用的前置檢查；結果含業務資料，禁止快取。"""
    response.headers["Cache-Control"] = "no-store"
    if not (allows(context.role, "inventory.read") and allows(context.role, "knowledge.ask")):
        raise AuthError(403, "FORBIDDEN", "沒有執行此操作的權限")
    _require_api_login(db)
    return context


def _identity(context: TenantContext, principal: Principal) -> dict[str, UUID]:
    return {"t": context.tenant_id, "u": principal.user_id, "s": principal.session_id}


def _request_hash(message: str, warehouses: list[str] | None, period_days: int) -> str:
    """與倉庫順序、重複無關；未指定倉庫與指定全部倉庫視為不同請求。"""
    canonical = json.dumps([message, warehouses, period_days], ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _sources_are_valid(db: Session, identity: dict[str, UUID], refs: list[dict[str, Any]]) -> bool:
    """以目前工作階段重驗送入模型的全部來源；撤權與改版無法區分，一律視為失效。"""
    if not refs:
        return True
    try:
        verify_query_chunks(db, identity["t"], identity["u"], identity["s"], [
            ChunkAuthorizationRef(UUID(ref["version_id"]), ref["chunk_index"], UUID(ref["build_id"]),
                                  ref["publication_revision"], UUID(ref["point_id"])) for ref in refs], strict_all=True)
        return True
    except (DocumentNotFound, KnowledgeContextChanged, ActionForbidden):
        return False
    except SessionUnauthorized:
        raise AuthError(*_ERRORS["P1206"]) from None


def _steps(events: list[dict[str, Any]]) -> list[RunStep]:
    """合併同一步驟的開始與結束事件，保留執行順序。"""
    steps: dict[str, RunStep] = {}
    for event in events:
        status = "running" if event["type"] == "started" else event["type"]
        steps[event["name"]] = RunStep(name=event["name"], status=status, duration_ms=event["duration_ms"])
    return list(steps.values())


@router.post("", status_code=202, response_model=RunAccepted, summary="送出營運問題", responses={
    401: {"description": "尚未登入或工作階段已失效"}, 403: {"description": "沒有查詢權限或缺少 Cookie CSRF 標頭"},
    404: {"description": "租戶不存在，或指定了未授權的倉庫"}, 409: {"description": "冪等鍵已用於不同內容"},
    422: {"description": "請求不符規定"}, 429: {"description": "未完成的提問已達上限"}, 503: {"description": "服務暫時無法使用"}})
def create_run(
    payload: RunCreate, idempotency_key: UUID = Header(alias="Idempotency-Key"),
    context: TenantContext = Depends(agent_context), principal: Principal = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> RunAccepted:
    """登錄問題後立即回覆；同一冪等鍵與內容會回傳同一次執行。"""
    message = unicodedata.normalize("NFC", payload.message).strip()
    warehouses = payload.context.warehouse_codes
    # 正規化可能使字數變多，因此須再檢查一次；孤立代理字元與 NUL 無法存入 PostgreSQL，也先以 422 拒絕。
    if not 1 <= len(message) <= 1000 or any("\x00" in value or not _encodable(value) for value in (message, *(warehouses or ()))):
        raise AuthError(422, "VALIDATION_ERROR", "請求資料不符規定")
    if warehouses is not None:
        warehouses = sorted(set(warehouses))
    row = _call(db, "SELECT * FROM agent_ops.create_run(:t, :u, :s, :request, :hash, :message, CAST(:warehouses AS text[]), :period)",
                **_identity(context, principal), request=idempotency_key, message=message, warehouses=warehouses,
                hash=_request_hash(message, warehouses, payload.context.period_days), period=payload.context.period_days)[0]
    return RunAccepted(run_id=row["run_id"], status=row["run_status"], created_at=row["run_created_at"])


def _encodable(value: str) -> bool:
    try:
        value.encode("utf-8")
        return True
    except UnicodeEncodeError:
        return False


@router.get("", response_model=RunList, summary="列出自己最近的提問", responses={
    401: {"description": "尚未登入或工作階段已失效"}, 404: {"description": "租戶不存在或無法存取"}})
def list_runs(
    context: TenantContext = Depends(agent_context), principal: Principal = Depends(get_current_user), db: Session = Depends(get_db),
) -> RunList:
    """最多 20 筆，只含問題與狀態；結果須以單筆查詢取得，因為讀取前要重新驗權。"""
    rows = _call(db, "SELECT * FROM agent_ops.list_runs(:t, :u, :s)", **_identity(context, principal))
    return RunList(items=[RunSummary(run_id=row["run_id"], status=row["run_status"], message=row["message"],
                                     intent=row["intent"], created_at=row["created_at"]) for row in rows])


@router.get("/{run_id}", response_model=RunDetail, summary="查詢提問的狀態與結果", responses={
    401: {"description": "尚未登入或工作階段已失效"}, 404: {"description": "不存在、不屬於自己，或已失去倉庫或文件權限"}})
def get_run(
    run_id: UUID, context: TenantContext = Depends(agent_context), principal: Principal = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> RunDetail:
    """每次讀取都重新檢查倉庫與引用文件的權限。"""
    identity = _identity(context, principal)
    rows = _call(db, "SELECT * FROM agent_ops.get_run(:t, :u, :s, :run)", **identity, run=run_id)
    if not rows or not _sources_are_valid(db, identity, rows[0]["source_refs"]):
        raise AuthError(*_ERRORS["P1204"])
    row = rows[0]
    error = None
    if row["error_code"]:
        error = RunError(code=row["error_code"], message=_FAILURES.get(row["error_code"], _FAILURE_DEFAULT),
                         warehouse_code=row["error_warehouse"])
    return RunDetail(run_id=row["run_id"], status=row["run_status"], message=row["message"], intent=row["intent"],
                     created_at=row["created_at"], finished_at=row["finished_at"], warehouse_codes=row["warehouse_codes"],
                     period_days=row["period_days"], cancel_requested=row["cancel_requested"], steps=_steps(row["events"]),
                     error=error, **(row["result"] or {}))


@router.post("/{run_id}/cancel", response_model=RunCancelled, summary="要求取消提問", responses={
    401: {"description": "尚未登入或工作階段已失效"}, 404: {"description": "不存在或不屬於自己"}})
def cancel_run(
    run_id: UUID, context: TenantContext = Depends(agent_context), principal: Principal = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> RunCancelled:
    """排隊中立即取消；執行中於下一個步驟前停止；已結束者不變。"""
    rows = _call(db, "SELECT * FROM agent_ops.cancel_run(:t, :u, :s, :run)", **_identity(context, principal), run=run_id)
    if not rows:
        raise AuthError(*_ERRORS["P1204"])
    return RunCancelled(run_id=run_id, status=rows[0]["run_status"])
