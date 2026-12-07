"""向量工作自動登錄器（VectorJobRegistrar）核心。

職責：以專屬受限 LOGIN（``agent_vector_registrar``，屬於 ``agent_runtime`` TCB）週期性掃描
``vector_index.list_initial_candidates``，並對每個候選以決定性 ``request_key`` 呼叫
``vector_index.accept_initial``。授權、五維 epoch、唯一性與冪等由資料庫函式在鎖下權威處理；
本模組只是「提示來源」與重試節制，絕不自行判斷授權。

設計邊界（M2-05-DESIGN §1.2、§1.3、附錄 A）：

* 嚴禁匯入 ``src.settings`` 與 ``src.db``：前者載入即讀 ``.env`` 並依賴 ``DATABASE_URL``，
  後者載入即建立未隱藏參數的共用 Engine；兩者都會破壞獨立設定與去識別化契約。
* 設定只讀 ``os.environ``，不讀 ``.env``，連線只用 ``VECTOR_REGISTRAR_DATABASE_URL``。
* 日誌、例外訊息只含固定文字、例外類別名、SQLSTATE、UUID、階段與耗時；絕不輸出 ``str(exc)``，
  避免連線字串、SQL 參數與 Chunk 內容外洩。

本版範圍：M2-05-1 核心（設定、Manifest、安全 Engine、``verify_ready``、``request_key``、``run_once``）
與 M2-05-2 狀態機（``run_once`` 游標跨輪保留、唯讀掃描交易、``run_forever`` 輪詢與退避）。
CLI ``main()`` 與訊號處理屬 M2-05-3，於檔尾以 TODO 標示，目前刻意不提供半成品。
"""

from __future__ import annotations

import json
import logging
import math
import os
import random
import re
import stat
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable, Mapping
from uuid import UUID

from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine, make_url
from sqlalchemy.exc import DBAPIError, InterfaceError, OperationalError

from .embedding_provider import ModelSpec

logger = logging.getLogger("vector_job_registrar")

# ---------------------------------------------------------------------------
# 常數
# ---------------------------------------------------------------------------

#: 固定值 a310cf47-4819-5694-b2b2-463679304d38；變更即破壞既有冪等鍵，須走新版本標籤。
VECTOR_INITIAL_REQUEST_NAMESPACE = uuid.uuid5(
    uuid.NAMESPACE_OID, "enterprise-ai-operations-agent:vector-initial-admission:v1"
)

REQUIRED_PROFILE_VERSION = "hybrid_v1"
MAX_MANIFEST_BYTES = 65536
LOCK_TIMEOUT_SQL = "SET LOCAL lock_timeout = '2000ms'"
STATEMENT_TIMEOUT_SQL = "SET LOCAL statement_timeout = '5000ms'"
DEFAULT_MAX_DRAIN_BATCHES = 10
MAX_DRAIN_BATCHES_LIMIT = 1000
COOLDOWN_MAX_ENTRIES = 10_000
COOLDOWN_MAX_SECONDS = 60.0
CONSECUTIVE_LOCK_TIMEOUT_LIMIT = 3

_HASH_RE = re.compile(r"[0-9a-f]{64}")
_ENV_PREFIX = "VECTOR_REGISTRAR_"

# 單筆暫時性 SQLSTATE（與 vector_index_worker 一致）。
_TRANSIENT_SQLSTATES = frozenset({"40001", "40P01", "55P03", "57014", "57P01", "57P02", "57P03"})
# 單筆階段即使被驅動包成任意 DBAPIError 子類，仍依 SQLSTATE 歸為單筆暫時性。
_ITEM_TRANSIENT_SQLSTATES = frozenset({"55P03", "40001", "40P01", "57014"})
_FATAL_SQLSTATES = frozenset({"3D000", "3F000", "42883", "42P01"})
_SCAN_FATAL_SQLSTATES = _FATAL_SQLSTATES | {"42501", "22023"}


class UnsafeWorkerConfiguration(RuntimeError):
    """設定、Engine 或連線期實證不符安全契約；呼叫端必須 Fail-Closed 拒絕啟動。

    訊息一律是固定去識別化文字，不得內嵌 URL、路徑或驅動例外原文。
    """


class RegistrarFatalError(RuntimeError):
    """執行期遇到不可重試的系統性錯誤（權限、結構、認證）；``run_once`` 以此中止並以非零碼退出，由部署者處理（Compose 刻意不設 restart）。

    Attributes:
        stage: ``scan`` 或 ``register``。
        sqlstate: 安全萃取的 SQLSTATE，可能為 ``None``。
        cause_type: 原始例外類別名（不含訊息）。
    """

    def __init__(self, stage: str, sqlstate: str | None, cause_type: str) -> None:
        super().__init__(f"registrar fatal error stage={stage} sqlstate={sqlstate} cause={cause_type}")
        self.stage = stage
        self.sqlstate = sqlstate
        self.cause_type = cause_type


def _log(level: int, event: str, **fields: object) -> None:
    """輸出結構化日誌；呼叫端只能傳入類別名、SQLSTATE、UUID、階段、耗時等安全欄位。"""
    if logger.isEnabledFor(level):
        logger.log(level, "%s %s", event, " ".join(f"{k}={v}" for k, v in fields.items()))


# ---------------------------------------------------------------------------
# request_key（U1）
# ---------------------------------------------------------------------------


def _require_hash(value: object) -> str:
    if type(value) is not str or _HASH_RE.fullmatch(value) is None:
        raise ValueError("model_spec_hash must be 64 lowercase hex characters")
    return value


