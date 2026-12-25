"""單次 Agent 執行的流程（LangGraph）。

程式依問題類型決定工具；模型只負責分類與摘要。每個步驟開始前都重新驗權，因此撤權或取消最晚在下一步生效。
M3 全部唯讀，Worker 中斷後從頭重跑即可，不使用 Checkpointer。
"""

from collections.abc import Callable
from dataclasses import dataclass
import time
from typing import Any, TypedDict
from uuid import UUID

from langgraph.graph import END, START, StateGraph
from sqlalchemy import Engine
from sqlalchemy.orm import Session

from .agent_analysis import Analysis, analyze
from .agent_errors import RunFailed
from .agent_language import ERP_INTENTS, classify, explain
from .agent_store import ClaimedRun, RunAuthority, RunStore
from .auth import AuthError, Principal
from .erp_tools import ErpClient, ErpConfig
from .knowledge_ask import _AskTrace, answer_question
from .knowledge_search import QueryEmbedder
from .ollama_adapter import OllamaChatClient, OllamaUnavailable
from .qdrant_vector_store import QdrantVectorStore
from .tenant_context import TenantContext

RUN_TIMEOUT_SECONDS = 120.0
# 最後 10 秒保留給驗權與保存；其他步驟只能使用扣除後的時間。
FINALIZE_RESERVE_SECONDS = 10.0
CLASSIFY_TIMEOUT_SECONDS = 40.0
EXPLAIN_TIMEOUT_SECONDS = 30.0
KNOWLEDGE_TOP_K = 5
UNSUPPORTED_MESSAGE = "目前只提供庫存、銷售、未到貨採購、補貨分析與 SOP 查詢，不會建立、修改或核准採購單。"
_TOOL_BY_INTENT = {
    "stock_status": ("inventory.get_snapshot", False), "sales_summary": ("sales.get_summary", True),
    "open_orders": ("purchase.get_open_orders", False), "replenishment": ("replenishment.get_inputs", True),
}
_KNOWLEDGE_ERRORS = {401: "AUTHORIZATION_REVOKED", 403: "AUTHORIZATION_REVOKED", 404: "AUTHORIZATION_REVOKED",
                     409: "KNOWLEDGE_CONTEXT_CHANGED", 422: "KNOWLEDGE_QUERY_INVALID"}


@dataclass(frozen=True)
class FlowServices:
    """流程的外部依賴；只由 Worker 啟動程式建立。"""

    engine: Engine
    store: RunStore
    erp: ErpConfig
    ollama: Callable[[], OllamaChatClient]
    embedder: Callable[[], QueryEmbedder]
    vector_store: Callable[[UUID, str], QdrantVectorStore]


class FlowState(TypedDict, total=False):
    intent: str
    skus: list[str]
    rows: dict[str, list[Any]]
    as_of: str | None
    analysis: Analysis
    result: dict[str, Any]
    refs: list[dict[str, Any]]
    status: str


