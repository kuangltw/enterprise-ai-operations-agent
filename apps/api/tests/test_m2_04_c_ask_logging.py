"""M2-04-C Ask 失敗路徑的記錄外洩測試（設計 C3；Codex R04 發現 S1）。

職責：對 `POST /api/v1/knowledge/ask` 的每一類失敗路徑，以 caplog（DEBUG）收集「全部」記錄，
用同一個斷言函式確認記錄的訊息、args、例外與堆疊文字（含 __cause__／__context__ 鏈）以及 extra 欄位
都不含敏感內容：問題原文、來源 Chunk 文字、模型回答文字、Ollama 端點 URL／主機名、JWT 簽章金鑰。

設計理由：
- 每個情境同時斷言回應狀態碼、固定錯誤碼與 `src.knowledge_ask` 的 outcome，並以「到達證據」逐情境
  斷言實際走到的階段（假 Ollama 的連線／`/api/chat` 次數、R1／R2 驗權次數、模型階段事件序列、
  DNS／解析呼叫次數）。相同的 503 不足以證明分支，所以每個情境各自定義精確期望值，不共用寬鬆條件。
- Adapter 層的失敗（DNS、連線、HTTP 狀態、回應大小、JSON、期限、版本／digest）使用真實的
  `OllamaChatClient` 連到本機假 Ollama，並把端點主機名設為哨兵字串，才能驗證端點不會流入記錄。
- 本檔只重用 test_m2_04_c_ask_unit.py 的 fixture 與 helper，不修改該檔；不需要真實 Ollama 或資料庫。
"""

from __future__ import annotations

from contextlib import ExitStack
import json
import logging
import socket
import time
import traceback
from typing import Any, Callable

import pytest
from sqlalchemy.exc import OperationalError

from src import knowledge_ask as ask_mod
from src import ollama_adapter as oa
from src.document_uploads import KnowledgeContextChanged, SessionUnauthorized
from src.knowledge_search import ScoredChunk
from src.main import app
from src.ollama_adapter import OllamaChatClient, get_ollama_client

# 匯入 fixture（api、fake_ollama）與共用 helper；pytest 以名稱註冊 fixture。
from test_m2_04_c_ask_unit import (  # noqa: F401  (fixture 需匯入才會被收集)
    DIGEST,
    SECRET_ANSWER,
    SECRET_CONTEXT,
    SECRET_QUESTION,
    _answer,
    _chunk,
    _config,
    _FakeClient,
    _set_settings,
    api,
    fake_ollama,
)

# 端點哨兵：主機名與完整 URL 都不得出現在任何記錄。
SENTINEL_HOST = "secret-ollama-host.internal"
SENTINEL_PUBLIC_URL = "http://secret-public-ollama.example.com:11434"
JWT_KEY = "synthetic-unit-test-jwt-signing-key-only"  # 與 api fixture 設定相同

# 唯一 ASCII 哨兵：即使中文被記錄成 \uXXXX 跳脫形式，哨兵仍會原樣出現而被抓到。
SENT_Q, SENT_C, SENT_A = "QSENT-7f3a91c2", "CSENT-5b8e04d7", "ASENT-c19d62e8"
QUESTION = f"{SECRET_QUESTION} {SENT_Q}"
CONTEXT = f"{SECRET_CONTEXT} {SENT_C}"
ANSWER = f"{SECRET_ANSWER} {SENT_A}"

# logging.LogRecord 的標準屬性；其餘屬性視為 extra 欄位一併檢查。
_STANDARD_ATTRS = set(logging.LogRecord("n", logging.INFO, "p", 1, "m", None, None).__dict__) | {"message", "asctime"}


