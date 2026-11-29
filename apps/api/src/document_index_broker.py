"""可信索引 Broker / Writer / Watchdog 執行層（對接 index_auth_consume 雙角色契約）。

本模組提供受控的雙資料庫角色適配器（SqlBrokerDatabase / SqlWriterDatabase）、
單調時鐘 Watchdog 階段許可重驗與硬截止終止，以及無原文完成對帳。
正式入口須提供可信的單租戶 IndexWorkerDeployment，並由 systemd 監督 Parser。
"""

from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeoutError
from dataclasses import dataclass, replace
from datetime import datetime
from hashlib import sha256
import json
import logging
import math
import threading
import time
from typing import Any, Callable, Literal, Protocol, runtime_checkable
from uuid import UUID

from src.document_index_worker import (
    UnsafeWorkerConfiguration,
    WorkerDatabaseError,
    _check_database_logging,
    validate_pdf,
)
from src.pdf_parser import ChunkLimitError, Source, chunk_pages


class WorkerAuthorizationError(WorkerDatabaseError):
    """資料庫明確拒絕授權、綁定世代或階段許可（SQLSTATE 42501）。"""


class WorkerInvalidPayloadError(WorkerDatabaseError):
    """請求或區塊結構不符契約（SQLSTATE 22023 或本地預檢失敗）。"""


class WorkerCommitUnknownError(WorkerDatabaseError):
    """資料庫交易失敗或提交結果不明；須以無原文對帳確認，禁止重試 finish。"""


class StageStartupExpired(TimeoutError):
    """尚未建立子程序時，因查核逾時或階段期限失效而拒絕啟動。"""


class WorkerStageProcessError(RuntimeError):
    """受監督階段子程序／容器非零退出或執行失敗（不含未脫敏原文）。"""

    def __init__(
        self,
        message: str,
        *,
        exit_code: int,
        failure_reason: str | None = None,
    ) -> None:
        super().__init__(message)
        self.exit_code = exit_code
        self.failure_reason = failure_reason


@dataclass(frozen=True)
class BrokerLease:
    """經交易確認提交後取得的單租戶工作租約。"""

    job_id: UUID
    tenant_id: UUID
    document_id: UUID
    version_id: UUID
    generation: UUID
    storage_key: str
    digest: str
    expected_size: int | None
    token: UUID
    binding_id: UUID
    expires_at: datetime
    claim_started_mono: float
    lease_deadline_mono: float


@dataclass(frozen=True)
class StagePermit:
    """經交易確認提交後取得的短期階段許可與單調時鐘硬截止。"""

    permit_id: UUID
    job_id: UUID
    tenant_id: UUID
    token: UUID
    generation: UUID
    binding_id: UUID
    stage: Literal["fetch", "parse"]
    issued_at: datetime
    expires_at: datetime
    issued_started_mono: float
    deadline_mono: float


@dataclass(frozen=True)
class StageResult:
    """階段輸出與最後一次交易確認的許可期限，仍不得超過工作租約。"""

    output: bytes
    permit: StagePermit


class SupervisedTaskHandle(Protocol):
    """受 Watchdog 監督的直接子程序或受控執行控制柄。"""

    def poll(self) -> int | None: ...
    def wait(self, timeout: float) -> int | None: ...
    def kill_and_reap(self, timeout: float) -> bool: ...
    def read_result(self) -> bytes: ...
    def discard(self) -> None: ...


@runtime_checkable
class _DeferredStage(Protocol):
    """在受保護區內重新驗證許可後，才可一次性啟用的流程。"""

    def wait_ready(self, remaining: float) -> None: ...
    def activate(self) -> None: ...


def _check_redacted_engine(session: Any) -> None:
    """每次資料庫操作前重驗專用脫敏 Engine 與 Logger 設定未漂移。"""
    _check_database_logging()
    if logging.getLogger("sqlalchemy.engine").isEnabledFor(logging.DEBUG):
        raise UnsafeWorkerConfiguration("SQLAlchemy engine logging must not be DEBUG")
    bind = session.get_bind()
    engine = getattr(bind, "engine", bind)
    engine_logger = getattr(engine, "logger", None)
    if (
        not getattr(engine, "_index_worker_dedicated", False)
        or not getattr(engine, "hide_parameters", False)
        or getattr(engine, "echo", None)
        or engine_logger is None
        or engine_logger.isEnabledFor(logging.DEBUG)
    ):
        raise UnsafeWorkerConfiguration("dedicated redacting index engine required")


def _extract_sqlstate(exc: BaseException) -> str | None:
    orig = getattr(exc, "orig", None)
    state = getattr(orig, "sqlstate", None)
    return state if isinstance(state, str) and len(state) == 5 else None


