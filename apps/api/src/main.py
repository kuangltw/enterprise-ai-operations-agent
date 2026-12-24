"""FastAPI 入口：身分、租戶與受 ACL 保護的文件中繼資料。"""
from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from uuid import UUID, uuid4

from .db import engine
from .auth import AuthError, router as auth_router
from .documents import router as document_router
from .knowledge_search import router as knowledge_router
from . import knowledge_ask  # noqa: F401  於共用 knowledge router 註冊 /ask
from .tenants import router as tenant_router
from .agent_runs import router as agent_router

app = FastAPI(title="Enterprise AI Operations Agent API", version="0.1.0")
app.include_router(auth_router)
app.include_router(tenant_router)
app.include_router(document_router)
app.include_router(knowledge_router)
app.include_router(agent_router)


@app.exception_handler(AuthError)
def auth_error_handler(request: Request, exc: AuthError) -> JSONResponse:
    return error_response(request, exc.status_code, exc.code, exc.message)


@app.exception_handler(SQLAlchemyError)
def sqlalchemy_error_handler(request: Request, exc: SQLAlchemyError) -> JSONResponse:
    # 保護 get_db 依賴建立階段或未明確映射之資料庫失聯，一律以去識別 503 回應。
    return error_response(request, 503, "SERVICE_UNAVAILABLE", "服務暫時無法使用")


def error_response(request: Request, status_code: int, code: str, message: str) -> JSONResponse:
    # 以統一錯誤格式回應呼叫端，並處理請求追蹤識別。
    # 端點已為本請求產生並記錄 trace_id 時沿用，使錯誤回應可對應同一筆日誌。
    trace_id = getattr(request.state, "trace_id", None)
    if trace_id is None:
        request_id = request.headers.get("X-Request-ID", "")
        try:
            trace_id = str(UUID(request_id))
        except ValueError:
            trace_id = str(uuid4())
    return JSONResponse(
        status_code=status_code,
        content={"error": {"code": code, "message": message,
                           "details": {}, "trace_id": trace_id}},
    )


@app.exception_handler(RequestValidationError)
def validation_error_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
    # 不直接回傳驗證例外內容，以固定訊息回應不符規格的請求。
    return error_response(request, 422, "VALIDATION_ERROR", "請求資料不符規定")

@app.get("/health/live", tags=["健康檢查"])
def liveness() -> dict[str, str]:
    return {"status": "ok", "service": "agent-api"}

@app.get("/health/ready", tags=["健康檢查"])
def readiness() -> dict[str, str]:
    try:
        with engine.connect() as connection:
            connection.execute(text("SELECT 1"))
    except SQLAlchemyError as exc:
        raise HTTPException(status_code=503, detail="資料庫尚未就緒") from exc
    return {"status": "ready", "service": "agent-api"}