def derive_initial_request_key(tenant_id: UUID, source_parse_job_id: UUID, model_spec_hash: str) -> UUID:
    """推導 ``accept_initial`` 的決定性冪等鍵。

    必須是 ``(tenant, source job, model hash)`` 的純函式：``accept_initial`` 依
    ``UNIQUE(tenant_id, request_id)`` 對相同鍵回 ``replay``，若並行或逾時重試改用隨機鍵，
    會撞上 ``vector_initial_once`` 而變成 ``22023`` 衝突。

    Args:
        tenant_id: 租戶 UUID 實例。
        source_parse_job_id: 已完成解析工作的 UUID 實例。
        model_spec_hash: 64 位小寫 hex；大寫或空白會被拒絕，避免同模型產生不同鍵。

    Returns:
        UUIDv5 request key。

    Raises:
        ValueError: 輸入型別或格式不符（訊息不含輸入值）。
    """
    if not isinstance(tenant_id, UUID) or not isinstance(source_parse_job_id, UUID):
        raise ValueError("tenant_id and source_parse_job_id must be UUID instances")
    _require_hash(model_spec_hash)
    payload = f"v1|initial|{str(tenant_id).lower()}|{str(source_parse_job_id).lower()}|{model_spec_hash}"
    return uuid.uuid5(VECTOR_INITIAL_REQUEST_NAMESPACE, payload)


# ---------------------------------------------------------------------------
# Manifest 安全讀取（U5、附錄 A.4）
# ---------------------------------------------------------------------------


def _reject_constant(_name: str) -> Any:
    raise ValueError("non-finite json constant")


def _read_bounded(fd: int) -> bytes:
    """最多讀 65537 bytes；超過 64 KiB 視為違規，避免大檔耗盡記憶體。"""
    chunks: list[bytes] = []
    total = 0
    while total <= MAX_MANIFEST_BYTES:
        chunk = os.read(fd, MAX_MANIFEST_BYTES + 1 - total)
        if not chunk:
            break
        chunks.append(chunk)
        total += len(chunk)
    data = b"".join(chunks)
    if len(data) > MAX_MANIFEST_BYTES:
        raise UnsafeWorkerConfiguration("model manifest is invalid: too large")
    return data


def _read_manifest_bytes_posix(path: str) -> bytes:
    """POSIX：``O_NOFOLLOW`` 開檔後以 ``fstat`` 驗證一般檔與大小；無論成敗皆關閉 fd。"""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0))
    except OSError:
        raise UnsafeWorkerConfiguration("model manifest is invalid: cannot open") from None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_MANIFEST_BYTES:
            raise UnsafeWorkerConfiguration("model manifest is invalid: not a bounded regular file")
        return _read_bounded(fd)
    except OSError:
        raise UnsafeWorkerConfiguration("model manifest is invalid: read failed") from None
    finally:
        os.close(fd)


def _read_manifest_bytes_windows(path: str) -> bytes:
    """Windows 風格：``lstat`` 拒絕連結與 reparse point，開檔後以 ``(st_dev, st_ino)`` 複驗防 TOCTOU 替換。"""
    try:
        before = os.lstat(path)
    except OSError:
        raise UnsafeWorkerConfiguration("model manifest is invalid: cannot stat") from None
    reparse = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    if (
        stat.S_ISLNK(before.st_mode)
        or (getattr(before, "st_file_attributes", 0) & reparse)
        or not stat.S_ISREG(before.st_mode)
    ):
        raise UnsafeWorkerConfiguration("model manifest is invalid: link or non-regular file")
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_BINARY", 0))
    except OSError:
        raise UnsafeWorkerConfiguration("model manifest is invalid: cannot open") from None
    try:
        after = os.fstat(fd)
        if not stat.S_ISREG(after.st_mode) or after.st_size > MAX_MANIFEST_BYTES:
            raise UnsafeWorkerConfiguration("model manifest is invalid: not a bounded regular file")
        if (after.st_dev, after.st_ino) != (before.st_dev, before.st_ino):
            raise UnsafeWorkerConfiguration("model manifest is invalid: file replaced")
        return _read_bounded(fd)
    except OSError:
        raise UnsafeWorkerConfiguration("model manifest is invalid: read failed") from None
    finally:
        os.close(fd)


def _read_manifest_bytes(path: str) -> bytes:
    if os.name == "posix" and hasattr(os, "O_NOFOLLOW"):
        return _read_manifest_bytes_posix(path)
    return _read_manifest_bytes_windows(path)


def _manifest_str(raw: Mapping[str, object], key: str, *, default: str | None = None) -> str:
    if key not in raw and default is not None:
        return default
    value = raw.get(key)
    if type(value) is not str:
        raise UnsafeWorkerConfiguration("model manifest is invalid: field type")
    return value


def model_spec_hash_from_manifest(path: str) -> str:
    """安全讀取本機 manifest 並回傳 ``ModelSpec.spec_hash``，硬性要求 ``hybrid_v1``。

    Raises:
        UnsafeWorkerConfiguration: 符號連結、非一般檔、超過 64 KiB、JSON 含 NaN／Infinity、
            欄位型別（含以 ``bool`` 冒充整數）錯誤或 ``profile_version`` 不是 ``hybrid_v1``。
            訊息不含路徑或原文。
    """
    data = _read_manifest_bytes(path)
    try:
        raw = json.loads(data.decode("utf-8"), parse_constant=_reject_constant)
    except (ValueError, UnicodeDecodeError, RecursionError):
        raise UnsafeWorkerConfiguration("model manifest is invalid: json") from None
    if type(raw) is not dict:
        raise UnsafeWorkerConfiguration("model manifest is invalid: top level")
    profile = _manifest_str(raw, "profile_version")
    if profile != REQUIRED_PROFILE_VERSION:
        raise UnsafeWorkerConfiguration("model manifest is invalid: profile_version must be hybrid_v1")
    dimensions, vocab_size = raw.get("dimensions"), raw.get("vocab_size")
    if type(dimensions) is not int or type(vocab_size) is not int:
        raise UnsafeWorkerConfiguration("model manifest is invalid: integer field type")
    try:
        spec = ModelSpec(
            provider=_manifest_str(raw, "provider"),
            model=_manifest_str(raw, "model_id"),
            revision=_manifest_str(raw, "revision"),
            dimensions=dimensions,
            input_policy=_manifest_str(raw, "input_policy", default="reject_over_limit"),
            normalization=_manifest_str(raw, "normalization", default="l2-float32"),
            profile_version=profile,
            vocab_size=vocab_size,
        )
    except ValueError:
        raise UnsafeWorkerConfiguration("model manifest is invalid: model spec") from None
    return spec.spec_hash


