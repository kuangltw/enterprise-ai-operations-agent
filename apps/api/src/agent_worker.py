"""Agent 背景 Worker：從 PostgreSQL 領取執行並保存結果。

啟動：``python -m src.agent_worker``。單一行程一次處理一筆；要提高處理量時增加行程數。
使用獨立資料庫登入，只屬於 `agent_run_worker`；不得具有其他角色、直接授權或物件，也不與 API 共用。
"""

from collections.abc import Mapping
import logging
import os
import signal
import threading

from langsmith.utils import tracing_is_enabled
from sqlalchemy import Engine, create_engine, text
from sqlalchemy.exc import SQLAlchemyError

from .agent_errors import LeaseLost, RunCancelled, RunFailed
from .agent_flow import FlowServices, RunFlow
from .agent_store import ClaimedRun, RunStore
from .erp_tools import load_erp_config
from .knowledge_search import get_qdrant_search_store, get_query_embedder
from .ollama_adapter import get_ollama_client

logger = logging.getLogger("src.agent_worker")

POLL_SECONDS = 1.0
MAX_BACKOFF_SECONDS = 30.0
# 這些套件的 INFO 日誌會輸出完整網址，內含倉庫與商品代碼。
_NOISY_LOGGERS = ("httpx", "httpcore", "httpx2", "httpcore2")
_TRACING_VARIABLES = ("LANGSMITH_TRACING", "LANGSMITH_TRACING_V2", "LANGCHAIN_TRACING", "LANGCHAIN_TRACING_V2")


class WorkerConfigurationError(RuntimeError):
    """啟動檢查未通過；訊息只描述項目，不含設定值。"""


def check_tracing_disabled(environment: Mapping[str, str]) -> None:
    """拒絕在外部追蹤開啟時啟動，避免相依套件把問題與 ERP 資料送到外部服務。"""
    if tracing_is_enabled() or any(environment.get(name, "").strip().lower() not in ("", "false", "0") for name in _TRACING_VARIABLES):
        raise WorkerConfigurationError("LangSmith 追蹤必須關閉")


def build_services(environment: Mapping[str, str]) -> FlowServices:
    """檢查設定並建立依賴；任一項不符即拒絕啟動。"""
    check_tracing_disabled(environment)
    try:
        erp = load_erp_config(environment)
    except ValueError as error:
        raise WorkerConfigurationError(str(error)) from None
    # 隱藏 SQL 參數，避免問題或結果隨例外進入日誌；逾時避免單一查詢占用整個執行期限。
    engine = create_engine(environment["DATABASE_URL"], pool_pre_ping=True, hide_parameters=True,
                           connect_args={"connect_timeout": 5, "options": "-c statement_timeout=8000"})
    return FlowServices(engine, RunStore(engine), erp, get_ollama_client, get_query_embedder, get_qdrant_search_store)


# Worker 可執行的全部資料庫函式；與 Migration 0027 的白名單一致。
WORKER_FUNCTIONS = ("append_event", "authorize_step", "claim_run", "fail_run", "finish_run",
                    "list_run_publications", "verify_run_chunks")


