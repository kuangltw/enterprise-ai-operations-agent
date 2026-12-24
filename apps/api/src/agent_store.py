"""Worker 端的執行紀錄存取；只呼叫 Migration 0026 的受控函式。"""

from dataclasses import dataclass
import json
from typing import Any
from uuid import UUID

from sqlalchemy import Engine, text
from sqlalchemy.exc import DBAPIError

from .agent_errors import LeaseLost, RunCancelled, RunFailed

_AUTH_STATES = {"P1204", "P1205", "P1206"}


@dataclass(frozen=True)
class ClaimedRun:
    """已領取的執行；`lease` 證明目前由此 Worker 持有。"""

    run_id: UUID
    lease: UUID
    tenant_id: UUID
    user_id: UUID
    session_id: UUID
    message: str
    warehouse_codes: list[str]
    period_days: int
    attempt: int


class RunStore:
    """每個方法都是獨立短交易，避免在呼叫模型或 ERP 期間持有資料庫鎖。"""

    def __init__(self, engine: Engine) -> None:
        self._engine = engine

    def _call(self, statement: str, parameters: dict[str, Any] | None = None):
        try:
            with self._engine.begin() as db:
                return db.execute(text(statement), parameters or {}).mappings().first()
        except DBAPIError as error:
            state = getattr(error.orig, "sqlstate", None)
            if state in _AUTH_STATES:
                raise RunFailed("AUTHORIZATION_REVOKED") from None
            if state == "P1210":
                raise RunCancelled from None
            if state == "P1211":
                raise LeaseLost from None
            raise

    def claim(self) -> ClaimedRun | None:
        row = self._call("SELECT * FROM agent_ops.claim_run()")
        return ClaimedRun(**row) if row else None

    def authorize(self, run: ClaimedRun) -> list[str]:
        """重新檢查取消、工作階段、成員資格與倉庫；回傳目前仍有效的倉庫。"""
        row = self._call("SELECT agent_ops.authorize_step(:run, :lease) AS codes", {"run": run.run_id, "lease": run.lease})
        return list(row["codes"])

    def event(self, run: ClaimedRun, node: str, kind: str, duration_ms: int | None = None, **detail: Any) -> None:
        """`detail` 只能放代碼或計數，不得放問題、ERP 資料或模型輸出。"""
        self._call("SELECT agent_ops.append_event(:run, :lease, :node, :kind, :duration, CAST(:detail AS jsonb))",
                   {"run": run.run_id, "lease": run.lease, "node": node, "kind": kind, "duration": duration_ms,
                    "detail": json.dumps(detail)})

    def finish(self, run: ClaimedRun, intent: str, result: dict[str, Any], refs: list[dict[str, Any]]) -> str:
        row = self._call("SELECT agent_ops.finish_run(:run, :lease, :intent, CAST(:result AS jsonb), CAST(:refs AS jsonb)) AS status",
                         {"run": run.run_id, "lease": run.lease, "intent": intent,
                          "result": json.dumps(result, ensure_ascii=False), "refs": json.dumps(refs)})
        return row["status"]

    def fail(self, run: ClaimedRun, code: str, warehouse: str | None = None) -> str:
        row = self._call("SELECT agent_ops.fail_run(:run, :lease, :code, :warehouse) AS status",
                         {"run": run.run_id, "lease": run.lease, "code": code, "warehouse": warehouse})
        return row["status"]