# ---------------------------------------------------------------------------
# 設定（U2、U5）
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RegistrarConfig:
    """Registrar 的不可變設定。``database_url`` 排除於 ``repr``，避免憑證經日誌或回溯外洩。"""

    database_url: str = field(repr=False)
    model_spec_hash: str
    tenant_id: UUID | None = None
    poll_interval_seconds: float = 2.0
    batch_size: int = 50
    max_backoff_seconds: float = 30.0


def _env_optional(environ: Mapping[str, str], name: str) -> str | None:
    """空字串視為未提供；非空但純空白（含 tab）一律拒絕。"""
    value = environ.get(_ENV_PREFIX + name)
    if value is None or value == "":
        return None
    if value.strip() == "" or value != value.strip():
        raise UnsafeWorkerConfiguration(f"{_ENV_PREFIX}{name} must not contain surrounding whitespace")
    return value


def _env_number(environ: Mapping[str, str], name: str, default: float, lo: float, hi: float, *, integer: bool) -> Any:
    raw = _env_optional(environ, name)
    if raw is None:
        return default
    try:
        if integer:
            if not (raw.isascii() and raw.isdigit()):
                raise ValueError
            number: float = int(raw)
        else:
            number = float(raw)
    except ValueError:
        raise UnsafeWorkerConfiguration(f"{_ENV_PREFIX}{name} is not a valid number") from None
    if math.isnan(number) or not lo <= number <= hi:
        raise UnsafeWorkerConfiguration(f"{_ENV_PREFIX}{name} is out of range")
    return number


def _validated_url(raw: str | None) -> str:
    """驗證 URL 為 PostgreSQL；失敗只丟固定訊息並截斷例外鏈，避免帶出含密碼的原值。"""
    if raw is None or raw.strip() == "":
        raise UnsafeWorkerConfiguration(f"{_ENV_PREFIX}DATABASE_URL is required")
    if any(ch.isspace() for ch in raw):
        raise UnsafeWorkerConfiguration(f"{_ENV_PREFIX}DATABASE_URL is invalid")
    try:
        url = make_url(raw)
        ok = url.get_backend_name() == "postgresql"
    except Exception:  # noqa: BLE001 - 一律去識別化，不保留原例外
        raise UnsafeWorkerConfiguration(f"{_ENV_PREFIX}DATABASE_URL is invalid") from None
    if not ok:
        raise UnsafeWorkerConfiguration(f"{_ENV_PREFIX}DATABASE_URL is invalid")
    return raw


def load_registrar_config_from_env(environ: Mapping[str, str] | None = None) -> RegistrarConfig:
    """只從環境變數載入設定（語意見設計 §7.2）；不讀 ``.env``、不回退 ``DATABASE_URL``。

    Args:
        environ: 測試注入用；預設 ``os.environ``。

    Raises:
        UnsafeWorkerConfiguration: 任何缺漏、格式、範圍、空白語意或 hash／manifest 不一致。
    """
    env = os.environ if environ is None else environ
    url = _validated_url(env.get(_ENV_PREFIX + "DATABASE_URL"))

    tenant_id: UUID | None = None
    if _ENV_PREFIX + "TENANT_ID" in env:
        # 鍵存在但為空或空白一律拒絕，避免漏填時悄悄擴大為全租戶。
        raw_tenant = env[_ENV_PREFIX + "TENANT_ID"]
        try:
            tenant_id = UUID(raw_tenant)
            if raw_tenant != str(tenant_id):
                raise ValueError
        except (ValueError, AttributeError):
            raise UnsafeWorkerConfiguration(f"{_ENV_PREFIX}TENANT_ID must be a canonical lowercase UUID") from None

    hash_value = _env_optional(env, "MODEL_SPEC_HASH")
    if hash_value is not None and _HASH_RE.fullmatch(hash_value) is None:
        raise UnsafeWorkerConfiguration(f"{_ENV_PREFIX}MODEL_SPEC_HASH must be 64 lowercase hex characters")
    manifest_path = _env_optional(env, "MODEL_MANIFEST_PATH")
    manifest_hash = model_spec_hash_from_manifest(manifest_path) if manifest_path is not None else None
    if hash_value is None and manifest_hash is None:
        raise UnsafeWorkerConfiguration("model spec hash or manifest path is required")
    if hash_value is not None and manifest_hash is not None and hash_value != manifest_hash:
        raise UnsafeWorkerConfiguration("model spec hash does not match manifest")
    resolved_hash = hash_value if hash_value is not None else manifest_hash
    assert resolved_hash is not None

    return RegistrarConfig(
        database_url=url,
        model_spec_hash=resolved_hash,
        tenant_id=tenant_id,
        poll_interval_seconds=float(_env_number(env, "POLL_INTERVAL_SECONDS", 2.0, 0.5, 300.0, integer=False)),
        batch_size=int(_env_number(env, "BATCH_SIZE", 50, 1, 200, integer=True)),
        max_backoff_seconds=float(_env_number(env, "MAX_BACKOFF_SECONDS", 30.0, 1.0, 300.0, integer=False)),
    )


