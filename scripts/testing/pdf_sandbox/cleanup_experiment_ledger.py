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


def _valid_short_id(value):
    return type(value) is str and re.fullmatch(r"[0-9a-f]{32}", value) is not None


@dataclass(frozen=True)
class ActivationContext:
    """僅供合成測試比對的固定身分；本身不證明任何真實授權。"""

    intent_id: str
    tenant_id: str
    job_id: str
    lease_token: str
    generation: str
    binding_id: str
    permit_id: str
    stage: str
    auth_epochs: tuple[int, int, int, int, int]
    lease_deadline: int | float
    permit_deadline: int | float
    challenge_id: str


@dataclass(frozen=True)
class ReadyObservation:
    """合成 ready 觀察，不表示程序身分或操作權限已驗證。"""

    intent_id: str
    container_id: str
    stage: str
    challenge_id: str


@dataclass(frozen=True)
class RevalidationObservation:
    """合成授權重驗結果，不可用來授權外部系統操作。"""

    context: ActivationContext
    container_id: str
    challenge_id: str
    decision: str
    verified_at: int | float


@dataclass(frozen=True)
class ActivationSnapshot:
    """不可變的合成事件投影；不具有可執行的能力。"""

    context: ActivationContext
    phase: str = "unbound"
    ready_at: int | float | None = None
    verified_at: int | float | None = None
    gate_consumed_at: int | float | None = None
    reason_code: str | None = None


def _valid_context(context):
    if type(context) is not ActivationContext:
        return False
    identifiers = (context.intent_id, context.tenant_id, context.job_id,
                   context.lease_token, context.generation, context.binding_id,
                   context.permit_id, context.challenge_id)
    return (all(_valid_short_id(value) for value in identifiers)
            and type(context.stage) is str and context.stage in ("fetch", "parse")
            and type(context.auth_epochs) is tuple and len(context.auth_epochs) == 5
            and all(type(value) is int and 1 <= value <= 2**63 - 1 for value in context.auth_epochs)
            and _valid_time(context.lease_deadline) and _valid_time(context.permit_deadline)
            and context.permit_deadline <= context.lease_deadline)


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
    activation: ActivationSnapshot | None = None
    start_authorized: bool = field(default=False, init=False)
    activate_authorized: bool = field(default=False, init=False)
    get_authorized: bool = field(default=False, init=False)
    pdf_authorized: bool = field(default=False, init=False)


