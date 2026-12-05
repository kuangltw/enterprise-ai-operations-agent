"""登入、工作階段撤銷與目前使用者查詢。"""

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Iterator
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, Request, Response, Security, status
from fastapi.security import APIKeyCookie, HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session
from redis.exceptions import RedisError

from .db import engine
from .passwords import hash_password, verify_password
from .rate_limit import LoginRateLimiter, get_login_limiter
from .settings import settings
from .tokens import IssuedToken, issue_access_token, verify_access_token

router = APIRouter(prefix="/api/v1/auth", tags=["身分驗證"])
_DUMMY_HASH = hash_password("synthetic-dummy-password")
_bearer = HTTPBearer(auto_error=False)
_COOKIE = "__Secure-agent-session"
_COOKIE_PATH = "/api/v1"
_browser_session = APIKeyCookie(name=_COOKIE, scheme_name="BrowserSession", auto_error=False)
_SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}


class AuthError(Exception):
    """供 API 錯誤處理器使用的 HTTP 狀態、錯誤代碼及公開訊息。"""
    def __init__(self, status_code: int, code: str, message: str):
        self.status_code = status_code
        self.code = code
        self.message = message


class LoginRequest(BaseModel):
    email: str = Field(min_length=3, max_length=255)
    password: str = Field(min_length=1, max_length=1024)


class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "Bearer"
    expires_at: datetime


class MeResponse(BaseModel):
    id: UUID
    email: str


@dataclass(frozen=True)
class Principal:
    """經憑證及資料庫工作階段查核後取得的使用者身分。"""
    user_id: UUID
    session_id: UUID
    email: str


def get_db() -> Iterator[Session]:
    """提供請求範圍的資料庫 Session；離開依賴生命週期時關閉。"""
    with Session(engine) as db:
        yield db


def get_signing_key() -> str:
    """拒絕缺漏、預設占位值或長度不足的簽章設定；以 503 表示服務未就緒。"""
    key = settings.jwt_signing_key
    if not key or key.startswith("change-") or len(key.encode("utf-8")) < 32:
        raise AuthError(503, "AUTH_UNAVAILABLE", "身分驗證服務尚未就緒")
    return key


def get_current_user(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Security(_bearer),
    session_cookie: str | None = Security(_browser_session),
    db: Session = Depends(get_db),
    signing_key: str = Depends(get_signing_key),
) -> Principal:
    """驗證憑證及資料庫工作階段；顯式 Authorization 優先於 Cookie。"""
    if "authorization" in request.headers:
        token = credentials.credentials if credentials is not None else ""
    else:
        token = session_cookie or ""
        if token and request.method not in _SAFE_METHODS:
            require_session_header(request)
    if not token or " " in token:
        raise AuthError(401, "UNAUTHENTICATED", "請先登入")
    claims = verify_access_token(token, signing_key)
    if claims is None:
        raise AuthError(401, "UNAUTHENTICATED", "登入憑證無效")
    try:
        row = db.execute(text("""
            SELECT u.id, u.email FROM users AS u
            JOIN sessions AS s ON s.user_id = u.id
            WHERE u.id = :user_id AND u.status = 'active'
              AND s.id = :session_id AND s.revoked_at IS NULL
              AND s.expires_at > :now
        """), {"user_id": str(claims.user_id), "session_id": str(claims.session_id),
               "now": datetime.now(timezone.utc)}).mappings().first()
    except SQLAlchemyError as exc:
        try:
            db.rollback()
        except SQLAlchemyError:
            pass
        raise AuthError(503, "AUTH_UNAVAILABLE", "身分驗證服務尚未就緒") from exc
    if row is None:
        raise AuthError(401, "UNAUTHENTICATED", "登入工作階段已失效")
    return Principal(claims.user_id, claims.session_id, row["email"])


def require_session_header(request: Request) -> None:
    """跨來源瀏覽器須經 CORS 預檢才能送出此標頭；API 採同來源部署。"""
    if request.headers.get("X-Session-Request") != "1":
        raise AuthError(403, "FORBIDDEN", "缺少瀏覽器工作階段標頭")