# ---------------------------------------------------------------------------
# 安全 Engine（U2、附錄 A.2）
# ---------------------------------------------------------------------------


def _norm_iso(value: object) -> str | None:
    return None if value is None else str(value).upper().replace("_", " ").strip()


def _assert_safe_engine(db_engine: Engine) -> None:
    """驗證 Engine 滿足 ``SET LOCAL`` 有效、不洩漏 SQL 與參數的契約。

    在建構、``verify_ready`` 與每次 ``run_once`` 前都要呼叫：Engine 可能由外部傳入，
    不能只相信工廠函式。順序與屬性位置對應 SQLAlchemy 2.x 實測（``echo_pool`` 實際存於
    ``pool.echo``；``create_engine(isolation_level=)`` 存於 ``dialect._on_connect_isolation_level``）。

    Raises:
        UnsafeWorkerConfiguration: 任一項不符，訊息固定。
    """
    base = getattr(db_engine, "engine", db_engine)
    pool = getattr(base, "pool", None)
    # SQLAlchemy 2.x 未設定時 echo 為 None（等同關閉），True／"debug" 皆視為開啟。
    if base.echo not in (None, False) or getattr(pool, "echo", None) not in (None, False):
        raise UnsafeWorkerConfiguration("registrar engine must not echo SQL or pool events")
    if base.hide_parameters is not True:
        raise UnsafeWorkerConfiguration("registrar engine must hide parameters")

    opt_iso = _norm_iso(db_engine.get_execution_options().get("isolation_level"))
    dialect_iso = _norm_iso(getattr(base.dialect, "_on_connect_isolation_level", None))
    seen = [v for v in (opt_iso, dialect_iso) if v is not None]
    if "AUTOCOMMIT" in seen or any(v != "READ COMMITTED" for v in seen) or not seen:
        raise UnsafeWorkerConfiguration("registrar engine isolation must be explicit READ COMMITTED")

    loggers = [
        logging.getLogger("sqlalchemy.engine"),
        logging.getLogger("sqlalchemy.engine.Engine"),
        logging.getLogger("sqlalchemy.pool"),
        getattr(base, "logger", None),
        getattr(pool, "logger", None) if pool is not None else None,
    ]
    for lg in loggers:
        # SQLAlchemy 在 INFO 就會記錄 SQL 文字（DEBUG 再加結果列）；§1.3 不得輸出 SQL 日誌，故 INFO 起即拒絕。
        if lg is not None and (lg.isEnabledFor(logging.INFO) or lg.getEffectiveLevel() <= logging.INFO):
            raise UnsafeWorkerConfiguration("sqlalchemy loggers must be WARNING or higher")


def build_registrar_engine(config: RegistrarConfig) -> Engine:
    """建立 Registrar 專用 Engine（不連線）：連線池有上限、READ COMMITTED、參數隱藏、連線層逾時。

    建立失敗以 ``from None`` 截斷例外鏈，避免驅動錯誤帶出含密碼的 URL。
    """
    try:
        engine = create_engine(
            config.database_url,
            echo=False,
            echo_pool=False,
            hide_parameters=True,
            isolation_level="READ COMMITTED",
            pool_size=2,
            max_overflow=2,
            pool_pre_ping=True,
            connect_args={
                "connect_timeout": 5,
                "options": "-c lock_timeout=2000ms -c statement_timeout=5000ms",
            },
        )
    except Exception:  # noqa: BLE001 - 去識別化
        raise UnsafeWorkerConfiguration("cannot build registrar engine") from None
    _assert_safe_engine(engine)
    return engine


# ---------------------------------------------------------------------------
# 錯誤分類（§4.2）
# ---------------------------------------------------------------------------


def extract_sqlstate(exc: BaseException) -> str | None:
    """沿有界因果鏈取 ``sqlstate``／``pgcode``；不解析訊息文字。"""
    curr: BaseException | None = exc
    visited: set[int] = set()
    for _ in range(8):
        if curr is None or id(curr) in visited:
            break
        visited.add(id(curr))
        orig = getattr(curr, "orig", None)
        state = getattr(orig, "sqlstate", None) or getattr(orig, "pgcode", None) or getattr(curr, "sqlstate", None)
        if state:
            return str(state)
        curr = getattr(curr, "__cause__", None) or getattr(curr, "__context__", None)
    return None


def is_transient_connection_error(exc: BaseException, sqlstate: str | None) -> bool:
    """暫時性錯誤：必須是 OperationalError／InterfaceError，且無 SQLSTATE、屬 08／53 類或在白名單內。

    帶永久性 SQLSTATE 的 OperationalError 不是暫時性，避免把權限或結構錯誤無限重試。
    """
    return isinstance(exc, (OperationalError, InterfaceError)) and (
        sqlstate is None or sqlstate[:2] in {"08", "53"} or sqlstate in _TRANSIENT_SQLSTATES
    )


def _is_fatal_sqlstate(sqlstate: str | None) -> bool:
    return sqlstate is not None and (sqlstate[:2] == "28" or sqlstate in _FATAL_SQLSTATES)


def classify_scan_error(exc: BaseException) -> str:
    """掃描階段分類，回傳 ``fatal`` | ``transient`` | ``unexpected``。"""
    sqlstate = extract_sqlstate(exc)
    if sqlstate in _SCAN_FATAL_SQLSTATES or _is_fatal_sqlstate(sqlstate):
        return "fatal"
    if is_transient_connection_error(exc, sqlstate):
        return "transient"
    return "unexpected"


