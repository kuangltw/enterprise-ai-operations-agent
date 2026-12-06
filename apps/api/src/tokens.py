"""僅簽發短效使用者 JWT；租戶與權限須於請求時查詢資料庫。"""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from uuid import UUID

import jwt

_ISSUER = "agent-api"
_AUDIENCE = "agent-web"
_LIFETIME = timedelta(minutes=15)
# iat 允許落在「未來」的上限（秒）。簽發時 iat 截到整秒，若之後主機實際時鐘倒退（WSL2 實測約每
# 32.5 秒倒退約 1.15 秒；正式主機 NTP 步進校時也可能發生），PyJWT 預設會把剛簽發的 token 判為
# 「尚未生效」而回 401。此值只放寬 iat，不放寬 exp／nbf（兩者維持零容許），也不延長 token 壽命；
# 屬專案容許值，不能保證涵蓋任意幅度的校時，超過仍封閉失敗。
_IAT_CLOCK_SKEW_SECONDS = 5


@dataclass(frozen=True)
class IssuedToken:
    """簽發結果與到期時間；憑證須依機密資料處理。"""

    token: str
    expires_at: datetime


@dataclass(frozen=True)
class TokenClaims:
    """已通過 JWT 驗證的宣告；尚須查核資料庫工作階段。"""

    user_id: UUID
    session_id: UUID
    expires_at: datetime


def issue_access_token(user_id: UUID, session_id: UUID, signing_key: str) -> IssuedToken:
    """由可信任的登入流程提供使用者與工作階段 ID。"""
    if len(signing_key.encode("utf-8")) < 32:
        raise ValueError("JWT 簽章金鑰長度不足")
    now = datetime.now(timezone.utc).replace(microsecond=0)
    expires_at = now + _LIFETIME
    payload = {
        "iss": _ISSUER,
        "aud": _AUDIENCE,
        "sub": str(user_id),
        "jti": str(session_id),
        "iat": now,
        "exp": expires_at,
    }
    return IssuedToken(jwt.encode(payload, signing_key, algorithm="HS256"), expires_at)


def _now_epoch() -> float:
    """目前 UTC epoch 秒；獨立成函式以便測試控制自訂 iat 檢查所用的時鐘。"""
    return datetime.now(timezone.utc).timestamp()


def verify_access_token(token: str, signing_key: str) -> TokenClaims | None:
    """固定演算法與必要宣告；驗證成功仍須檢查使用者及 Session 狀態。

    iat 由本函式自行檢查（PyJWT 的 iat 檢查關閉，其餘宣告與 exp／nbf 零容許不變）：
    簽章與既有宣告都通過後，iat 必須為整數（拒絕 bool／浮點數／字串，不強制轉型）、
    不晚於目前時間加 `_IAT_CLOCK_SKEW_SECONDS`，且不晚於 exp。任一不符回傳 None（封閉失敗）。
    """
    try:
        payload = jwt.decode(
            token,
            signing_key,
            algorithms=["HS256"],
            audience=_AUDIENCE,
            issuer=_ISSUER,
            options={"require": ["iss", "aud", "sub", "jti", "iat", "exp"], "verify_iat": False},
        )
        iat, exp = payload["iat"], payload["exp"]
        if type(iat) is not int or type(exp) is not int:
            return None
        if iat > _now_epoch() + _IAT_CLOCK_SKEW_SECONDS or iat > exp:
            return None
        return TokenClaims(
            user_id=UUID(payload["sub"]),
            session_id=UUID(payload["jti"]),
            expires_at=datetime.fromtimestamp(payload["exp"], timezone.utc),
        )
    except (jwt.InvalidTokenError, ValueError, TypeError, OverflowError):
        return None