def authenticate(body: LoginRequest, request: Request, db: Session,
                 signing_key: str, limiter: LoginRateLimiter) -> IssuedToken:
    """驗證帳密與速率限制，提交可撤銷的工作階段後才回傳憑證。"""
    email = body.email.strip().lower()
    address = request.client.host if request.client else "unknown"
    try:
        allowed = limiter.allow(address, email, signing_key)
    except RedisError as exc:
        raise AuthError(503, "AUTH_UNAVAILABLE", "身分驗證服務尚未就緒") from exc
    if not allowed:
        raise AuthError(429, "LOGIN_RATE_LIMITED", "登入嘗試過於頻繁")
    if not email or " " in email or "@" not in email:
        raise AuthError(401, "INVALID_CREDENTIALS", "帳號或密碼錯誤")
    try:
        rows = db.execute(text("""
            SELECT id, password_hash, status FROM users
            WHERE lower(email) = :email LIMIT 2
        """), {"email": email}).mappings().all()
    except SQLAlchemyError as exc:
        try:
            db.rollback()
        except SQLAlchemyError:
            pass
        raise AuthError(503, "AUTH_UNAVAILABLE", "身分驗證服務尚未就緒") from exc
    stored_hash = rows[0]["password_hash"] if len(rows) == 1 else _DUMMY_HASH
    if not verify_password(body.password, stored_hash) or len(rows) != 1 or rows[0]["status"] != "active":
        raise AuthError(401, "INVALID_CREDENTIALS", "帳號或密碼錯誤")

    user_id = UUID(str(rows[0]["id"]))
    session_id = uuid4()
    issued = issue_access_token(user_id, session_id, signing_key)
    try:
        db.execute(text("""
            INSERT INTO sessions (id, user_id, expires_at)
            VALUES (:id, :user_id, :expires_at)
        """), {"id": str(session_id), "user_id": str(user_id),
               "expires_at": issued.expires_at})
        db.commit()
    except SQLAlchemyError as exc:
        try:
            db.rollback()
        except SQLAlchemyError:
            pass
        raise AuthError(503, "AUTH_UNAVAILABLE", "身分驗證服務尚未就緒") from exc
    return issued


@router.post("/login", response_model=TokenResponse)
def login(body: LoginRequest, request: Request, response: Response, db: Session = Depends(get_db),
          signing_key: str = Depends(get_signing_key),
          limiter: LoginRateLimiter = Depends(get_login_limiter)) -> TokenResponse:
    """為 Bearer 用戶端簽發短效憑證。"""
    issued = authenticate(body, request, db, signing_key, limiter)
    response.headers["Cache-Control"] = "no-store"
    return TokenResponse(access_token=issued.token, expires_at=issued.expires_at)


@router.post("/session", status_code=status.HTTP_204_NO_CONTENT)
def login_browser(body: LoginRequest, request: Request, response: Response,
                  db: Session = Depends(get_db), signing_key: str = Depends(get_signing_key),
                  limiter: LoginRateLimiter = Depends(get_login_limiter)) -> None:
    """以瀏覽器專用 Cookie 傳回同一種工作階段憑證。"""
    require_session_header(request)
    issued = authenticate(body, request, db, signing_key, limiter)
    response.headers["Cache-Control"] = "no-store"
    response.set_cookie(_COOKIE, issued.token, expires=issued.expires_at, path=_COOKIE_PATH,
                        secure=True, httponly=True, samesite="strict")


@router.get("/me", response_model=MeResponse)
def me(response: Response, principal: Principal = Depends(get_current_user)) -> MeResponse:
    # 回傳已驗證的身分，並禁止快取包含使用者資訊的回應。
    response.headers["Cache-Control"] = "no-store"
    return MeResponse(id=principal.user_id, email=principal.email)


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT)
def logout(request: Request, response: Response, principal: Principal = Depends(get_current_user),
           db: Session = Depends(get_db)) -> None:
    """先提交撤銷，成功後才通知瀏覽器清除 Cookie。

    應用與資料庫的時鐘可能不同；撤銷時間以下限 created_at 保存，
    避免時間約束使仍有效的工作階段無法撤銷。
    """
    db.execute(text("""
        UPDATE sessions SET revoked_at = CASE
            WHEN created_at > :now THEN created_at ELSE :now END
        WHERE id = :session_id AND user_id = :user_id AND revoked_at IS NULL
    """), {"now": datetime.now(timezone.utc), "session_id": str(principal.session_id),
           "user_id": str(principal.user_id)})
    db.commit()
    if "authorization" not in request.headers:
        response.delete_cookie(_COOKIE, path=_COOKIE_PATH, secure=True, httponly=True, samesite="strict")