def classify_item_error(exc: BaseException) -> str:
    """單筆登錄階段分類。

    回傳值：``skip_authorization``（42501）、``skip_conflict``（22023）、``skip_anomaly``（55000）、
    ``lock_timeout``（55P03）、``item_transient``（40001／40P01／57014，不論驅動包成何種
    DBAPIError 子類）、``fatal``、``connection_transient``、``unexpected``。
    SQLSTATE 判斷先於例外類別，故被包成其他子類的 55P03 仍歸 ``lock_timeout``。
    """
    sqlstate = extract_sqlstate(exc)
    if sqlstate == "42501":
        return "skip_authorization"
    if sqlstate == "22023":
        return "skip_conflict"
    if sqlstate == "55000":
        return "skip_anomaly"
    if sqlstate == "55P03" and isinstance(exc, DBAPIError):
        return "lock_timeout"
    if sqlstate in _ITEM_TRANSIENT_SQLSTATES and isinstance(exc, DBAPIError):
        return "item_transient"
    if _is_fatal_sqlstate(sqlstate):
        return "fatal"
    if is_transient_connection_error(exc, sqlstate):
        return "connection_transient"
    return "unexpected"


# ---------------------------------------------------------------------------
# 報告與 Registrar
# ---------------------------------------------------------------------------


@dataclass
class RegistrationBatchReport:
    """單次 ``run_once`` 的彙總（皆為計數，不含任何租戶資料）。"""

    batches_executed: int = 0
    candidates_fetched: int = 0
    accepted: int = 0
    replayed: int = 0
    skipped_authorization: int = 0
    skipped_conflict: int = 0
    skipped_anomaly: int = 0
    skipped_transient: int = 0
    transient_errors: int = 0
    cooldown_skipped: int = 0
    early_backoff_triggered: bool = False


_Cursor = tuple["datetime | None", "UUID | None"]