def _run_tx(db: Any, operation: Callable[[], Any]) -> Any:
    """執行單一短交易並在離開 except 區塊後建構無上下文的固定例外。"""
    sqlstate: str | None = None
    in_commit = False
    failed = False
    result = None
    try:
        result = operation()
        in_commit = True
        db.commit()
    except UnsafeWorkerConfiguration:
        try:
            db.rollback()
        except Exception:
            pass
        raise
    except Exception as exc:
        sqlstate = _extract_sqlstate(exc)
        try:
            db.rollback()
        except Exception:
            pass
        failed = True
    except BaseException:
        try:
            db.rollback()
        except Exception:
            pass
        raise
    if failed:
        if not in_commit and sqlstate == "42501":
            raise WorkerAuthorizationError("index authorization or permit rejected") from None
        if not in_commit and sqlstate == "22023":
            raise WorkerInvalidPayloadError("index payload rejected") from None
        raise WorkerCommitUnknownError("index database transaction outcome unknown") from None
    return result


class SqlBrokerDatabase:
    """僅持有 agent_index_broker 身分權限的受限資料庫適配器（無 finish 能力）。"""

    def __init__(self, session: Any) -> None:
        self.session = session
        _check_redacted_engine(session)

    def broker_ready(self) -> bool:
        """查詢資料庫是否允許 Broker 運作；交易完成責任仍在呼叫端。"""
        _check_redacted_engine(self.session)
        from sqlalchemy import text

        return bool(self.session.execute(text("SELECT index_worker.broker_ready()")).scalar())

    def candidates(self) -> list[UUID]:
        """回傳資料庫選出的候選工作識別；候選清單不代表已取得租約。"""
        _check_redacted_engine(self.session)
        from sqlalchemy import text

        rows = self.session.execute(text("SELECT job_id FROM index_worker.candidates()")).all()
        return [row[0] for row in rows]

    def claim(self, job_id: UUID) -> dict[str, Any] | None:
        """嘗試領用指定工作；None 表示未取得，資料列尚須由呼叫端確認提交。"""
        _check_redacted_engine(self.session)
        from sqlalchemy import text

        row = self.session.execute(
            text("SELECT * FROM index_worker.claim(:job)"),
            {"job": job_id},
        ).mappings().one_or_none()
        return dict(row) if row is not None else None

    def issue_stage_permit(
        self,
        job_id: UUID,
        token: UUID,
        generation: UUID,
        stage: str,
        ttl_seconds: int = 30,
        prev_permit_id: UUID | None = None,
    ) -> dict[str, Any]:
        """依工作、租約世代及階段核發許可；呼叫端須確認交易提交後才使用。"""
        _check_redacted_engine(self.session)
        from sqlalchemy import text

        row = self.session.execute(
            text(
                "SELECT * FROM index_worker.issue_stage_permit("
                ":job, :token, :gen, :stage, :ttl, :prev)"
            ),
            {
                "job": job_id,
                "token": token,
                "gen": generation,
                "stage": stage,
                "ttl": ttl_seconds,
                "prev": prev_permit_id,
            },
        ).mappings().one()
        return dict(row)

    def renew_stage_permit(
        self,
        job_id: UUID,
        token: UUID,
        generation: UUID,
        permit_id: UUID,
        ttl_seconds: int = 30,
    ) -> datetime:
        """依原許可身分重新授權並回傳資料庫期限；不代表本地硬截止可延長。"""
        _check_redacted_engine(self.session)
        from sqlalchemy import text

        return self.session.execute(
            text(
                "SELECT index_worker.renew_stage_permit("
                ":job, :token, :gen, :permit_id, :ttl)"
            ),
            {
                "job": job_id,
                "token": token,
                "gen": generation,
                "permit_id": permit_id,
                "ttl": ttl_seconds,
            },
        ).scalar_one()

    def fail(self, job_id: UUID, token: UUID, generation: UUID, reason: str) -> None:
        """依工作及租約世代記錄失敗；原因須使用既定分類，交易由呼叫端管理。"""
        _check_redacted_engine(self.session)
        from sqlalchemy import text

        self.session.execute(
            text("SELECT index_worker.fail(:job, :token, :gen, :reason)"),
            {"job": job_id, "token": token, "gen": generation, "reason": reason},
        )

    def cancel_lease(
        self,
        job_id: UUID,
        token: UUID,
        generation: UUID,
        binding_id: UUID,
        reason: str = "cancelled",
    ) -> bool:
        """以完整租約身分（job_id, token, generation, binding_id）收斂所屬工作，不影響新持有者。"""
        _check_redacted_engine(self.session)
        from sqlalchemy import text

        return bool(
            self.session.execute(
                text("SELECT index_worker.cancel_lease(:job, :token, :gen, :binding, :reason)"),
                {
                    "job": job_id,
                    "token": token,
                    "gen": generation,
                    "binding": binding_id,
                    "reason": reason,
                },
            ).scalar()
        )

    def reconcile_completion(
        self,
        job_id: UUID,
        token: UUID,
        generation: UUID,
        expected_hash: str,
    ) -> str:
        """以工作、租約世代及預期摘要查核完成結果，無須傳送區塊原文。"""
        _check_redacted_engine(self.session)
        from sqlalchemy import text

        return str(
            self.session.execute(
                text("SELECT index_worker.reconcile_completion(:job, :token, :gen, :hash)"),
                {"job": job_id, "token": token, "gen": generation, "hash": expected_hash},
            ).scalar_one()
        )

    def commit(self) -> None:
        self.session.commit()

    def rollback(self) -> None:
        self.session.rollback()

    def close(self) -> None:
        self.session.close()