def _record_texts(record: logging.LogRecord) -> list[str]:
    """攤平單筆記錄的所有可能夾帶文字：訊息、args、例外鏈、堆疊與 extra 欄位。"""
    texts = [str(record.msg), record.getMessage(), repr(record.args), record.name]
    if record.exc_info and record.exc_info[1] is not None:
        exc = record.exc_info[1]
        texts.append("".join(traceback.format_exception(type(exc), exc, exc.__traceback__)))
        seen: set[int] = set()
        while exc is not None and id(exc) not in seen:  # 逐層檢查例外文字與參數
            seen.add(id(exc))
            texts.append(f"{exc!r} {exc!s} {exc.args!r}")
            exc = exc.__cause__ or exc.__context__
    texts.append(record.exc_text or "")
    texts.append(record.stack_info or "")
    for key, value in record.__dict__.items():
        if key not in _STANDARD_ATTRS:
            texts.append(f"{key}={value!r}")
    return texts


def _variants(secret: str) -> set[str]:
    """同一敏感字串可能的記錄形式：原文、JSON 跳脫（ensure_ascii 開／關）、repr；一律轉小寫比對。

    `json.dumps` 預設把中文轉為 Unicode 跳脫（反斜線加 u 與十六進位，大小寫不一），所以比對時統一小寫。
    """
    forms = {
        secret,
        json.dumps(secret)[1:-1],
        json.dumps(secret, ensure_ascii=False)[1:-1],
        repr(secret)[1:-1],
        repr(secret),
    }
    return {f.lower() for f in forms if f}


def assert_logs_contain_no_sensitive_content(records: list[logging.LogRecord], forbidden: list[str]) -> None:
    """共用斷言：全部記錄的所有文字來源都不含任一敏感字串（含其 JSON 跳脫與 repr 形式）。"""
    variants = {secret: _variants(secret) for secret in forbidden}
    for record in records:
        for text in _record_texts(record):
            lowered = text.lower()
            for secret, forms in variants.items():
                for form in forms:
                    assert form not in lowered, f"記錄 {record.name}/{record.levelname} 外洩敏感內容 {secret[:8]}…"


FORBIDDEN = [
    QUESTION, CONTEXT, ANSWER, SECRET_QUESTION, SECRET_CONTEXT, SECRET_ANSWER, SENT_Q, SENT_C, SENT_A, JWT_KEY,
    SENTINEL_HOST, SENTINEL_PUBLIC_URL, "secret-ollama", "secret-public-ollama",
    "機密問題", "機密內文", "機密答案",
]


def test_leak_assertion_detects_each_kind_of_leak():
    """斷言函式本身要真的會失敗，避免守門測試形同虛設。"""
    base = dict(name="x", level=logging.INFO, pathname="p", lineno=1)

    def make(msg: str, args: Any = None, exc: BaseException | None = None, **extra: Any) -> logging.LogRecord:
        rec = logging.LogRecord(msg=msg, args=args, exc_info=(type(exc), exc, None) if exc else None, **base)
        rec.__dict__.update(extra)
        return rec

    assert_logs_contain_no_sensitive_content([make("clean")], FORBIDDEN)
    leaks = [
        make(SECRET_QUESTION),
        make("v=%s", (SECRET_CONTEXT,)),
        make("e", exc=RuntimeError(SECRET_ANSWER)),
        make("e", exc=ValueError(f"http://{SENTINEL_HOST}:1")),
        make("ok", payload=JWT_KEY),
    ]
    for leak in leaks:
        with pytest.raises(AssertionError):
            assert_logs_contain_no_sensitive_content([leak], FORBIDDEN)
    # 跳脫形式：只出現 \uXXXX（json.dumps 預設）或 ensure_ascii=False 內層、repr 形式，也必須被抓到。
    escaped_only = [
        make(json.dumps(SECRET_QUESTION)),
        make("v=%s", (json.dumps(SECRET_CONTEXT),)),
        make("e", exc=RuntimeError(json.dumps({"a": SECRET_ANSWER}))),
        make("ok", payload=json.dumps(QUESTION, ensure_ascii=False)),
        make(repr(SECRET_ANSWER)),
        make(json.dumps(SECRET_QUESTION).upper().replace("\\U", "\\u")),  # 十六進位大寫
    ]
    for record in escaped_only:
        assert SECRET_QUESTION not in record.getMessage()  # 樣本只含跳脫／repr 形式，不含原文
        with pytest.raises(AssertionError):
            assert_logs_contain_no_sensitive_content([record], FORBIDDEN)
    for sentinel in (SENT_Q, SENT_C, SENT_A):  # 哨兵單獨出現（中文已被濾掉）也要失敗
        with pytest.raises(AssertionError):
            assert_logs_contain_no_sensitive_content([make(f"x {sentinel} y")], FORBIDDEN)
    chained = RuntimeError("outer")
    chained.__cause__ = ValueError(SENTINEL_PUBLIC_URL)
    with pytest.raises(AssertionError):
        assert_logs_contain_no_sensitive_content([make("e", exc=chained)], FORBIDDEN)


