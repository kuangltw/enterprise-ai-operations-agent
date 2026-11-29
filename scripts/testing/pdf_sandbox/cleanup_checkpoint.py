"""有界 checkpoint 純資料 codec；不提供儲存、來源可信度或恢復操作授權。

呼叫端必須另行建立耐久性、單一寫入者與防回滾邊界；本模組不讀檔或時鐘。
"""

from dataclasses import dataclass, field
import json
import math
import re

from cleanup_container_spec import ExperimentSpec, ExperimentSpecError
from cleanup_experiment_ledger import LedgerSnapshot


class CheckpointError(ValueError):
    """格式或歷史狀態不符；不帶入原始資料或例外文字。"""


def _reject():
    raise CheckpointError("invalid checkpoint") from None


def _hex(value, size):
    return type(value) is str and re.fullmatch(r"[0-9a-f]{" + str(size) + "}", value) is not None


def _time(value):
    if type(value) not in (int, float):
        return False
    if type(value) is int and value >= 10 ** 64:
        return False
    try:
        return math.isfinite(value) and value >= 0
    except OverflowError:
        return False


@dataclass(frozen=True)
class Checkpoint:
    """固定版本的歷史快照；時鐘識別僅為呼叫端提供的歷史資料。"""

    snapshot: LedgerSnapshot
    clock_domain_id: str
    schema_version: int = field(default=1, init=False)
    profile_id: str = field(default="sleep-canary-v1", init=False)


@dataclass(frozen=True)
class RecoveredObservation:
    """保守的重啟分類；不持久化轉換或授權任何操作。"""

    checkpoint: Checkpoint
    recovery_state: str
    reason_code: str
    create_authorized: bool = field(default=False, init=False)
    start_authorized: bool = field(default=False, init=False)
    resume_authorized: bool = field(default=False, init=False)


_KEYS = frozenset((
    "schema_version", "profile_id", "clock_domain_id", "experiment_id", "context",
    "endpoint", "engine_id", "image_id", "state", "version", "expires_at",
    "last_event_at", "container_id", "reason_code",
))
_NO_ID = {
    "intent": (0, (None,)), "create_pending": (1, (None,)),
    "intent_expired": (1, ("expired",)),
    "create_unknown": (2, ("invalid_create_reply", "result_unknown", "invalid_time", "expired")),
}
_WITH_ID = {
    "created_bound": ((2,), (None,)), "spec_matched": ((3,), (None,)),
    "cleanup_unknown": ((3, 4), ("container_id_mismatch", "observation_mismatch",
                                 "result_unknown", "invalid_time", "expired")),
}


def _validate(checkpoint):
    """不信任 frozen DTO 的欄位，重新驗證型別、身分與可達歷史組合。"""
    if (type(checkpoint) is not Checkpoint or type(checkpoint.schema_version) is not int
            or checkpoint.schema_version != 1 or type(checkpoint.profile_id) is not str
            or checkpoint.profile_id != "sleep-canary-v1" or not _hex(checkpoint.clock_domain_id, 64)):
        _reject()
    snapshot = checkpoint.snapshot
    if type(snapshot) is not LedgerSnapshot or type(snapshot.spec) is not ExperimentSpec:
        _reject()
    # 舊格式無法保存 activation 的取消、消費與期限證據，禁止有損編碼。
    if snapshot.activation is not None:
        _reject()
    spec = snapshot.spec
    valid_spec = True
    try:
        # 重建以執行 spec 的原始驗證；不能依賴 dataclass equality。
        ExperimentSpec(spec.experiment_id, spec.engine_id, spec.image_id, spec.context, spec.endpoint)
    except (ExperimentSpecError, AttributeError, TypeError):
        valid_spec = False
    if not valid_spec:
        _reject()
    if (any(getattr(snapshot, name) is not False for name in (
            "start_authorized", "activate_authorized", "get_authorized", "pdf_authorized"))
            or type(snapshot.state) is not str
            or type(snapshot.version) is not int or snapshot.version < 0
            or not _time(snapshot.expires_at) or snapshot.expires_at <= 0
            or not _time(snapshot.last_event_at)
            or (snapshot.reason_code is not None and type(snapshot.reason_code) is not str)):
        _reject()
    state, version, reason = snapshot.state, snapshot.version, snapshot.reason_code
    if state in _NO_ID:
        expected_version, reasons = _NO_ID[state]
        if snapshot.container_id is not None or version != expected_version or reason not in reasons:
            _reject()
    elif state in _WITH_ID:
        versions, reasons = _WITH_ID[state]
        if not _hex(snapshot.container_id, 64) or version not in versions or reason not in reasons:
            _reject()
    else:
        _reject()
    if ((reason == "expired" and snapshot.last_event_at < snapshot.expires_at)
            or (reason != "expired" and snapshot.last_event_at >= snapshot.expires_at)):
        _reject()
    return snapshot