class SqlWriterDatabase:
    """僅持有 agent_index_writer 身分權限的專用寫回適配器（無 claim/permit/cancel 能力）。"""

    def __init__(self, session: Any) -> None:
        self.session = session
        _check_redacted_engine(session)

    def finish(
        self,
        job_id: UUID,
        token: UUID,
        generation: UUID,
        permit_id: UUID,
        payload: list[dict[str, Any]],
    ) -> str:
        """以寫回專用身分及階段許可送出區塊；SQL 回傳值尚未證明 COMMIT 成功。"""
        _check_redacted_engine(self.session)
        from sqlalchemy import text

        return str(
            self.session.execute(
                text(
                    "SELECT index_worker.finish("
                    ":job, :token, :gen, :permit_id, CAST(:payload AS jsonb))"
                ),
                {
                    "job": job_id,
                    "token": token,
                    "gen": generation,
                    "permit_id": permit_id,
                    "payload": json.dumps(payload, ensure_ascii=False),
                },
            ).scalar_one()
        )

    def reconcile_completion(
        self,
        job_id: UUID,
        token: UUID,
        generation: UUID,
        expected_hash: str,
    ) -> str:
        """以預期摘要查詢完成狀態；不得將對帳結果不明視為可重送寫入。"""
        _check_redacted_engine(self.session)
        from sqlalchemy import text

        return str(
            self.session.execute(
                text("SELECT index_worker.reconcile_completion(:job, :token, :gen, :hash)"),
                {"job": job_id, "token": token, "gen": generation, "hash": expected_hash},
            ).scalar_one()
        )

    def commit(self) -> None:
        self.session.commit()

    def rollback(self) -> None:
        self.session.rollback()

    def close(self) -> None:
        self.session.close()


def _validate_positive_finite(value: float, name: str, *, maximum: float | None = None) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"invalid {name}")
    numeric = float(value)
    if not math.isfinite(numeric) or numeric <= 0 or (maximum is not None and numeric > maximum):
        raise ValueError(f"invalid {name}")
    return numeric


def compute_completion_hash(chunks: list[dict[str, Any]]) -> str:
    """預檢區塊負載（含 NUL 位元組拒斥）並計算與 SQL 端一致的確定性摘要。"""
    if not isinstance(chunks, (list, tuple)) or not 1 <= len(chunks) <= 1000:
        raise WorkerInvalidPayloadError("invalid completion chunks")
    expected_keys = frozenset(
        {"page_start", "page_end", "content", "parser_version", "chunker_version"}
    )
    acc: list[str] = []
    for item in chunks:
        if not isinstance(item, dict) or frozenset(item.keys()) != expected_keys:
            raise WorkerInvalidPayloadError("invalid completion chunks")
        ps = item["page_start"]
        pe = item["page_end"]
        content = item["content"]
        pv = item["parser_version"]
        cv = item["chunker_version"]
        if (
            type(ps) is not int
            or type(pe) is not int
            or ps < 1
            or ps > 100
            or pe < ps
            or pe > 100
            or not isinstance(content, str)
            or "\x00" in content
            or not content.strip()
            or not isinstance(pv, str)
            or "\x00" in pv
            or not 1 <= len(pv) <= 128
            or not isinstance(cv, str)
            or "\x00" in cv
            or not 1 <= len(cv) <= 128
        ):
            raise WorkerInvalidPayloadError("invalid completion chunks")
        c_bytes = content.encode("utf-8")
        if len(c_bytes) > 16384:
            raise WorkerInvalidPayloadError("invalid completion chunks")
        pv_bytes = pv.encode("utf-8")
        cv_bytes = cv.encode("utf-8")
        c_digest = sha256(c_bytes).hexdigest()
        acc.append(f"{ps}:{pe}:{len(c_bytes)}:{c_digest}:{len(pv_bytes)}:{pv}:{len(cv_bytes)}:{cv};")
    serialized = json.dumps(chunks, ensure_ascii=False).encode("utf-8")
    if len(serialized) > 2_097_152:
        raise WorkerInvalidPayloadError("invalid completion chunks")
    return sha256("".join(acc).encode("utf-8")).hexdigest()