# ---------------------------------------------------------------- 情境：每個函式回傳 (狀態碼, 錯誤碼, outcome, 到達證據檢查)

Reach = Callable[[dict, Any], None]
Scenario = Callable[..., tuple[int, str, str, Reach]]
UNAVAILABLE = "KNOWLEDGE_SERVICE_UNAVAILABLE"
CHANGED = "KNOWLEDGE_CONTEXT_CHANGED"

# 假客戶端（_FakeClient）的模型階段事件序列：以事件順序證明失敗發生在哪一站。
EV_PRE_R1 = ["slot", "preflight", "verify"]  # R1 驗權當下失敗；slot 假實作未在例外時追加 slot_released
EV_TO_PARSE = ["slot", "preflight", "verify", "chat", "slot_released"]  # 模型已回覆、尚未 R2
EV_TO_R2 = EV_TO_PARSE + ["verify"]  # R2 已執行


def _reach(
    *, connections: int | None = None, chat: int | None = None, verify: int | None = None,
    events: list[str] | None = None, received: int | None = None, probe: dict | None = None,
) -> Reach:
    """逐情境的到達證據：只檢查該情境明確宣告的項目，且每項都是精確值（不用寬鬆的 >=1）。

    - connections／chat：假 Ollama 收到的全部請求數／`/api/chat` 請求數（版本、digest 屬 GET）。
    - verify：R1＋R2 驗權呼叫總次數；events／received：假客戶端的階段事件與模型實收次數。
    - probe：DNS／解析器被呼叫的次數。Retrieve（R0）一律必須已執行，證明請求通過前置驗證。
    """
    assert any(v is not None for v in (connections, chat, verify, events, received, probe)), "必須宣告至少一項證據"

    def check(state: dict, fake: Any) -> None:
        assert state.get("retrieve_question"), "R0 檢索未執行：請求在前置階段就結束"
        if connections is not None:
            assert fake.connections == connections, f"假 Ollama 請求數 {fake.connections} != {connections}"
        if chat is not None:
            assert len(fake.chat_requests) == chat, f"/api/chat 次數 {len(fake.chat_requests)} != {chat}"
        if verify is not None:
            assert len(state["verify_calls"]) == verify, f"驗權次數 {len(state['verify_calls'])} != {verify}"
        client = state.get("client")
        if events is not None:
            assert client.events == events, f"事件序列 {client.events} != {events}"
        if received is not None:
            assert len(client.received) == received, f"模型實收 {len(client.received)} != {received}"
        if probe is not None:
            assert state.get("probe", {}) == probe, f"探針 {state.get('probe')} != {probe}"

    return check


def _real_client(api_state: dict, fake: Any, **overrides: Any) -> OllamaChatClient:
    """真實 Adapter：端點主機名為哨兵，解析固定導向本機假 Ollama。"""
    addrs = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", fake.port))]
    client = OllamaChatClient(
        _config(fake.port, host=SENTINEL_HOST, **overrides), resolver=lambda h, p, t: addrs
    )
    return api_state["use"](client)


def _chat_body(content: str) -> dict:
    return {
        "model": "qwen3.5:latest", "done": True, "done_reason": "stop",
        "message": {"role": "assistant", "content": content},
        "prompt_eval_count": 10, "eval_count": 5,
    }