def _record(checkpoint):
    s = _validate(checkpoint)
    return {
        "schema_version": 1, "profile_id": "sleep-canary-v1", "clock_domain_id": checkpoint.clock_domain_id,
        "experiment_id": s.spec.experiment_id, "context": s.spec.context, "endpoint": s.spec.endpoint,
        "engine_id": s.spec.engine_id, "image_id": s.spec.image_id, "state": s.state,
        "version": s.version, "expires_at": s.expires_at, "last_event_at": s.last_event_at,
        "container_id": s.container_id, "reason_code": s.reason_code,
    }


def encode_checkpoint(snapshot, clock_domain_id):
    """驗證歷史快照並回傳有界 canonical JSON bytes；不寫入任何儲存空間。"""
    try:
        result = json.dumps(_record(Checkpoint(snapshot, clock_domain_id)), sort_keys=True,
                            separators=(",", ":"), ensure_ascii=True, allow_nan=False).encode("utf-8")
    except (ValueError, TypeError, AttributeError, OverflowError, UnicodeError):
        result = None
    # 離開 except 再建立例外，避免 __context__ 保留底層輸入或例外。
    if result is None or len(result) > 4096:
        _reject()
    return result


def _flat_object(text):
    """線性預掃描：字串外禁止陣列及巢狀物件，避免 JSON 遞迴解碼。"""
    depth = 0
    quoted = escaped = False
    for char in text:
        if quoted:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                quoted = False
        elif char == '"':
            quoted = True
        elif char in "[]":
            _reject()
        elif char == "{":
            depth += 1
            if depth > 1:
                _reject()
        elif char == "}":
            depth -= 1
            if depth < 0:
                _reject()
    if quoted or depth != 0:
        _reject()


def _number(token, convert):
    if len(token) > 64:
        _reject()
    try:
        value = convert(token)
    except (ValueError, OverflowError):
        value = None
    if value is None:
        _reject()
    if not _time(value):
        _reject()
    return value


def _pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            _reject()
        result[key] = value
    return result


def decode_checkpoint(data):
    """解碼不超過 4096 bytes 的 flat JSON，回傳經語意驗證的 Checkpoint。"""
    if type(data) is not bytes or not data or len(data) > 4096:
        _reject()
    try:
        text = data.decode("utf-8", errors="strict")
        if text.startswith("\ufeff"):
            _reject()
        _flat_object(text)
        record = json.loads(text, object_pairs_hook=_pairs,
                            parse_int=lambda token: _number(token, int),
                            parse_float=lambda token: _number(token, float),
                            parse_constant=lambda token: _reject())
        if type(record) is not dict or record.keys() != _KEYS:
            _reject()
        if type(record["schema_version"]) is not int or record["schema_version"] != 1:
            _reject()
        if type(record["profile_id"]) is not str or record["profile_id"] != "sleep-canary-v1":
            _reject()
        spec = ExperimentSpec(record["experiment_id"], record["engine_id"], record["image_id"],
                              record["context"], record["endpoint"])
        snapshot = LedgerSnapshot(spec, record["state"], record["version"], record["expires_at"],
                                  record["last_event_at"], record["container_id"], record["reason_code"])
        result = Checkpoint(snapshot, record["clock_domain_id"])
        _validate(result)
    except (ValueError, TypeError, AttributeError, OverflowError, UnicodeError, RecursionError):
        result = None
    # JSONDecodeError.doc 與 UnicodeDecodeError.object 可能保存完整輸入。
    if result is None:
        _reject()
    return result


def assess_restart(checkpoint):
    """重驗 checkpoint 並保守分類；不比較舊時鐘或恢復任何操作授權。"""
    try:
        snapshot = _validate(checkpoint)
        if snapshot.state == "intent":
            state, reason = "intent_blocked", "intent_requires_store_proof"
        elif snapshot.state == "create_pending":
            state, reason = "create_unknown", "pending_result_unknown_after_restart"
        elif snapshot.state in ("created_bound", "spec_matched"):
            state, reason = "cleanup_unknown", "bound_cleanup_unconfirmed_after_restart"
        else:
            state, reason = snapshot.state, "terminal_state_preserved"
        result = RecoveredObservation(checkpoint, state, reason)
    except (ValueError, TypeError, AttributeError, OverflowError, UnicodeError):
        result = None
    if result is None:
        _reject()
    return result