def validate_broker_lease(lease: BrokerLease, expected_tenant_id: UUID) -> None:
    """核對單租戶組態、UUID 型別、儲存鍵格式與時間區間。"""
    ids = (
        lease.job_id,
        lease.tenant_id,
        lease.document_id,
        lease.version_id,
        lease.generation,
        lease.token,
        lease.binding_id,
        expected_tenant_id,
    )
    if any(not isinstance(v, UUID) for v in ids) or lease.tenant_id != expected_tenant_id:
        raise ValueError("invalid lease identity")
    expected_key = f"{expected_tenant_id}/{lease.document_id}/{lease.version_id}/{lease.generation}.pdf"
    if lease.storage_key != expected_key or not isinstance(lease.digest, str):
        raise ValueError("invalid lease storage key")
    if len(lease.digest) != 64 or any(ch not in "0123456789abcdef" for ch in lease.digest):
        raise ValueError("invalid lease digest")
    if lease.expected_size is not None and (
        type(lease.expected_size) is not int or not 5 <= lease.expected_size <= 10 * 1024 * 1024
    ):
        raise ValueError("invalid expected size")
    if not isinstance(lease.expires_at, datetime) or lease.expires_at.tzinfo is None:
        raise ValueError("lease expires_at must be timezone-aware")


def claim_broker_lease(
    db: SqlBrokerDatabase,
    expected_tenant_id: UUID,
    job_id: UUID,
    *,
    clock: Callable[[], float] = time.monotonic,
    safety_margin: float = 0.5,
) -> BrokerLease | None:
    """在確認 claim COMMIT 成功後才建立不可變 BrokerLease 與單調時鐘上界。"""
    if not isinstance(expected_tenant_id, UUID) or not isinstance(job_id, UUID):
        raise ValueError("invalid tenant or job identifier")
    margin = _validate_positive_finite(safety_margin, "safety_margin", maximum=30.0)
    claim_started = clock()
    row = _run_tx(db, lambda: db.claim(job_id))
    if row is None:
        return None
    lease = BrokerLease(
        job_id=row["job_id"],
        tenant_id=expected_tenant_id,
        document_id=row["document_id"],
        version_id=row["version_id"],
        generation=row["generation"],
        storage_key=row["storage_key"],
        digest=row["digest"],
        expected_size=row["expected_size"],
        token=row["token"],
        binding_id=row["binding_id"],
        expires_at=row["expires_at"],
        claim_started_mono=claim_started,
        lease_deadline_mono=claim_started + 120.0 - margin,
    )
    if lease.job_id != job_id:
        raise ValueError("claimed job mismatch")
    validate_broker_lease(lease, expected_tenant_id)
    return lease


def issue_stage_permit(
    db: SqlBrokerDatabase,
    lease: BrokerLease,
    stage: Literal["fetch", "parse"],
    *,
    ttl_seconds: int = 30,
    prev_permit: StagePermit | None = None,
    clock: Callable[[], float] = time.monotonic,
    safety_margin: float = 0.5,
) -> StagePermit:
    """核發短期階段許可並以單調時鐘計算本地硬截止。"""
    if stage not in ("fetch", "parse"):
        raise ValueError("invalid stage")
    if isinstance(ttl_seconds, bool) or not isinstance(ttl_seconds, int) or not 1 <= ttl_seconds <= 60:
        raise ValueError("invalid ttl_seconds")
    margin = _validate_positive_finite(safety_margin, "safety_margin", maximum=10.0)
    if stage == "parse":
        if (
            prev_permit is None
            or prev_permit.stage != "fetch"
            or prev_permit.job_id != lease.job_id
            or prev_permit.token != lease.token
        ):
            raise ValueError("valid fetch permit required before parse")
    elif prev_permit is not None:
        raise ValueError("fetch stage must not take prev_permit")

    rpc_started = clock()
    row = _run_tx(
        db,
        lambda: db.issue_stage_permit(
            lease.job_id,
            lease.token,
            lease.generation,
            stage,
            ttl_seconds,
            None if prev_permit is None else prev_permit.permit_id,
        ),
    )
    issued_at: datetime = row["issued_at"]
    expires_at: datetime = row["expires_at"]
    if (
        not isinstance(issued_at, datetime)
        or issued_at.tzinfo is None
        or not isinstance(expires_at, datetime)
        or expires_at.tzinfo is None
        or expires_at <= issued_at
    ):
        raise WorkerDatabaseError("invalid permit timestamps")
    ttl = (expires_at - issued_at).total_seconds()
    deadline_mono = min(lease.lease_deadline_mono, rpc_started + ttl - margin)
    return StagePermit(
        permit_id=row["permit_id"],
        job_id=lease.job_id,
        tenant_id=lease.tenant_id,
        token=lease.token,
        generation=lease.generation,
        binding_id=lease.binding_id,
        stage=stage,
        issued_at=issued_at,
        expires_at=expires_at,
        issued_started_mono=rpc_started,
        deadline_mono=deadline_mono,
    )


def _best_effort_cancel(db: Any, lease: BrokerLease, reason: str) -> None:
    """以完整租約身分嘗試收斂工作；引擎脫敏設定漂移（UnsafeWorkerConfiguration）絕不吞噬。"""
    if not isinstance(lease, BrokerLease):
        raise ValueError("BrokerLease required for cancel_lease")
    try:
        _run_tx(
            db,
            lambda: db.cancel_lease(
                lease.job_id,
                lease.token,
                lease.generation,
                lease.binding_id,
                reason,
            ),
        )
    except UnsafeWorkerConfiguration:
        raise
    except Exception:
        pass