# 設定類：Ollama 設定無效 → 客戶端在 slot() 就失敗；零連線、零驗權。
def sc_unconfigured(state, fake, monkeypatch, stack):
    _set_settings(monkeypatch, ollama_base_url=None)
    app.dependency_overrides.pop(get_ollama_client, None)
    return 503, UNAVAILABLE, "model_unavailable", _reach(connections=0, chat=0, verify=0)


def sc_non_local_endpoint(state, fake, monkeypatch, stack):
    _set_settings(monkeypatch, ollama_base_url=SENTINEL_PUBLIC_URL)
    app.dependency_overrides.pop(get_ollama_client, None)
    return 503, UNAVAILABLE, "model_unavailable", _reach(connections=0, chat=0, verify=0)


# 部署類：preflight 內失敗；發生在 R1 之前，且 /api/chat 不得被呼叫。
def sc_version_mismatch(state, fake, monkeypatch, stack):
    fake.version = {"version": "9.9.9"}
    _real_client(state, fake)
    return 503, UNAVAILABLE, "model_unavailable", _reach(connections=1, chat=0, verify=0)  # 只有 /api/version


def sc_digest_mismatch(state, fake, monkeypatch, stack):
    fake.default_tags = {"models": [{"name": "qwen3.5:latest", "digest": "b" * 64}]}
    _real_client(state, fake)
    return 503, UNAVAILABLE, "model_unavailable", _reach(connections=2, chat=0, verify=0)  # 版本通過後 /api/tags 失敗


def sc_dns_failure(state, fake, monkeypatch, stack):
    probe = state.setdefault("probe", {"dns": 0})

    def failing(*args, **kwargs):
        probe["dns"] += 1
        raise socket.gaierror(-2, f"Name or service not known: {SENTINEL_HOST}")

    monkeypatch.setattr(oa.socket, "getaddrinfo", failing)
    state["use"](OllamaChatClient(_config(fake.port, host=SENTINEL_HOST)))  # 預設解析器 → 呼叫上面的假 getaddrinfo
    # 解析恰好嘗試一次（preflight 的第一個請求）；無任何連線送達假 Ollama。
    return 503, UNAVAILABLE, "model_unavailable", _reach(connections=0, chat=0, verify=0, probe={"dns": 1})


def sc_connection_refused(state, fake, monkeypatch, stack):
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    port = listener.getsockname()[1]
    listener.close()  # 關閉後該埠無人監聽
    probe = state.setdefault("probe", {"resolve": 0})
    addrs = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port))]

    def resolver(host, p, timeout):
        probe["resolve"] += 1
        return addrs

    state["use"](OllamaChatClient(_config(port, host=SENTINEL_HOST), resolver=resolver))
    # 解析成功一次後連線被拒；假 Ollama（另一埠）不會收到任何請求。
    return 503, UNAVAILABLE, "model_unavailable", _reach(connections=0, chat=0, verify=0, probe={"resolve": 1})


# 推論類：已通過 preflight 與 R1，/api/chat 恰好送出一次（GET version、GET tags、POST chat ＝ 3 個請求）；
# 失敗後不得進入 R2（驗權恰 1 次，即只有 R1）。
_AT_CHAT = dict(connections=3, chat=1, verify=1)


def sc_http_non_200(state, fake, monkeypatch, stack):
    fake.chat_status = 500
    fake.chat_body = {"error": f"boom {ANSWER} {CONTEXT}"}
    _real_client(state, fake)
    return 503, UNAVAILABLE, "model_unavailable", _reach(**_AT_CHAT)


def sc_response_too_large(state, fake, monkeypatch, stack):
    fake.chat_body = (ANSWER * 40000).encode("utf-8")  # > MAX_RESPONSE_BYTES
    _real_client(state, fake)
    return 503, UNAVAILABLE, "model_unavailable", _reach(**_AT_CHAT)


def sc_invalid_json_response(state, fake, monkeypatch, stack):
    fake.chat_body = f"{{not json {ANSWER}".encode("utf-8")
    _real_client(state, fake)
    return 503, UNAVAILABLE, "model_unavailable", _reach(**_AT_CHAT)


