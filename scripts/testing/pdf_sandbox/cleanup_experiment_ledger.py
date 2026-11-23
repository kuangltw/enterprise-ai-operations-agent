"""單筆合成實驗的記憶體狀態；不提供 Docker 操作或持久化保證。

期限與版本均由呼叫端提供，並非跨程序 CAS 或獨立監督者。unknown 是
不可自動解除的吸收態；此模型不授權啟動，也不證明程序群組已清理。
"""

from dataclasses import dataclass, field, replace
import math
import re

from cleanup_container_spec import (
    CreatedContainerObservation, ExperimentSpec, ExperimentSpecError,
    check_created_experiment,
)


class LedgerError(ValueError):
    """狀態或時間不符合契約；訊息不包含外部資料。"""


class LedgerConflict(LedgerError):
    """本機版本不符；本檢查不構成跨程序原子操作。"""


def _valid_time(value):
    if type(value) not in (int, float):
        return False
    try:
        return math.isfinite(value) and value >= 0
    except OverflowError:
        return False


def _valid_id(value):
    return type(value) is str and re.fullmatch(r"[0-9a-f]{64}", value) is not None


@dataclass(frozen=True)
class LedgerSnapshot:
    """單筆實驗的有限記憶體觀察；不可視為持久化或啟動許可。"""

    spec: ExperimentSpec
    state: str
    version: int
    expires_at: int | float
    last_event_at: int | float
    container_id: str | None
    reason_code: str | None
    start_authorized: bool = field(default=False, init=False)


class ExperimentLedger:
    """單筆實驗的受限狀態轉換；呼叫者負責單一寫入者與可信單調時鐘。"""

    def __init__(self, spec, *, now, expires_at):
        if (type(spec) is not ExperimentSpec or not _valid_time(now)
                or not _valid_time(expires_at) or expires_at <= now):
            raise LedgerError("invalid ledger input") from None
        self._snapshot = LedgerSnapshot(spec, "intent", 0, expires_at, now, None, None)

    def snapshot(self):
        """回傳不可變快照，不改變版本或時間。"""
        return self._snapshot

    def _transition(self, state, now, reason=None, container_id=None):
        current = self._snapshot
        self._snapshot = replace(
            current, state=state, version=current.version + 1,
            last_event_at=now, container_id=container_id if container_id is not None else current.container_id,
            reason_code=reason,
        )
        return self._snapshot

    def _prepare(self, expected_version, now):
        """版本、吸收態、時間及期限依固定優先順序檢查。"""
        current = self._snapshot
        if type(expected_version) is not int or expected_version < 0 or expected_version != current.version:
            raise LedgerConflict("ledger version conflict") from None
        if current.state in ("create_unknown", "cleanup_unknown", "intent_expired"):
            raise LedgerError("ledger state blocked") from None
        if not _valid_time(now) or now < current.last_event_at:
            if current.state == "intent":
                raise LedgerError("invalid ledger time") from None
            target = "create_unknown" if current.state == "create_pending" else "cleanup_unknown"
            return self._transition(target, current.last_event_at, "invalid_time")
        if now >= current.expires_at:
            target = {"intent": "intent_expired", "create_pending": "create_unknown",
                      "created_bound": "cleanup_unknown", "spec_matched": "cleanup_unknown"}[current.state]
            return self._transition(target, now, "expired")
        return None

    def begin_create(self, *, expected_version, now):
        """記錄本機建立意圖，不呼叫或授權 Docker；錯序拋固定 LedgerError。"""
        result = self._prepare(expected_version, now)
        if result is not None:
            return result
        if self._snapshot.state != "intent":
            raise LedgerError("invalid ledger transition") from None
        return self._transition("create_pending", now)

    def record_create_reply(self, container_id, *, expected_version, now):
        """綁定唯一完整 ID；錯誤或改綁使狀態進入不可自動解除的 unknown。"""
        result = self._prepare(expected_version, now)
        if result is not None:
            return result
        current = self._snapshot
        if current.state == "create_pending":
            if not _valid_id(container_id):
                return self._transition("create_unknown", now, "invalid_create_reply")
            return self._transition("created_bound", now, container_id=container_id)
        if current.state in ("created_bound", "spec_matched"):
            if _valid_id(container_id) and container_id == current.container_id:
                return current
            return self._transition("cleanup_unknown", now, "container_id_mismatch")
        raise LedgerError("invalid ledger transition") from None

    def match_observation(self, observation, *, expected_version, now):
        """重驗完整觀察及綁定 ID；任何不符皆保留原 ID 並轉 cleanup_unknown。"""
        result = self._prepare(expected_version, now)
        if result is not None:
            return result
        current = self._snapshot
        if current.state not in ("created_bound", "spec_matched"):
            raise LedgerError("invalid ledger transition") from None
        if (type(observation) is not CreatedContainerObservation
                or not _valid_id(observation.container_id)
                or observation.container_id != current.container_id):
            return self._transition("cleanup_unknown", now, "observation_mismatch")
        try:
            check_created_experiment(current.spec, observation)
        except ExperimentSpecError:
            return self._transition("cleanup_unknown", now, "observation_mismatch")
        if current.state == "spec_matched":
            return current
        return self._transition("spec_matched", now)

    def mark_result_unknown(self, *, expected_version, now):
        """明確記錄未決結果；不能據此重試、改綁或恢復操作。"""
        result = self._prepare(expected_version, now)
        if result is not None:
            return result
        if self._snapshot.state == "create_pending":
            return self._transition("create_unknown", now, "result_unknown")
        if self._snapshot.state in ("created_bound", "spec_matched"):
            return self._transition("cleanup_unknown", now, "result_unknown")
        raise LedgerError("invalid ledger transition") from None