class ExperimentLedger:
    """單筆實驗的受限狀態轉換；呼叫者負責單一寫入者與可信單調時鐘。"""

    def __init__(self, spec, *, now, expires_at, expected_activation=None):
        if (type(spec) is not ExperimentSpec or not _valid_time(now)
                or not _valid_time(expires_at) or expires_at <= now):
            raise LedgerError("invalid ledger input") from None
        if expected_activation is not None and (
            not _valid_context(expected_activation)
            or expected_activation.intent_id != spec.experiment_id
            or expected_activation.permit_deadline <= now
            or expected_activation.lease_deadline <= now
        ):
            raise LedgerError("invalid activation context") from None
        activation = ActivationSnapshot(expected_activation) if expected_activation is not None else None
        self._snapshot = LedgerSnapshot(spec, "intent", 0, expires_at, now, None, None, activation)

    def snapshot(self):
        """回傳不可變快照，不改變版本或時間。"""
        return self._snapshot

    def _transition(self, state, now, reason=None, container_id=None):
        current = self._snapshot
        activation = current.activation
        if activation is not None and state in ("create_unknown", "cleanup_unknown", "intent_expired"):
            activation = replace(activation, phase="blocked", reason_code=reason)
        self._snapshot = replace(
            current, state=state, version=current.version + 1,
            last_event_at=now, container_id=container_id if container_id is not None else current.container_id,
            reason_code=reason, activation=activation,
        )
        return self._snapshot

    def _prepare(self, expected_version, now, *, allow_consumed=False, require_activation=False, operation=None):
        """版本、吸收態、時間及期限依固定優先順序檢查。"""
        current = self._snapshot
        if type(expected_version) is not int or expected_version < 0 or expected_version != current.version:
            raise LedgerConflict("ledger version conflict") from None
        if require_activation and current.activation is None:
            raise LedgerError("activation not configured") from None
        if current.activation is not None and operation is not None:
            allowed = {
                "bind": {("intent", "unbound")},
                "begin": {("intent", "bound")},
                "reply": {("create_pending", "bound"), ("created_bound", "bound"),
                          ("spec_matched", "bound"), ("spec_matched", "ready"), ("spec_matched", "checked")},
                "match": {("created_bound", "bound"), ("spec_matched", "bound"),
                          ("spec_matched", "ready"), ("spec_matched", "checked")},
                "unknown": {("create_pending", "bound"), ("created_bound", "bound"),
                            ("spec_matched", "bound"), ("spec_matched", "ready"), ("spec_matched", "checked")},
                "ready": {("spec_matched", "bound")},
                "revalidate": {("spec_matched", "ready")},
                "consume": {("spec_matched", "checked")},
                "cancel": {("intent", "unbound"), ("intent", "bound"), ("create_pending", "bound"),
                           ("created_bound", "bound"), ("spec_matched", "bound"), ("spec_matched", "ready"),
                           ("spec_matched", "checked"), ("spec_matched", "consumed")},
            }
            if (current.state, current.activation.phase) not in allowed.get(operation, set()):
                raise LedgerError("invalid activation transition") from None
        if current.state in ("create_unknown", "cleanup_unknown", "intent_expired"):
            raise LedgerError("ledger state blocked") from None
        activation = current.activation
        if activation is not None and (activation.phase in ("cancelled", "blocked")
                                       or (activation.phase == "consumed" and not allow_consumed)):
            raise LedgerError("activation state blocked") from None
        if not _valid_time(now) or now < current.last_event_at:
            if current.state == "intent":
                raise LedgerError("invalid ledger time") from None
            target = "create_unknown" if current.state == "create_pending" else "cleanup_unknown"
            return self._transition(target, current.last_event_at, "invalid_time")
        deadline = current.expires_at
        if activation is not None:
            deadline = min(deadline, activation.context.lease_deadline, activation.context.permit_deadline)
        if now >= deadline:
            target = {"intent": "intent_expired", "create_pending": "create_unknown",
                      "created_bound": "cleanup_unknown", "spec_matched": "cleanup_unknown"}[current.state]
            return self._transition(target, now, "expired")
        return None

    def begin_create(self, *, expected_version, now):
        """記錄本機建立意圖，不呼叫或授權 Docker；錯序拋固定 LedgerError。"""
        result = self._prepare(expected_version, now, operation="begin")
        if result is not None:
            return result
        if self._snapshot.state != "intent":
            raise LedgerError("invalid ledger transition") from None
        if self._snapshot.activation is not None and self._snapshot.activation.phase != "bound":
            raise LedgerError("activation not bound") from None
        return self._transition("create_pending", now)

    def record_create_reply(self, container_id, *, expected_version, now):
        """綁定唯一完整 ID；錯誤或改綁使狀態進入不可自動解除的 unknown。"""
        result = self._prepare(expected_version, now, operation="reply")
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
        result = self._prepare(expected_version, now, operation="match")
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
        result = self._prepare(expected_version, now, operation="unknown")
        if result is not None:
            return result
        if self._snapshot.state == "create_pending":
            return self._transition("create_unknown", now, "result_unknown")
        if self._snapshot.state in ("created_bound", "spec_matched"):
            return self._transition("cleanup_unknown", now, "result_unknown")
        raise LedgerError("invalid ledger transition") from None

    def _activation_step(self, *, now, phase, **changes):
        current = self._snapshot
        activation = replace(current.activation, phase=phase, **changes)
        self._snapshot = replace(current, activation=activation,
                                 version=current.version + 1, last_event_at=now)
        return self._snapshot

    def bind_activation(self, observed_context, *, expected_version, now):
        """比對合成預期身分並綁定；不啟動程序或核發真實能力。"""
        result = self._prepare(expected_version, now, require_activation=True, operation="bind")
        if result is not None:
            return result
        current = self._snapshot
        activation = current.activation
        if activation is None or current.state != "intent" or activation.phase != "unbound":
            raise LedgerError("invalid activation transition") from None
        if not _valid_context(observed_context) or observed_context != activation.context:
            raise LedgerError("activation context mismatch") from None
        return self._activation_step(now=now, phase="bound")

    def record_ready(self, observation, *, expected_version, now):
        """記錄合成 ready；不代表程序身分或授權已驗證。"""
        result = self._prepare(expected_version, now, require_activation=True, operation="ready")
        if result is not None:
            return result
        current = self._snapshot
        activation = current.activation
        if activation is None or current.state != "spec_matched" or activation.phase != "bound":
            raise LedgerError("invalid activation transition") from None
        if (type(observation) is not ReadyObservation
                or not _valid_short_id(observation.intent_id)
                or not _valid_id(observation.container_id)
                or type(observation.stage) is not str
                or not _valid_short_id(observation.challenge_id)
                or observation.intent_id != activation.context.intent_id
                or observation.container_id != current.container_id
                or observation.stage != activation.context.stage
                or observation.challenge_id != activation.context.challenge_id):
            raise LedgerError("ready observation mismatch") from None
        return self._activation_step(now=now, phase="ready", ready_at=now)

    def record_revalidation(self, observation, *, expected_version, now):
        """記錄合成重驗；拒絕或未知結果不可自動解除。"""
        result = self._prepare(expected_version, now, require_activation=True, operation="revalidate")
        if result is not None:
            return result
        current = self._snapshot
        activation = current.activation
        if activation is None or current.state != "spec_matched" or activation.phase != "ready":
            raise LedgerError("invalid activation transition") from None
        if (type(observation) is not RevalidationObservation
                or not _valid_context(observation.context)
                or observation.context != activation.context
                or not _valid_id(observation.container_id)
                or observation.container_id != current.container_id
                or not _valid_short_id(observation.challenge_id)
                or observation.challenge_id != activation.context.challenge_id
                or type(observation.decision) is not str
                or observation.decision not in ("allow", "deny", "unknown")
                or not _valid_time(observation.verified_at)
                or not activation.ready_at <= observation.verified_at <= now):
            raise LedgerError("revalidation observation mismatch") from None
        if observation.decision != "allow":
            reason = "authorization_denied" if observation.decision == "deny" else "authorization_unknown"
            return self._activation_step(now=now, phase="blocked", verified_at=observation.verified_at,
                                         reason_code=reason)
        return self._activation_step(now=now, phase="checked", verified_at=observation.verified_at)

    def consume_activation(self, challenge_id, *, expected_version, now):
        """只消費合成測試事件；不釋出資料或授權外部操作。"""
        result = self._prepare(expected_version, now, require_activation=True, operation="consume")
        if result is not None:
            return result
        current = self._snapshot
        activation = current.activation
        if activation is None or current.state != "spec_matched" or activation.phase != "checked":
            raise LedgerError("invalid activation transition") from None
        if not _valid_short_id(challenge_id) or challenge_id != activation.context.challenge_id:
            raise LedgerError("activation challenge mismatch") from None
        return self._activation_step(now=now, phase="consumed", gate_consumed_at=now)

    def cancel_activation(self, *, expected_version, now):
        """記錄取消並保留既有觀察；不表示資源已被清理。"""
        result = self._prepare(expected_version, now, allow_consumed=True, require_activation=True, operation="cancel")
        if result is not None:
            return result
        if self._snapshot.activation is None:
            raise LedgerError("activation not configured") from None
        return self._activation_step(now=now, phase="cancelled", reason_code="cancelled")