def sc_incomplete_inference(state, fake, monkeypatch, stack):
    body = _chat_body(_answer("supported", ANSWER, ["S1"]))
    body["done_reason"] = "length"
    fake.chat_body = body
    _real_client(state, fake)
    return 503, UNAVAILABLE, "model_unavailable", _reach(**_AT_CHAT)


def sc_deadline_expired(state, fake, monkeypatch, stack):
    # 只讓 /api/chat 延遲（chat_handler 在回應前睡眠），確保期限是在推論等待中到期，而非版本核對。
    def slow_chat(request):
        time.sleep(0.6)
        return _chat_body(_answer("supported", ANSWER, ["S1"]))

    fake.chat_handler = slow_chat
    _real_client(state, fake, timeout_seconds=0.3)
    return 503, UNAVAILABLE, "model_unavailable", _reach(**_AT_CHAT)


def sc_slot_full(state, fake, monkeypatch, stack):
    client = _real_client(state, fake)
    stack.enter_context(client.slot())  # 名額（max_concurrency=1）已被占用
    # 名額被占時不得進入 preflight：零連線、零驗權。
    return 503, UNAVAILABLE, "model_unavailable", _reach(connections=0, chat=0, verify=0)


def _contract(content: str) -> Scenario:
    def scenario(state, fake, monkeypatch, stack):
        state["use"](_FakeClient(content))
        # 模型已回覆（chat 事件）、R1 已執行；契約解析失敗發生在 R2 之前，驗權恰 1 次、模型實收 1 次。
        return 503, UNAVAILABLE, "model_unavailable", _reach(
            verify=1, events=EV_TO_PARSE, received=1, connections=0, chat=0
        )

    return scenario


def sc_context_over_budget(state, fake, monkeypatch, stack):
    state["ranked"] = [ScoredChunk(_chunk(0, CONTEXT + "字" * 5000), 1.0)]
    state["use"](_FakeClient(_answer("supported", ANSWER, ["S1"]), num_ctx=4096))
    # 組裝 Context 即失敗：連 slot 都未取得，零驗權、零模型事件。
    return 503, UNAVAILABLE, "model_unavailable", _reach(verify=0, events=[], received=0)


def _r_scenario(verify_steps: list, status: int, code: str, outcome: str, *, events: list[str], verify: int) -> Scenario:
    def scenario(state, fake, monkeypatch, stack):
        state["use"](_FakeClient(_answer("supported", ANSWER, ["S1"])))
        state["verify"] = list(verify_steps)
        reached = _reach(verify=verify, events=events, received=1 if "chat" in events else 0)
        return status, code, outcome, reached

    return scenario


R1_CHANGED = [KnowledgeContextChanged(f"{CONTEXT} {QUESTION}")]
R1_CONTENT = [lambda refs: [_chunk(0, content_hash="changed"), _chunk(1)]]
R1_DB = [OperationalError("SELECT 1", {}, Exception(f"db down {QUESTION}"))]
R2_CHANGED = [None, KnowledgeContextChanged(f"{CONTEXT} {ANSWER}")]
R2_REVISION = [None, lambda refs: [_chunk(0), _chunk(1, revision=2)]]
R2_DB = [None, OperationalError("SELECT 1", {}, Exception(f"db down {CONTEXT}"))]
R2_UNAUTH = [None, SessionUnauthorized(f"{CONTEXT}")]