class VectorJobRegistrar:
    """對已完成解析且尚無向量授權的來源，逐筆呼叫 ``accept_initial`` 完成登錄。

    前置條件：``db_engine`` 通過 ``_assert_safe_engine``；呼叫端已驗證 ``config``。
    不變條件：每筆候選各自在獨立短交易內登錄，失敗只回滾該筆；``request_key`` 為決定性，
    因此重試、並行或 commit-after-timeout 後重掃皆自然收斂為 ``replay``。
    本類別不判斷授權，``list_initial_candidates`` 僅為提示，權威檢查在資料庫函式鎖下進行。
    """

    def __init__(
        self,
        db_engine: Engine,
        config: RegistrarConfig,
        *,
        max_drain_batches: int = DEFAULT_MAX_DRAIN_BATCHES,
        clock: Callable[[], float] = time.monotonic,
        rng: Any = None,
    ) -> None:
        _assert_safe_engine(db_engine)
        # <=0 會讓 run_once 不掃描也不報錯而悄悄空轉；上限避免單輪無界排空。
        if type(max_drain_batches) is not int or not 1 <= max_drain_batches <= MAX_DRAIN_BATCHES_LIMIT:
            raise UnsafeWorkerConfiguration("max_drain_batches out of range")
        self._engine = db_engine
        self._config = config
        self._max_drain_batches = max_drain_batches
        self._clock = clock
        # 抖動用亂數源（需有 uniform(a, b)）；抖動只用於分散負載，不具安全用途，故不需密碼學亂數。
        self._rng = rng if rng is not None else random.Random()
        # (tenant, source job) -> (到期時間, 連續失敗次數)；記憶體內，重啟即清空。
        self._cooldowns: dict[tuple[UUID, UUID], tuple[float, int]] = {}
        # 跨輪續掃游標：只在上一輪因 max_drain_batches 耗盡而結束時才非 (None, None)（見 run_once）。
        self._resume_cursor: _Cursor = (None, None)

    # -- 啟動探活 ------------------------------------------------------------

    def verify_ready(self) -> None:
        """啟動探活：以真實連線實證交易語意與角色閉包、模型存活性。

        在單一 ``engine.begin()`` 內驗證 ``transaction_isolation``、DBAPI 非 autocommit、
        ``SET LOCAL lock_timeout`` 實際生效，並試呼叫 ``list_initial_candidates``（同時證明
        EXECUTE 權限、角色閉包與 ``hybrid_v1``＋``active`` 模型）。僅檢查設定值不足以防止
        autocommit 讓 ``SET LOCAL`` 靜默失效。

        Raises:
            UnsafeWorkerConfiguration: 任何失敗（含 DB 不可達），訊息固定；詳細類別與 SQLSTATE
                只寫入日誌。呼叫端應非零退出交以非零碼退出，由部署者處理（Compose 刻意不設 restart）。
        """
        try:
            _assert_safe_engine(self._engine)
            with self._engine.begin() as db:
                if db.exec_driver_sql("SHOW transaction_isolation").scalar() != "read committed":
                    raise UnsafeWorkerConfiguration("verify_ready: isolation mismatch")
                if getattr(db.connection.driver_connection, "autocommit", False) or not db.in_transaction():
                    raise UnsafeWorkerConfiguration("verify_ready: connection is autocommit")
                db.exec_driver_sql(LOCK_TIMEOUT_SQL)
                if db.exec_driver_sql("SHOW lock_timeout").scalar() != "2s":
                    raise UnsafeWorkerConfiguration("verify_ready: SET LOCAL ineffective")
                self._call_list_candidates(db, 1, None, None)
        except UnsafeWorkerConfiguration:
            raise
        except Exception as exc:  # noqa: BLE001 - 去識別化後 Fail-Closed
            _log(logging.CRITICAL, "verify_ready_failed", cause=type(exc).__name__, sqlstate=extract_sqlstate(exc))
            raise UnsafeWorkerConfiguration("registrar readiness check failed") from None

    # -- 掃描 ----------------------------------------------------------------

    def _call_list_candidates(self, db: Any, limit: int, after_created_at: datetime | None, after_job_id: UUID | None):
        rows = db.execute(
            text(
                "SELECT tenant_id, source_parse_job_id, parse_created_at "
                "FROM vector_index.list_initial_candidates("
                "CAST(:model AS text), CAST(:lim AS integer), CAST(:tenant AS uuid), "
                "CAST(:after_at AS timestamptz), CAST(:after_id AS uuid))"
            ),
            {
                "model": self._config.model_spec_hash,
                "lim": limit,
                "tenant": self._config.tenant_id,
                "after_at": after_created_at,
                "after_id": after_job_id,
            },
        ).all()
        return [(r[0], r[1], r[2]) for r in rows]

    def _scan(self, cursor: _Cursor):
        """掃描：唯讀交易（縱深防禦，W4）。

        ``SET TRANSACTION READ ONLY`` 必須是交易的第一個語句；``list_initial_candidates`` 只取共享
        advisory lock 與讀取，唯讀交易允許，故即使函式或日後的修改誤含寫入，也會被資料庫以
        ``25006`` 拒絕，而不是悄悄改動資料。寫入只發生在 ``_register_one`` 的獨立短交易。
        """
        with self._engine.begin() as db:
            db.exec_driver_sql("SET TRANSACTION READ ONLY")
            # 函式內的 SET LOCAL statement_timeout 對當次呼叫不生效（0024 註解），上限必須由呼叫端
            # 在交易開頭設定；即使外部注入的 Engine 沒帶 connect_args.options 也受 2s／5s 約束。
            db.exec_driver_sql(LOCK_TIMEOUT_SQL)
            db.exec_driver_sql(STATEMENT_TIMEOUT_SQL)
            return self._call_list_candidates(db, self._config.batch_size, cursor[0], cursor[1])

    # -- 單筆登錄 ------------------------------------------------------------

    def _register_one(self, tenant_id: UUID, source_job_id: UUID) -> str:
        """單筆短交易：先 ``SET LOCAL`` 兩個逾時，再呼叫 ``accept_initial``；回傳 ``accepted``／``replay``。

        即使外部傳入未帶 ``connect_args.options`` 的 Engine，仍受 2s／5s 逾時約束。
        commit 失敗（含 commit-after-timeout）會在離開 ``begin()`` 時拋出，由呼叫端分類。
        """
        request_key = derive_initial_request_key(tenant_id, source_job_id, self._config.model_spec_hash)
        with self._engine.begin() as db:
            db.exec_driver_sql(LOCK_TIMEOUT_SQL)
            db.exec_driver_sql(STATEMENT_TIMEOUT_SQL)
            row = db.execute(
                text(
                    "SELECT * FROM vector_index.accept_initial("
                    "CAST(:tenant AS uuid), CAST(:job AS uuid), CAST(:model AS text), CAST(:req AS uuid))"
                ),
                {
                    "tenant": tenant_id,
                    "job": source_job_id,
                    "model": self._config.model_spec_hash,
                    "req": request_key,
                },
            ).one()
        status = row.outcome  # accept_initial 回傳 (grant_id, job_id, outcome, job_status)，具名存取避免欄位順序變動
        if status not in ("accepted", "replay"):
            raise ValueError("unexpected accept_initial status")
        return status

    # -- 冷卻（§4.3） --------------------------------------------------------

    def _in_cooldown(self, key: tuple[UUID, UUID]) -> bool:
        entry = self._cooldowns.get(key)
        return entry is not None and self._clock() < entry[0]

    def _start_cooldown(self, key: tuple[UUID, UUID]) -> None:
        previous = self._cooldowns.pop(key, None)
        failures = (previous[1] if previous else 0) + 1
        seconds = min(COOLDOWN_MAX_SECONDS, 2.0 * 2 ** (failures - 1))
        if len(self._cooldowns) >= COOLDOWN_MAX_ENTRIES:
            now = self._clock()
            for expired in [k for k, (exp, _) in self._cooldowns.items() if exp <= now]:
                del self._cooldowns[expired]
            while len(self._cooldowns) >= COOLDOWN_MAX_ENTRIES:
                del self._cooldowns[next(iter(self._cooldowns))]  # 字典保持插入序，最早者先淘汰
        self._cooldowns[key] = (self._clock() + seconds, failures)

    # -- 單輪 ----------------------------------------------------------------

    def run_once(self, stop_event: threading.Event | None = None) -> RegistrationBatchReport:
        """執行單輪有界排空：Keyset 翻頁掃描，逐筆獨立短交易登錄。

        翻頁規則：本批滿批、未達批數上限、未收到停止、未連續 3 筆 ``55P03`` 或系統錯誤，
        且本批 ``accepted+replayed>0`` 或有冷卻跳過時，游標單調推進到本批最後一筆；
        否則提早結束，下輪游標重置。每處理一筆就檢查 ``stop_event``。

        游標跨輪保留（M2-05-2 對設計 §4.3 的小幅修正，Q1）：若本輪是因 ``max_drain_batches``
        耗盡而結束，游標保留到下一輪續掃；只有掃到尾端（非滿批）、整批新失敗、提早退避、
        停止訊號或任何例外才重置為 ``(NULL, NULL)``。理由：排序最前面若有超過
        ``max_drain_batches * batch_size`` 筆持續失敗並處於冷卻的候選，每輪都從頭重掃會把預算
        全花在冷卻跳過上，後方合法候選永遠無法登錄（隊頭阻塞跨輪化）。重置條件仍保守：
        被 skip 的前段候選會在下次掃到尾端後重置游標時重新被檢視。

        Returns:
            ``RegistrationBatchReport``。掃描或單筆遇連線層暫時性／未預期錯誤時，記錄後
            設 ``early_backoff_triggered`` 並結束本輪，交外層輪詢做指數退避。

        Raises:
            UnsafeWorkerConfiguration: Engine 不再安全。
            RegistrarFatalError: 系統性錯誤（權限、結構、認證），Fail-Closed。
        """
        _assert_safe_engine(self._engine)
        report = RegistrationBatchReport()
        # 先取出並立刻重置：此後任何例外或提早結束都自然回到 (None, None)（Fail-Closed 預設）。
        cursor: _Cursor = self._resume_cursor
        self._resume_cursor = (None, None)
        consecutive_lock_timeouts = 0

        while report.batches_executed < self._max_drain_batches:
            if stop_event is not None and stop_event.is_set():
                break
            started = self._clock()
            try:
                rows = self._scan(cursor)
            except Exception as exc:  # noqa: BLE001 - 依 SQLSTATE 分類，不輸出訊息
                kind = classify_scan_error(exc)
                sqlstate = extract_sqlstate(exc)
                _log(logging.ERROR, "scan_failed", kind=kind, cause=type(exc).__name__, sqlstate=sqlstate)
                if kind == "fatal":
                    raise RegistrarFatalError("scan", sqlstate, type(exc).__name__) from None
                report.transient_errors += 1
                report.early_backoff_triggered = True
                break
            report.batches_executed += 1
            report.candidates_fetched += len(rows)
            _log(logging.DEBUG, "scan_ok", rows=len(rows), elapsed=f"{self._clock() - started:.3f}")
            if not rows:
                break

            batch_progress = 0
            batch_cooldown = 0
            aborted = False
            for tenant_id, job_id, _created in rows:
                if stop_event is not None and stop_event.is_set():
                    aborted = True
                    break
                key = (tenant_id, job_id)
                if self._in_cooldown(key):
                    report.cooldown_skipped += 1
                    batch_cooldown += 1
                    continue
                item_started = self._clock()
                try:
                    status = self._register_one(tenant_id, job_id)
                except Exception as exc:  # noqa: BLE001
                    kind = classify_item_error(exc)
                    sqlstate = extract_sqlstate(exc)
                    _log(
                        logging.WARNING,
                        "register_failed",
                        kind=kind,
                        cause=type(exc).__name__,
                        sqlstate=sqlstate,
                        tenant=tenant_id,
                        job=job_id,
                        elapsed=f"{self._clock() - item_started:.3f}",
                    )
                    if kind == "fatal":
                        raise RegistrarFatalError("register", sqlstate, type(exc).__name__) from None
                    if kind in ("connection_transient", "unexpected"):
                        report.transient_errors += 1
                        report.early_backoff_triggered = True
                        aborted = True
                        break
                    self._start_cooldown(key)
                    if kind == "skip_authorization":
                        report.skipped_authorization += 1
                    elif kind == "skip_conflict":
                        report.skipped_conflict += 1
                    elif kind == "skip_anomaly":
                        report.skipped_anomaly += 1
                    else:
                        report.skipped_transient += 1
                        if kind == "lock_timeout":
                            consecutive_lock_timeouts += 1
                            if consecutive_lock_timeouts >= CONSECUTIVE_LOCK_TIMEOUT_LIMIT:
                                report.early_backoff_triggered = True
                                aborted = True
                                break
                    continue
                self._cooldowns.pop(key, None)
                consecutive_lock_timeouts = 0
                batch_progress += 1
                if status == "accepted":
                    report.accepted += 1
                else:
                    report.replayed += 1
                _log(logging.INFO, "registered", status=status, tenant=tenant_id, job=job_id)

            if aborted or len(rows) < self._config.batch_size:
                break
            if batch_progress == 0 and batch_cooldown == 0:
                break
            cursor = (rows[-1][2], rows[-1][1])  # 單調推進，避免冷卻項目造成隊頭阻塞
        else:
            # while 條件自然結束 = max_drain_batches 耗盡（任何 break 都不會走到這裡）。
            self._resume_cursor = cursor

        return report

    # -- 常駐輪詢 -------------------------------------------------------------

    def _next_delay(self, consecutive_errors: int) -> float:
        """計算下一次休眠秒數：成功為輪詢間隔 ±15%；失敗為 ``min(max, 2^(n-1))`` 的 ±20% 指數退避。

        指數部分先截斷在 2^30，避免長時間失敗時 float 溢位；上限仍由 ``max_backoff_seconds`` 約束
        （抖動後最多超出上限 20%，與設計 §4.3 公式一致）。
        """
        if consecutive_errors <= 0:
            return self._config.poll_interval_seconds * self._rng.uniform(0.85, 1.15)
        base = min(self._config.max_backoff_seconds, 1.0 * 2 ** min(consecutive_errors - 1, 30))
        return base * self._rng.uniform(0.8, 1.2)

    def run_forever(self, stop_event: threading.Event) -> None:
        """外層常駐輪詢：反覆 ``run_once``，輪間以 ``stop_event.wait`` 做可中斷休眠。

        ``consecutive_errors`` 規則：任一輪未觸發提早退避就歸零；觸發（暫時性掃描／連線錯誤、
        連續 3 筆 ``55P03``、未預期例外）則加 1 並指數退避。``RegistrarFatalError`` 與
        ``UnsafeWorkerConfiguration`` 不重試，直接向外拋出以非零碼退出，由部署者處理（Compose 刻意不設 restart）。無論正常停止或例外，
        離開前都 ``dispose`` Engine，確保連線池被釋放。

        訊號處理（SIGINT／SIGTERM 設定 ``stop_event``）屬 CLI（M2-05-3），本方法只觀察事件。

        Raises:
            RegistrarFatalError: 系統性錯誤。
            UnsafeWorkerConfiguration: Engine 不再安全。
        """
        consecutive_errors = 0
        try:
            while not stop_event.is_set():
                try:
                    report = self.run_once(stop_event)
                except (RegistrarFatalError, UnsafeWorkerConfiguration):
                    raise
                except Exception as exc:  # noqa: BLE001 - 只記類別名，計入連續錯誤
                    _log(logging.ERROR, "round_failed", cause=type(exc).__name__, sqlstate=extract_sqlstate(exc))
                    consecutive_errors += 1
                else:
                    consecutive_errors = consecutive_errors + 1 if report.early_backoff_triggered else 0
                stop_event.wait(self._next_delay(consecutive_errors))
        finally:
            self._engine.dispose()