def check_database_login(engine: Engine) -> None:
    """登入必須能領取工作，且不得有其他權限；不符時立即結束，而不是無限重試或帶著過大權限執行。

    以 MEMBER 判斷角色：USAGE 會漏掉 INHERIT FALSE 的登入，之後仍可用 SET ROLE 取得權限。
    """
    with engine.connect() as db:
        if not db.scalar(text("SELECT has_function_privilege(session_user, 'agent_ops.claim_run()', 'EXECUTE')")):
            raise WorkerConfigurationError("資料庫登入沒有 Worker 權限")
        roles = db.scalar(text("""SELECT string_agg(rolname, ', ' ORDER BY rolname) FROM pg_roles
            WHERE rolname NOT IN (session_user, 'agent_run_worker') AND pg_has_role(session_user, oid, 'MEMBER')"""))
        if roles:
            raise WorkerConfigurationError(f"資料庫登入具有多餘的角色，請撤銷：{roles}")
        grants = db.scalar(text("""SELECT string_agg(DISTINCT classid::regclass::text, ', ') FROM pg_shdepend
            WHERE refclassid = 'pg_authid'::regclass AND deptype IN ('a', 'o')
              AND refobjid = (SELECT oid FROM pg_roles WHERE rolname = session_user)"""))
        if grants:
            raise WorkerConfigurationError(f"資料庫登入具有直接授權或物件，請移除（類型：{grants}）")
        # 誤授權給群組角色時，登入本身看不出異常；升級後才發生的誤授權也由此擋下。
        extra = db.scalar(text("""SELECT string_agg(DISTINCT classid::regclass::text, ', ') FROM pg_shdepend
            WHERE refclassid = 'pg_authid'::regclass AND refobjid = 'agent_run_worker'::regrole
              AND dbid IN (0, (SELECT oid FROM pg_database WHERE datname = current_database()))
              AND classid <> 'pg_database'::regclass
              AND NOT (classid = 'pg_namespace'::regclass AND objid = 'agent_ops'::regnamespace)
              AND NOT (classid = 'pg_proc'::regclass
                AND objid IN (SELECT oid FROM pg_proc WHERE pronamespace = 'agent_ops'::regnamespace))"""))
        if extra:
            raise WorkerConfigurationError(f"agent_run_worker 角色具有多餘的授權或物件，請移除（類型：{extra}）")
        # 授權給 PUBLIC 不會記在任何角色名下，且上面略過 agent_ops 與資料庫層級，因此再查實際有效的權限。
        # 觸發器函式不能直接呼叫；TEMPORARY 預設已授給 PUBLIC，不檢查。
        relations = db.scalar(text("""SELECT string_agg(c.oid::regclass::text, ', ') FROM pg_class c
            JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname NOT IN ('pg_catalog', 'information_schema') AND n.nspname NOT LIKE 'pg\\_t%'
              AND CASE WHEN c.relkind = 'S' THEN has_sequence_privilege(c.oid, 'USAGE,SELECT,UPDATE')
                WHEN c.relkind IN ('r', 'p', 'v', 'm', 'f') THEN
                  has_table_privilege(c.oid, 'SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER')
                  OR has_any_column_privilege(c.oid, 'SELECT,INSERT,UPDATE,REFERENCES') ELSE false END"""))
        if relations:
            raise WorkerConfigurationError(f"資料庫登入可直接存取資料表或序列，請撤銷（可能授權給 PUBLIC）：{relations}")
        functions = db.scalar(text("""SELECT string_agg(p.oid::regproc::text, ', ') FROM pg_proc p
            JOIN pg_namespace n ON n.oid = p.pronamespace
            WHERE n.nspname NOT IN ('pg_catalog', 'information_schema') AND p.prorettype <> 'trigger'::regtype
              AND has_schema_privilege(n.oid, 'USAGE') AND has_function_privilege(p.oid, 'EXECUTE')
              AND NOT (n.nspname = 'agent_ops' AND p.proname = ANY (:allowed))"""), {"allowed": list(WORKER_FUNCTIONS)})
        if functions:
            raise WorkerConfigurationError(f"資料庫登入可執行多餘的函式，請撤銷（可能授權給 PUBLIC）：{functions}")
        if db.scalar(text("""SELECT has_schema_privilege(session_user, 'agent_ops', 'CREATE')
            OR has_database_privilege(session_user, current_database(), 'CREATE')""")):
            raise WorkerConfigurationError("資料庫登入具有 CREATE 權限，請撤銷")


def process(services: FlowServices, run: ClaimedRun) -> str:
    """執行一筆工作並確保留下終態；回傳狀態供日誌使用。"""
    try:
        return RunFlow(services, run).execute()
    except LeaseLost:
        # 已由其他 Worker 接手或收斂，不得再寫入。
        return "lease_lost"
    except RunCancelled:
        code, warehouse = "CANCELLED", None
    except RunFailed as error:
        code, warehouse = error.code, error.warehouse
    except SQLAlchemyError:
        code, warehouse = "DATABASE_UNAVAILABLE", None
    except Exception as error:  # noqa: BLE001 - 邊界：任何未預期錯誤都要收斂成固定代碼
        logger.error("agent_run run=%s unexpected=%s", run.run_id, type(error).__name__)
        code, warehouse = "INTERNAL_ERROR", None
    try:
        # 已要求取消時，資料庫會改存為 cancelled。
        return services.store.fail(run, code, warehouse)
    except (LeaseLost, SQLAlchemyError):
        # 寫不進去時由租約到期收斂，不需要額外補償。
        return "unsaved"


def serve(services: FlowServices, stop: threading.Event) -> None:
    """持續領取工作直到收到停止訊號；目前的工作會先完成。"""
    backoff = POLL_SECONDS
    while not stop.is_set():
        try:
            run = services.store.claim()
        except SQLAlchemyError as error:
            logger.warning("agent_claim_failed type=%s", type(error).__name__)
            stop.wait(backoff)
            backoff = min(backoff * 2, MAX_BACKOFF_SECONDS)
            continue
        backoff = POLL_SECONDS
        if run is None:
            stop.wait(POLL_SECONDS)
            continue
        logger.info("agent_run run=%s attempt=%d status=%s", run.run_id, run.attempt, process(services, run))


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    for name in _NOISY_LOGGERS:
        logging.getLogger(name).setLevel(logging.WARNING)
    stop = threading.Event()
    for number in (signal.SIGTERM, signal.SIGINT):
        signal.signal(number, lambda *_: stop.set())
    try:
        services = build_services(os.environ)
        check_database_login(services.engine)
    except WorkerConfigurationError as error:
        logger.error("Agent Worker 啟動失敗：%s", error)
        return 2
    except SQLAlchemyError as error:
        logger.error("Agent Worker 啟動失敗：資料庫無法使用（%s）", type(error).__name__)
        return 1
    logger.info("Agent Worker 已啟動")
    serve(services, stop)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