def _best_effort_fail(db: Any, lease: BrokerLease, reason: str) -> None:
    try:
        _run_tx(db, lambda: db.fail(lease.job_id, lease.token, lease.generation, reason))
    except UnsafeWorkerConfiguration:
        raise
    except Exception:
        pass


_pending_session_owners: set[Any] = set()
_pending_session_owners_lock = threading.Lock()


class _BrokerSessionOwner:
    """避免續租逾時後，其他執行緒同時使用或關閉該 Session。"""

    def __init__(self, session: Any) -> None:
        self._session = session
        self._lock = threading.Lock()
        self._active = 0
        self._closing = False
        self._requested = False
        with _pending_session_owners_lock:
            _pending_session_owners.add(self)

    def begin(self) -> None:
        """登記一次使用權；關閉已被要求後不得再新增使用者。"""
        with self._lock:
            if self._requested:
                raise RuntimeError("broker session is closing")
            self._active += 1

    def end(self) -> None:
        """釋放一次使用權；須與 begin 成對，關閉已被要求且使用數歸零時才排程關閉。"""
        with self._lock:
            self._active -= 1
            self._schedule_close_locked()

    def request_close(self) -> None:
        """停止新增使用權；仍有使用者時延後關閉 Session。"""
        with self._lock:
            self._requested = True
            self._schedule_close_locked()

    def _schedule_close_locked(self) -> None:
        """呼叫端須持有鎖；已要求關閉、使用數為零且尚未排程時才啟動關閉。"""
        if self._requested and self._active == 0 and not self._closing:
            self._closing = True
            threading.Thread(target=self._close, daemon=True, name="index-broker-session-close").start()

    def _close(self) -> None:
        try:
            self._session.close()
        except Exception:
            # 關閉結果不明時保留擁有權，不能宣稱釋放成功。
            return
        with _pending_session_owners_lock:
            _pending_session_owners.discard(self)


def _renew_bounded(
    broker_db: Any,
    lease: BrokerLease,
    permit: StagePermit,
    renew_ttl_seconds: int,
    wait_budget: float,
) -> datetime:
    """於背景執行緒呼叫 renew_stage_permit 并受嚴格 wait_budget 限制，防止 DB 阻塞穿透硬截止。"""
    if wait_budget <= 0:
        raise TimeoutError("stage permit deadline exceeded")
    executor = ThreadPoolExecutor(max_workers=1)
    owner = getattr(broker_db, "_session_owner", None)
    if owner is not None:
        owner.begin()

    def renew():
        try:
            return _run_tx(broker_db, lambda: broker_db.renew_stage_permit(
                lease.job_id, lease.token, lease.generation, permit.permit_id, renew_ttl_seconds,
            ))
        finally:
            if owner is not None:
                owner.end()

    # 若提交本身遭非同步中斷，保留 owner；不能猜測工作是否已啟動。
    future = executor.submit(renew)
    if owner is not None:
        future.add_done_callback(lambda completed: owner.end() if completed.cancelled() else None)
    try:
        return future.result(timeout=wait_budget)
    except FutureTimeoutError:
        raise TimeoutError("renew stage permit timed out") from None
    finally:
        executor.shutdown(wait=False, cancel_futures=True)