# ---------------------------------------------------------------------------
# CLI（M2-05-3）
# ---------------------------------------------------------------------------

_QUIET_LOGGERS = ("sqlalchemy", "sqlalchemy.engine", "sqlalchemy.pool")


def _quiet_sqlalchemy_loggers() -> None:
    """把 SQLAlchemy logger 壓到 WARNING：INFO 會記錄 SQL 文字，且 ``_assert_safe_engine`` 會拒絕。"""
    for name in _QUIET_LOGGERS:
        logging.getLogger(name).setLevel(logging.WARNING)


class _RedactingFilter(logging.Filter):
    """去識別化 Filter：掛在 root handler 上，擋住函式庫以 ``exc_info`` 附帶的例外原文與 traceback。

    設計理由：SQLAlchemy pool 在 reset／close 失敗時會以 ``logger.error(..., exc_info=True)`` 輸出驅動
    例外原文，其中可能內嵌連線字串。logger 等級無法區分這類記錄，只能在 handler 端統一處理。
    語意：一律清除 ``exc_info``／``exc_text``／``stack_info``；非本模組的 logger 其訊息改為固定文字，
    只留 logger 名稱、等級與例外類別名，且低於 WARNING 的函式庫記錄直接丟棄。
    """

    _OWN = "vector_job_registrar"

    def filter(self, record: logging.LogRecord) -> bool:
        exc = record.exc_info[1] if record.exc_info else None
        record.exc_info = None
        record.exc_text = None
        record.stack_info = None
        if record.name == self._OWN or record.name.startswith(self._OWN + "."):
            return True
        if record.levelno < logging.WARNING:
            return False
        record.msg = (
            f"redacted library log logger={record.name} level={record.levelname} "
            f"cause={type(exc).__name__ if exc is not None else 'none'}"
        )
        record.args = ()
        return True


