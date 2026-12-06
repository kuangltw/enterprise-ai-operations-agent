"""JWT 簽發與驗證安全邊界。"""

from datetime import datetime, timedelta, timezone
from uuid import uuid4

import jwt

from src.tokens import issue_access_token, verify_access_token

SECRET = "synthetic-test-only-" * 3


def test_token_round_trip_and_wrong_key():
    user_id, session_id = uuid4(), uuid4()
    issued = issue_access_token(user_id, session_id, SECRET)

    claims = verify_access_token(issued.token, SECRET)
    assert claims is not None
    assert claims.user_id == user_id
    assert claims.session_id == session_id
    assert claims.expires_at == issued.expires_at
    assert verify_access_token(issued.token, "different-test-key-" * 3) is None


def test_expired_token_is_rejected():
    expired = jwt.encode(
        {"iss": "agent-api", "aud": "agent-web", "sub": str(uuid4()),
         "jti": str(uuid4()), "iat": datetime.now(timezone.utc) - timedelta(hours=1),
         "exp": datetime.now(timezone.utc) - timedelta(minutes=1)},
        SECRET, algorithm="HS256",
    )
    assert verify_access_token(expired, SECRET) is None


def test_other_algorithm_and_missing_session_id_are_rejected():
    now = datetime.now(timezone.utc)
    payload = {"iss": "agent-api", "aud": "agent-web", "sub": str(uuid4()),
               "jti": str(uuid4()), "iat": now, "exp": now + timedelta(minutes=15)}
    other_algorithm = jwt.encode(payload, SECRET, algorithm="HS384")
    assert verify_access_token(other_algorithm, SECRET) is None

    del payload["jti"]
    missing_session = jwt.encode(payload, SECRET, algorithm="HS256")
    assert verify_access_token(missing_session, SECRET) is None


def test_weak_signing_key_is_rejected():
    try:
        issue_access_token(uuid4(), uuid4(), "short")
    except ValueError:
        pass
    else:
        raise AssertionError("弱簽章金鑰必須拒絕")


# ---- iat 時鐘倒退容許（自訂 iat 檢查；exp／nbf 維持零容許）
# 測試同時控制 PyJWT（jwt.api_jwt.datetime）與 src.tokens._now_epoch 的時鐘，
# 只 patch 其中一邊可能讓倒退測試偽通過。

import jwt.api_jwt as _api_jwt
import pytest

from src import tokens as _tokens

_FIXED = 1_800_000_000  # 固定的 UTC epoch 秒


@pytest.fixture
def set_clock(monkeypatch):
    """回傳 set(t)：把 PyJWT 與 src.tokens（簽發與自訂 iat 檢查）的「現在」同時設為 epoch 秒 t。"""
    now = [float(_FIXED)]

    class _Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            # 回傳替身自身的實例：PyJWT 編碼時以模組內的 datetime 做 isinstance 判斷。
            return cls.fromtimestamp(now[0], tz)

    monkeypatch.setattr(_api_jwt, "datetime", _Clock)
    monkeypatch.setattr(_tokens, "datetime", _Clock)  # 簽發端也用同一個受控時鐘
    # raising=False：讓同一測試也能套在修正前的程式做負向對照（舊版沒有 _now_epoch）。
    monkeypatch.setattr(_tokens, "_now_epoch", lambda: now[0], raising=False)

    def _set(t: float) -> None:
        now[0] = t

    return _set


def _token(**overrides):
    payload = {"iss": "agent-api", "aud": "agent-web", "sub": str(uuid4()), "jti": str(uuid4()),
               "iat": _FIXED, "exp": _FIXED + 900}
    for key, value in overrides.items():
        if value is ...:
            payload.pop(key)
        else:
            payload[key] = value
    return jwt.encode(payload, SECRET, algorithm="HS256")


def test_token_issued_before_realtime_clock_steps_back_is_still_accepted(set_clock):
    """簽發後實際時鐘倒退 1.15 秒（WSL2 實測幅度）：PyJWT 預設判 iat 在未來，自訂檢查接受。"""
    set_clock(_FIXED + 0.4)
    issued = issue_access_token(uuid4(), uuid4(), SECRET)  # iat 截到整秒 = _FIXED
    set_clock(_FIXED + 0.4 - 1.15)
    with pytest.raises(jwt.ImmatureSignatureError):  # 修正前的行為
        jwt.decode(issued.token, SECRET, algorithms=["HS256"], audience="agent-web", issuer="agent-api")
    assert verify_access_token(issued.token, SECRET) is not None


def test_iat_in_future_is_accepted_up_to_skew_and_rejected_beyond(set_clock):
    set_clock(_FIXED)
    assert verify_access_token(_token(iat=_FIXED + 5), SECRET) is not None
    assert verify_access_token(_token(iat=_FIXED + 6), SECRET) is None


@pytest.mark.parametrize("iat", [True, False, float(_FIXED), str(_FIXED), None, ...],
                         ids=["true", "false", "float", "string", "null", "missing"])
def test_non_integer_or_missing_iat_is_rejected(set_clock, iat):
    set_clock(_FIXED + 10)
    assert verify_access_token(_token(iat=iat), SECRET) is None


def test_iat_after_exp_is_rejected(set_clock):
    set_clock(_FIXED)
    assert verify_access_token(_token(iat=_FIXED + 4, exp=_FIXED + 3), SECRET) is None


def test_exp_and_nbf_keep_zero_tolerance(set_clock):
    set_clock(_FIXED + 10)
    assert verify_access_token(_token(exp=_FIXED + 10), SECRET) is None  # exp == now
    assert verify_access_token(_token(exp=_FIXED + 9), SECRET) is None   # 過期 1 秒
    assert verify_access_token(_token(nbf=_FIXED + 11), SECRET) is None  # 尚未生效
    assert verify_access_token(_token(exp=float(_FIXED + 900)), SECRET) is None  # exp 非整數
    assert verify_access_token(_token(), SECRET) is not None


def test_signature_algorithm_issuer_and_audience_are_still_enforced(set_clock):
    set_clock(_FIXED + 10)
    payload = {"iss": "agent-api", "aud": "agent-web", "sub": str(uuid4()), "jti": str(uuid4()),
               "iat": _FIXED, "exp": _FIXED + 900}
    assert verify_access_token(jwt.encode(payload, "different-test-key-" * 3, algorithm="HS256"), SECRET) is None
    assert verify_access_token(jwt.encode(payload, SECRET, algorithm="HS384"), SECRET) is None
    assert verify_access_token(jwt.encode({**payload, "iss": "other"}, SECRET, algorithm="HS256"), SECRET) is None
    assert verify_access_token(jwt.encode({**payload, "aud": "other"}, SECRET, algorithm="HS256"), SECRET) is None