def run_with_stage_watchdog(
    broker_db: Any,
    lease: BrokerLease,
    permit: StagePermit,
    launcher: Callable[[float], SupervisedTaskHandle],
    *,
    verify_interval: float = 5.0,
    renew_ttl_seconds: int = 30,
    reap_timeout: float = 5.0,
    safety_margin: float = 0.5,
    clock: Callable[[], float] = time.monotonic,
) -> StageResult:
    """以單調時鐘硬截止與有界週期重驗監督受控子程序，任何違規立即強殺回收並丟棄輸出。"""
    v_interval = _validate_positive_finite(verify_interval, "verify_interval", maximum=30.0)
    r_timeout = _validate_positive_finite(reap_timeout, "reap_timeout", maximum=30.0)
    margin = _validate_positive_finite(safety_margin, "safety_margin", maximum=10.0)
    if isinstance(renew_ttl_seconds, bool) or not isinstance(renew_ttl_seconds, int) or not 1 <= renew_ttl_seconds <= 60:
        raise ValueError("invalid renew_ttl_seconds")
    if (
        permit.job_id != lease.job_id
        or permit.tenant_id != lease.tenant_id
        or permit.token != lease.token
        or permit.generation != lease.generation
        or permit.binding_id != lease.binding_id
    ):
        raise ValueError("permit does not match lease")

    hard_deadline = min(permit.deadline_mono, lease.lease_deadline_mono)
    if clock() >= hard_deadline:
        _best_effort_cancel(broker_db, lease, "watchdog_timeout")
        raise TimeoutError("stage permit deadline exceeded")

    try:
        handle = launcher(hard_deadline)
    except StageStartupExpired:
        # 確認尚未建立子程序後，嘗試取消對應租約。
        _best_effort_cancel(broker_db, lease, "watchdog_timeout")
        raise
    next_verify = clock() + v_interval
    original_hard_deadline = hard_deadline
    deferred = isinstance(handle, _DeferredStage)
    startup_cancel_reason: str | None = None
    reap_attempted = False
    reap_ok = False

    def reap_once() -> bool:
        nonlocal reap_attempted, reap_ok
        if not reap_attempted:
            reap_attempted = True
            reap_ok = bool(handle.kill_and_reap(r_timeout))
        return reap_ok

    try:
        if deferred:
            try:
                handle.wait_ready(hard_deadline - clock())
            except TimeoutError:
                startup_cancel_reason = "watchdog_timeout"
                raise
            # 只用既有的有界交易重驗，啟動階段不延長原始硬截止。
            remaining = hard_deadline - clock()
            if remaining <= 0:
                startup_cancel_reason = "watchdog_timeout"
                raise TimeoutError("stage permit deadline exceeded")
            try:
                _renew_bounded(broker_db, lease, permit, renew_ttl_seconds, remaining)
            except WorkerAuthorizationError:
                startup_cancel_reason = "authorization_revoked"
                raise
            # 重驗逾時可能仍佔用 Session，此路徑不設定取消原因。
            if clock() >= hard_deadline:
                startup_cancel_reason = "watchdog_timeout"
                raise TimeoutError("stage permit deadline exceeded")
            try:
                handle.activate()
            except TimeoutError:
                startup_cancel_reason = "watchdog_timeout"
                raise
        while True:
            now = clock()
            if now >= hard_deadline:
                if not reap_once():
                    raise RuntimeError("supervised child failed to terminate")
                handle.discard()
                _best_effort_cancel(broker_db, lease, "watchdog_timeout")
                raise TimeoutError("stage permit deadline exceeded")

            if now >= next_verify:
                remaining_budget = hard_deadline - now
                try:
                    new_exp = _renew_bounded(
                        broker_db, lease, permit, renew_ttl_seconds, remaining_budget
                    )
                except WorkerAuthorizationError:
                    if not reap_once():
                        raise RuntimeError("supervised child failed to terminate")
                    handle.discard()
                    _best_effort_cancel(broker_db, lease, "authorization_revoked")
                    raise
                except TimeoutError:
                    # _renew_bounded 逾時後背景執行緒可能仍佔用同一 broker_db Session，絕不併發呼叫取消。
                    if not reap_once():
                        raise RuntimeError("supervised child failed to terminate")
                    handle.discard()
                    raise
                except Exception:
                    if not reap_once():
                        raise RuntimeError("supervised child failed to terminate")
                    handle.discard()
                    _best_effort_cancel(broker_db, lease, "watchdog_timeout")
                    raise

                # 以原 issued_started_mono 為基準計算新硬截止，絕不盲目疊加本地時鐘。
                ttl_from_issue = (new_exp - permit.issued_at).total_seconds()
                hard_deadline = min(
                    lease.lease_deadline_mono,
                    permit.issued_started_mono + ttl_from_issue - margin,
                )
                if deferred:
                    # 下載子程序的獨立計時器不接受續期指令。
                    hard_deadline = min(original_hard_deadline, hard_deadline)
                permit = replace(permit, expires_at=new_exp, deadline_mono=hard_deadline)
                if clock() >= hard_deadline:
                    if not reap_once():
                        raise RuntimeError("supervised child failed to terminate")
                    handle.discard()
                    _best_effort_cancel(broker_db, lease, "watchdog_timeout")
                    raise TimeoutError("stage permit deadline exceeded")
                next_verify = clock() + v_interval
                continue

            wait_slice = min(next_verify - now, hard_deadline - now, 5.0)
            exit_code = handle.wait(max(0.0, wait_slice))
            if exit_code is not None:
                if clock() >= hard_deadline:
                    handle.discard()
                    _best_effort_cancel(broker_db, lease, "watchdog_timeout")
                    raise TimeoutError("stage permit deadline exceeded")
                if exit_code != 0:
                    raw_reason = getattr(handle, "failure_reason", None)
                    if callable(raw_reason):
                        raw_reason = raw_reason()
                    safe_reason = (
                        raw_reason
                        if raw_reason in ("invalid_pdf", "no_text", "limit", "transient")
                        else None
                    )
                    handle.discard()
                    raise WorkerStageProcessError(
                        "supervised stage execution failed",
                        exit_code=exit_code,
                        failure_reason=safe_reason,
                    )
                output = bytes(handle.read_result())
                handle.discard()
                return StageResult(output=output, permit=permit)
    except BaseException:
        cleanup_ok = False
        try:
            cleanup_ok = reap_once()
        except BaseException:
            cleanup_ok = False
        finally:
            try:
                handle.discard()
            except BaseException:
                cleanup_ok = False
        if not cleanup_ok:
            raise RuntimeError("supervised stage cleanup unconfirmed") from None
        if startup_cancel_reason is not None:
            _best_effort_cancel(broker_db, lease, startup_cancel_reason)
        raise


def _close_quietly(db: Any) -> None:
    close_fn = getattr(db, "close", None)
    if callable(close_fn):
        try:
            close_fn()
        except Exception:
            pass