def _configure_logging() -> None:
    """設定日誌輸出並讓所有 root handler 套用 ``_RedactingFilter``（已掛過不重複）。"""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    for handler in logging.getLogger().handlers:
        if not any(isinstance(f, _RedactingFilter) for f in handler.filters):
            handler.addFilter(_RedactingFilter())
    _quiet_sqlalchemy_loggers()


def _log_fatal(exc: BaseException) -> None:
    """只記錄類別名（與 ``RegistrarFatalError`` 的 stage／sqlstate）；不得輸出 ``str(exc)`` 或 traceback。"""
    if isinstance(exc, RegistrarFatalError):
        _log(logging.CRITICAL, "registrar_fatal", cause=type(exc).__name__, stage=exc.stage, sqlstate=exc.sqlstate)
    else:
        _log(logging.CRITICAL, "registrar_fatal", cause=type(exc).__name__)


def main(argv: list[str] | None = None) -> int:
    """CLI 入口：``python -m src.vector_job_registrar [--once]``。

    流程：讀環境設定、建安全 Engine、``verify_ready``，之後單輪（``--once``）或常駐。
    失敗語意：Fail-Closed。除 ``SystemExit`` 外所有例外都只記 CRITICAL 與例外類別名並回傳非零碼，
    因為驅動例外訊息可能內嵌連線字串；``KeyboardInterrupt`` 視為正常停止（0）。
    退出碼：0 正常；1 失敗；75（EX_TEMPFAIL）表示 ``--once`` 該輪觸發提早退避（暫時性失敗），
    由部署者決定是否重跑。
    不變條件：訊號處理常式不得取任何鎖（``Event.set`` 內部取 ``Condition`` 鎖，在主執行緒持鎖時
    收到訊號會自鎖），故只啟動 daemon 執行緒去 ``set`` 停止事件；``--once`` 與常駐模式都在
    ``verify_ready`` 之前安裝處理常式（容器內 PID 1 預設會忽略 SIGTERM）；Engine 一律在離開前
    ``dispose``；離開時還原原本的訊號處理常式。
    """
    import argparse
    import signal

    parser = argparse.ArgumentParser(prog="python -m src.vector_job_registrar")
    parser.add_argument("--once", action="store_true", help="只執行一輪後結束")
    args = parser.parse_args(argv)  # 參數錯誤由 argparse 以 SystemExit 結束

    _configure_logging()

    db_engine: Engine | None = None
    previous: dict[int, Any] = {}
    try:
        config = load_registrar_config_from_env()
        db_engine = build_registrar_engine(config)
        registrar = VectorJobRegistrar(db_engine, config)
        stop_event = threading.Event()

        def _request_stop(_signum: int, _frame: Any) -> None:
            threading.Thread(target=stop_event.set, daemon=True).start()

        for sig in (signal.SIGINT, signal.SIGTERM):
            previous[sig] = signal.signal(sig, _request_stop)
        registrar.verify_ready()
        if args.once:
            report = registrar.run_once(stop_event)
            _log(
                logging.INFO,
                "once_done",
                **{k: int(v) for k, v in vars(report).items() if isinstance(v, (int, bool))},
            )
            return 75 if report.early_backoff_triggered else 0
        registrar.run_forever(stop_event)
        return 0
    except KeyboardInterrupt:
        return 0
    except Exception as exc:  # noqa: BLE001 - 最外層：去識別化後以非零碼退出
        _log_fatal(exc)
        return 1
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)
        if db_engine is not None:
            db_engine.dispose()


if __name__ == "__main__":
    import sys

    sys.exit(main())