SCENARIOS: dict[str, Scenario] = {
    "config_unconfigured": sc_unconfigured,
    "config_non_local_endpoint": sc_non_local_endpoint,
    "deploy_version_mismatch": sc_version_mismatch,
    "deploy_digest_mismatch": sc_digest_mismatch,
    "dns_failure": sc_dns_failure,
    "connection_refused": sc_connection_refused,
    "http_non_200": sc_http_non_200,
    "response_too_large": sc_response_too_large,
    "response_invalid_json": sc_invalid_json_response,
    "inference_not_completed": sc_incomplete_inference,
    "deadline_expired": sc_deadline_expired,
    "slot_full": sc_slot_full,
    "contract_forged_citation": _contract(_answer("supported", ANSWER, ["S9"])),
    "contract_extra_field": _contract(
        json.dumps({"evidence_status": "supported", "answer": ANSWER, "citations": ["S1"], "tool": "x"})
    ),
    "contract_supported_without_citations": _contract(_answer("supported", ANSWER, [])),
    "contract_output_not_json": _contract(ANSWER),
    "context_over_budget": sc_context_over_budget,
    # R1：模型零接收（received=0、事件序列止於 verify），驗權恰 1 次。
    "r1_context_changed": _r_scenario(R1_CHANGED, 409, CHANGED, "http_409", events=EV_PRE_R1, verify=1),
    "r1_content_changed": _r_scenario(R1_CONTENT, 409, CHANGED, "http_409", events=EV_PRE_R1, verify=1),
    "r1_database_error": _r_scenario(R1_DB, 503, UNAVAILABLE, "http_503", events=EV_PRE_R1, verify=1),
    # R2：模型已回覆且已釋放名額，驗權恰 2 次（R1＋R2）。
    "r2_context_changed": _r_scenario(R2_CHANGED, 409, CHANGED, "http_409", events=EV_TO_R2, verify=2),
    "r2_revision_changed": _r_scenario(R2_REVISION, 409, CHANGED, "http_409", events=EV_TO_R2, verify=2),
    "r2_database_error": _r_scenario(R2_DB, 503, UNAVAILABLE, "http_503", events=EV_TO_R2, verify=2),
    "r2_session_unauthorized": _r_scenario(R2_UNAUTH, 401, "UNAUTHORIZED", "http_401", events=EV_TO_R2, verify=2),
}


@pytest.mark.parametrize("name", list(SCENARIOS))
def test_ask_failure_path_logs_contain_no_sensitive_content(name, api, fake_ollama, monkeypatch, caplog):
    client, state = api
    # 預設為合法的假 Ollama 設定；各情境再覆寫成要測的失敗條件。
    _set_settings(monkeypatch)
    # 含 ASCII 哨兵的來源 Chunk，供跳脫形式比對。
    state["ranked"] = [ScoredChunk(_chunk(0, CONTEXT), 0.9), ScoredChunk(_chunk(1, CONTEXT), 0.8)]
    caplog.set_level(logging.DEBUG)
    with ExitStack() as stack:
        status, code, outcome, reach = SCENARIOS[name](state, fake_ollama, monkeypatch, stack)
        resp = client.post(
            "/api/v1/knowledge/ask",
            json={"question": QUESTION},
            headers={"X-Request-ID": "00000000-0000-0000-0000-00000000abcd"},
        )

    # 確認真的走到目標失敗路徑：狀態碼、固定錯誤碼與 Ask 結構化記錄的 outcome 都吻合……
    assert resp.status_code == status, resp.text
    assert resp.json()["error"]["code"] == code
    for secret in (ANSWER, CONTEXT, QUESTION, SENTINEL_HOST, SENT_Q, SENT_C, SENT_A):
        assert secret not in resp.text
    ask_records = [r for r in caplog.records if r.name == "src.knowledge_ask"]
    assert [json.loads(r.getMessage().split(" ", 1)[1])["outcome"] for r in ask_records] == [outcome]
    # ……且逐情境的到達證據（請求次數、驗權次數、階段事件）證明失敗發生在預期的那一站。
    reach(state, fake_ollama)

    assert caplog.records, "必須至少收集到 Ask 結構化記錄，否則斷言無意義"
    assert_logs_contain_no_sensitive_content(caplog.records, FORBIDDEN)


def test_ask_failure_scenarios_cover_every_required_failure_class():
    """防止日後有人刪掉情境而不自知：任務要求的失敗類別都必須有對應情境。"""
    required = {
        "config_unconfigured", "deploy_version_mismatch", "dns_failure", "connection_refused", "http_non_200",
        "response_too_large", "response_invalid_json", "contract_forged_citation", "contract_extra_field",
        "contract_supported_without_citations", "r1_context_changed", "r2_context_changed", "slot_full",
        "deadline_expired",
    }
    assert required <= set(SCENARIOS)
    assert ask_mod.logger.name == "src.knowledge_ask"