def commit_chunks_with_reconcile(
    writer_db: Any,
    lease: BrokerLease,
    parse_permit: StagePermit,
    chunks: list[dict[str, Any]],
    *,
    reconcile_db_factory: Callable[[], Any],
    broker_db: Any | None = None,
    clock: Callable[[], float] = time.monotonic,
    safety_margin: float = 0.5,
) -> str:
    """僅呼叫一次 finish；若結果不明則以獨立新連線無原文對帳，絕不重試 finish。"""
    if (
        parse_permit.stage != "parse"
        or parse_permit.job_id != lease.job_id
        or parse_permit.token != lease.token
        or parse_permit.generation != lease.generation
    ):
        raise ValueError("valid parse permit required for finish")
    margin = _validate_positive_finite(safety_margin, "safety_margin", maximum=10.0)
    expected_hash = compute_completion_hash(chunks)
    if clock() >= min(parse_permit.deadline_mono, lease.lease_deadline_mono) - margin:
        if broker_db is not None:
            _best_effort_cancel(broker_db, lease, "watchdog_timeout")
        raise TimeoutError("insufficient remaining permit time for finish")

    needs_reconcile = False
    try:
        returned_hash = _run_tx(
            writer_db,
            lambda: writer_db.finish(
                lease.job_id,
                lease.token,
                lease.generation,
                parse_permit.permit_id,
                chunks,
            ),
        )
        if returned_hash != expected_hash:
            raise WorkerDatabaseError("completion hash mismatch") from None
        return expected_hash
    except WorkerAuthorizationError:
        if broker_db is not None:
            _best_effort_cancel(broker_db, lease, "authorization_revoked")
        raise
    except WorkerInvalidPayloadError:
        raise
    except WorkerCommitUnknownError:
        needs_reconcile = True

    if needs_reconcile:
        # 離開 except 區塊後使用獨立新鮮主庫連線僅傳入雜湊對帳，確保 __context__ 完全淨空。
        reconcile_db = reconcile_db_factory()
        try:
            w_sess = getattr(writer_db, "session", None)
            r_sess = getattr(reconcile_db, "session", None)
            if reconcile_db is writer_db or (w_sess is not None and r_sess is w_sess):
                raise UnsafeWorkerConfiguration("reconcile database session must be separate from writer") from None
            outcome = _run_tx(
                reconcile_db,
                lambda: reconcile_db.reconcile_completion(
                    lease.job_id,
                    lease.token,
                    lease.generation,
                    expected_hash,
                ),
            )
            if outcome == "completed_match":
                return expected_hash
            if outcome == "completed_mismatch":
                raise WorkerDatabaseError("index completion reconciliation mismatch") from None
            raise WorkerDatabaseError("index completion not confirmed") from None
        finally:
            _close_quietly(reconcile_db)


def _parse_sandbox_json_output(raw: bytes) -> tuple[str, list[str]]:
    """嚴格解析並驗證無憑證 Parser 的 stdout JSON 輸出，視同不可信輸入（含 NUL 拒斥）。"""
    if not isinstance(raw, bytes) or len(raw) > 12_000_000:
        raise WorkerInvalidPayloadError("invalid parser output size")
    try:
        decoded = json.loads(raw.decode("ascii"))
    except Exception:
        raise WorkerInvalidPayloadError("invalid parser output encoding") from None
    if not isinstance(decoded, dict) or frozenset(decoded.keys()) != frozenset({"parser_version", "pages"}):
        raise WorkerInvalidPayloadError("invalid parser output structure")
    pv = decoded["parser_version"]
    pages = decoded["pages"]
    if (
        not isinstance(pv, str)
        or "\x00" in pv
        or not 1 <= len(pv) <= 128
        or not isinstance(pages, list)
        or not 1 <= len(pages) <= 100
        or any(not isinstance(p, str) or "\x00" in p for p in pages)
    ):
        raise WorkerInvalidPayloadError("invalid parser output fields")
    return pv, pages


