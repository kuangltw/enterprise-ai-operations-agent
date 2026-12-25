"""Worker 端的執行紀錄與知識授權；只呼叫 Migration 0026、0027 的受控函式。"""

from collections.abc import Sequence
from dataclasses import dataclass
import json
from typing import Any
from uuid import UUID

from sqlalchemy import Engine, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from .agent_errors import LeaseLost, RunCancelled, RunFailed
from .knowledge_auth import (
    AuthorizedChunk, AuthorizedPublication, ChunkAuthorizationRef, run_chunk_verification, run_publication_query,
)

_AUTH_STATES = {"P1204", "P1205", "P1206"}


def _raise_run_state(error: DBAPIError) -> None:
    """取消與失去租約不是資料庫故障，必須與一般錯誤分開，否則會被記成服務無法使用。"""
    state = getattr(error.orig, "sqlstate", None)
    if state == "P1210":
        raise RunCancelled from None
    if state == "P1211":
        raise LeaseLost from None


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
            _raise_run_state(error)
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


class RunAuthority:
    """以執行租約查詢知識文件；租戶、使用者與工作階段由資料庫依該筆執行決定。

    每次呼叫都立即提交：函式會鎖定執行列，若持有到模型推論期間，取消與後續驗權都會逾時。
    """

    def __init__(self, run: ClaimedRun) -> None:
        self._identity = {"run": run.run_id, "lease": run.lease}

    def list_publications(self, db: Session) -> list[AuthorizedPublication]:
        try:
            return run_publication_query(db, "SELECT * FROM agent_ops.list_run_publications(:run, :lease)", self._identity)
        except DBAPIError as error:
            _raise_run_state(error)
            raise

    def verify_chunks(
        self, db: Session, refs: Sequence[ChunkAuthorizationRef], *, strict_all: bool,
    ) -> list[AuthorizedChunk]:
        try:
            return run_chunk_verification(db, """
                SELECT * FROM agent_ops.verify_run_chunks(
                    :run, :lease, :version_ids, :chunk_indices, :build_ids, :revisions, :strict_all, :point_ids
                )
            """, self._identity, refs, strict_all)
        except DBAPIError as error:
            _raise_run_state(error)
            raise