class RunFlow:
    """執行一筆已領取的工作；例外交由 Worker 轉成固定錯誤碼。"""

    def __init__(self, services: FlowServices, run: ClaimedRun) -> None:
        self._services, self._run = services, run
        self._deadline = time.monotonic() + RUN_TIMEOUT_SECONDS - FINALIZE_RESERVE_SECONDS

    def execute(self) -> str:
        """執行到保存為止，回傳最終狀態（completed 或 cancelled）。"""
        graph = StateGraph(FlowState)
        for name, step in (("authorize", lambda _: {}), ("classify", self._classify), ("knowledge", self._knowledge),
                           ("query_erp", self._query_erp), ("unsupported", self._unsupported), ("analyze", self._analyze),
                           ("explain", self._explain), ("finalize", self._finalize)):
            graph.add_node(name, self._step(name, step))
        graph.add_edge(START, "authorize")
        graph.add_edge("authorize", "classify")
        graph.add_conditional_edges("classify", lambda state: "query_erp" if state["intent"] in ERP_INTENTS else state["intent"],
                                    ["knowledge", "query_erp", "unsupported"])
        graph.add_edge("query_erp", "analyze")
        graph.add_edge("analyze", "explain")
        for name in ("knowledge", "unsupported", "explain"):
            graph.add_edge(name, "finalize")
        graph.add_edge("finalize", END)
        return graph.compile().invoke({})["status"]

    def _step(self, name: str, step: Callable[[FlowState], dict[str, Any]]) -> Callable[[FlowState], dict[str, Any]]:
        def node(state: FlowState) -> dict[str, Any]:
            store, started = self._services.store, time.monotonic()
            store.authorize(self._run)
            if name not in ("explain", "finalize") and started >= self._deadline:
                raise RunFailed("RUN_TIMEOUT")
            if name == "finalize":
                return step(state)  # 保存後租約即結束，無法再新增事件；完成狀態由執行紀錄本身表示。
            store.event(self._run, name, "started")
            try:
                update = step(state)
            except RunFailed as error:
                store.event(self._run, name, "failed", self._elapsed(started), code=error.code)
                raise
            store.event(self._run, name, "completed", self._elapsed(started))
            return update
        return node

    @staticmethod
    def _elapsed(started: float) -> int:
        return int((time.monotonic() - started) * 1000)

    def _limit(self, seconds: float) -> float:
        return min(self._deadline, time.monotonic() + seconds)

    def _classify(self, _: FlowState) -> dict[str, Any]:
        result = classify(self._services.ollama(), self._run.message, self._limit(CLASSIFY_TIMEOUT_SECONDS))
        # 模型可能把問題中的倉庫代碼當成商品代碼，會使查詢結果變成空的；倉庫範圍只取自畫面。
        return {"intent": result.intent, "skus": [sku for sku in result.skus if sku not in self._run.warehouse_codes]}

    def _query_erp(self, state: FlowState) -> dict[str, Any]:
        run = self._run
        if not run.warehouse_codes:
            raise RunFailed("NO_WAREHOUSE_ACCESS")
        tool, uses_period = _TOOL_BY_INTENT[state["intent"]]
        client = ErpClient(self._services.erp, run.tenant_id, run.run_id, lambda: self._services.store.authorize(run), self._deadline)
        rows = {warehouse: client.fetch(tool, warehouse, skus=state["skus"] or None,
                                        period_days=run.period_days if uses_period else None)
                for warehouse in run.warehouse_codes}
        return {"rows": rows, "as_of": client.as_of}

    def _analyze(self, state: FlowState) -> dict[str, Any]:
        return {"analysis": analyze(state["intent"], state["rows"], self._run.period_days)}

    def _explain(self, state: FlowState) -> dict[str, Any]:
        analysis = state["analysis"]
        found = {item["sku"] for item in analysis.items}
        limit = self._limit(EXPLAIN_TIMEOUT_SECONDS)
        summary = explain(self._services.ollama(), analysis.facts, limit) if analysis.items and limit > time.monotonic() else None
        return {"refs": [], "result": {
            "explanation": summary or analysis.template, "explanation_source": "model" if summary else "template",
            "as_of": state["as_of"], "items": analysis.items,
            # 銷售與未到貨只列出有紀錄的商品，因此只能說「沒有資料」，不能說商品不存在。
            "missing_skus": [sku for sku in state["skus"] if sku not in found],
        }}

    def _unsupported(self, _: FlowState) -> dict[str, Any]:
        return {"refs": [], "result": {"explanation": UNSUPPORTED_MESSAGE, "explanation_source": "template", "items": []}}

    def _knowledge(self, _: FlowState) -> dict[str, Any]:
        run, services = self._run, self._services
        trace = _AskTrace(trace_id=str(run.run_id))
        outcome = "error"
        try:
            with Session(services.engine) as db:
                answer = answer_question(
                    db, TenantContext(run.tenant_id, run.user_id, "", ""), Principal(run.user_id, run.session_id, ""),
                    run.message, KNOWLEDGE_TOP_K, embedder=services.embedder(), store_factory=services.vector_store,
                    client=services.ollama(), trace=trace, deadline=self._deadline, authority=RunAuthority(run))
            outcome = answer.evidence_status
        except AuthError as error:
            outcome = f"http_{error.status_code}"
            raise RunFailed(_KNOWLEDGE_ERRORS.get(error.status_code, "KNOWLEDGE_UNAVAILABLE")) from None
        except OllamaUnavailable:
            outcome = "model_unavailable"
            raise RunFailed("MODEL_UNAVAILABLE") from None
        finally:
            trace.emit(outcome)
        return {
            "result": {"explanation": answer.answer, "explanation_source": "knowledge", "items": [],
                       "evidence_status": answer.evidence_status, "language_mismatch": answer.language_mismatch,
                       "citations": [citation.model_dump(mode="json") for citation in answer.citations]},
            # 保存全部送入模型的來源（含未被引用者），讀取時逐一重新驗權。
            "refs": [{"version_id": str(chunk.version_id), "chunk_index": chunk.chunk_index, "build_id": str(chunk.build_id),
                      "publication_revision": chunk.publication_revision, "point_id": str(chunk.point_id)}
                     for chunk in answer.sources],
        }

    def _finalize(self, state: FlowState) -> dict[str, Any]:
        return {"status": self._services.store.finish(self._run, state["intent"], state["result"], state["refs"])}