def execute_supervised_index_job(
    *,
    broker_db_factory: Callable[[], Any],
    writer_db_factory: Callable[[], Any],
    reconcile_db_factory: Callable[[], Any],
    expected_tenant_id: UUID,
    job_id: UUID,
    fetch_launcher: Callable[[BrokerLease, StagePermit, float], SupervisedTaskHandle],
    parse_launcher: Callable[[bytes, float], SupervisedTaskHandle],
    verify_interval: float = 5.0,
    permit_ttl_seconds: int = 30,
    reap_timeout: float = 5.0,
    safety_margin: float = 0.5,
    clock: Callable[[], float] = time.monotonic,
) -> str | None:
    """受控的隔離索引工作編排入口（須注入受監督 fetch 與無憑證 parse 啟動器）。"""
    broker_db = broker_db_factory()
    writer_db = writer_db_factory()
    if broker_db is writer_db or getattr(broker_db, "session", None) is getattr(writer_db, "session", object()):
        raise UnsafeWorkerConfiguration("broker and writer database sessions must be separate")
    b_session = getattr(broker_db, "session", None)
    w_session = getattr(writer_db, "session", None)
    if b_session is not None and w_session is not None:
        b_bind = b_session.get_bind()
        w_bind = w_session.get_bind()
        if b_bind is w_bind or getattr(b_bind, "engine", b_bind) is getattr(w_bind, "engine", w_bind):
            raise UnsafeWorkerConfiguration("broker and writer database engines must be separate")
        b_url = getattr(getattr(b_bind, "engine", b_bind), "url", None)
        w_url = getattr(getattr(w_bind, "engine", w_bind), "url", None)
        if b_url is not None and w_url is not None and b_url.username == w_url.username:
            raise UnsafeWorkerConfiguration("broker and writer database logins must be separate")

    lease = claim_broker_lease(
        broker_db, expected_tenant_id, job_id, clock=clock, safety_margin=safety_margin
    )
    if lease is None:
        return None

    pdf_bytes = b""
    parser_raw = b""
    fetch_result = None
    parse_result = None
    pages: list[str] = []
    chunk_objs: tuple[Any, ...] = ()
    chunks: list[dict[str, Any]] = []
    try:
        try:
            fetch_permit = issue_stage_permit(
                broker_db, lease, "fetch", ttl_seconds=permit_ttl_seconds,
                clock=clock, safety_margin=safety_margin,
            )
        except WorkerAuthorizationError:
            _best_effort_cancel(broker_db, lease, "authorization_revoked")
            raise

        fetch_result = run_with_stage_watchdog(
            broker_db,
            lease,
            fetch_permit,
            lambda deadline: fetch_launcher(lease, fetch_permit, deadline),
            verify_interval=verify_interval,
            renew_ttl_seconds=permit_ttl_seconds,
            reap_timeout=reap_timeout,
            safety_margin=safety_margin,
            clock=clock,
        )
        pdf_bytes = fetch_result.output
        fetch_permit = fetch_result.permit
        fetch_result = None
        pdf_invalid = False
        try:
            pdf_bytes = validate_pdf(lease, pdf_bytes)
        except ValueError:
            pdf_invalid = True
        if pdf_invalid:
            _best_effort_fail(broker_db, lease, "invalid_pdf")
            raise WorkerInvalidPayloadError("stored pdf verification failed") from None

        try:
            parse_permit = issue_stage_permit(
                broker_db, lease, "parse", ttl_seconds=permit_ttl_seconds,
                prev_permit=fetch_permit, clock=clock, safety_margin=safety_margin,
            )
        except WorkerAuthorizationError:
            _best_effort_cancel(broker_db, lease, "authorization_revoked")
            raise

        # Parser 僅接收經驗證之原始 PDF bytes，絕不接收任何租約、token、DB 或 MinIO 憑證。
        parser_fail_reason: str | None = None
        try:
            parse_result = run_with_stage_watchdog(
                broker_db,
                lease,
                parse_permit,
                lambda deadline: parse_launcher(pdf_bytes, deadline),
                verify_interval=verify_interval,
                renew_ttl_seconds=permit_ttl_seconds,
                reap_timeout=reap_timeout,
                safety_margin=safety_margin,
                clock=clock,
            )
            parser_raw = parse_result.output
            parse_permit = parse_result.permit
            parse_result = None
        except WorkerStageProcessError as exc:
            if exc.failure_reason in ("invalid_pdf", "no_text", "limit"):
                parser_fail_reason = exc.failure_reason
            else:
                raise
        if parser_fail_reason is not None:
            _best_effort_fail(broker_db, lease, parser_fail_reason)
            raise WorkerInvalidPayloadError("parser container rejected pdf") from None
        fail_reason: str | None = None
        try:
            parser_version, pages = _parse_sandbox_json_output(parser_raw)
            chunk_objs = chunk_pages(
                pages,
                Source(lease.tenant_id, lease.document_id, lease.version_id, lease.generation),
                parser_version=parser_version,
            )
        except ChunkLimitError:
            fail_reason = "limit"
        except WorkerInvalidPayloadError:
            fail_reason = "invalid_pdf"
        except ValueError as exc:
            fail_reason = "no_text" if "no text" in str(exc) else "invalid_pdf"
        if fail_reason is not None:
            _best_effort_fail(broker_db, lease, fail_reason)
            raise WorkerInvalidPayloadError("parsed document chunks rejected") from None

        chunks = [
            {
                "page_start": item.page_start,
                "page_end": item.page_end,
                "content": item.content,
                "parser_version": item.parser_version,
                "chunker_version": item.chunker_version,
            }
            for item in chunk_objs
        ]
        return commit_chunks_with_reconcile(
            writer_db,
            lease,
            parse_permit,
            chunks,
            reconcile_db_factory=reconcile_db_factory,
            broker_db=broker_db,
            clock=clock,
            safety_margin=safety_margin,
        )
    finally:
        fetch_result = None
        parse_result = None
        pdf_bytes = b""
        parser_raw = b""
        pages = []
        chunk_objs = ()
        chunks = []
