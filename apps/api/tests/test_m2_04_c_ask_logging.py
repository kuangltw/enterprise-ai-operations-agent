"""M2-04-C Ask 失敗路徑的記錄外洩測試（設計 C3；Codex R04 發現 S1）。

職責：對 `POST /api/v1/knowledge/ask` 的每一類失敗路徑，以 caplog（DEBUG）收集「全部」記錄，
用同一個斷言函式確認記錄的訊息、args、例外與堆疊文字（含 __cause__／__context__ 鏈）以及 extra 欄位
都不含敏感內容：問題原文、來源 Chunk 文字、模型回答文字、Ollama 端點 URL／主機名、JWT 簽章金鑰。

設計理由：
- 每個情境同時斷言回應狀態碼、固定錯誤碼與 `src.knowledge_ask` 的 outcome，確保真的走到該失敗路徑，
  而不是因前置失敗提早結束。
- Adapter 層的失敗（DNS、連線、HTTP 狀態、回應大小、JSON、期限、版本／digest）使用真實的
  `OllamaChatClient` 連到本機假 Ollama，並把端點主機名設為哨兵字串，才能驗證端點不會流入記錄。
- 本檔只重用 test_m2_04_c_ask_unit.py 的 fixture 與 helper，不修改該檔；不需要真實 Ollama 或資料庫。
"""

from __future__ import annotations

from contextlib import ExitStack
import json
import logging
import socket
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


def assert_logs_contain_no_sensitive_content(records: list[logging.LogRecord], forbidden: list[str]) -> None:
    """共用斷言：全部記錄的所有文字來源都不含任一敏感字串。"""
    for record in records:
        for text in _record_texts(record):
            for secret in forbidden:
                assert secret not in text, f"記錄 {record.name}/{record.levelname} 外洩敏感內容 {secret[:8]}…"


FORBIDDEN = [
    SECRET_QUESTION, SECRET_CONTEXT, SECRET_ANSWER, JWT_KEY,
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
    chained = RuntimeError("outer")
    chained.__cause__ = ValueError(SENTINEL_PUBLIC_URL)
    with pytest.raises(AssertionError):
        assert_logs_contain_no_sensitive_content([make("e", exc=chained)], FORBIDDEN)


# ---------------------------------------------------------------- 情境：每個函式回傳 (狀態碼, 錯誤碼, outcome)

Scenario = Callable[..., tuple[int, str, str]]
UNAVAILABLE = "KNOWLEDGE_SERVICE_UNAVAILABLE"
CHANGED = "KNOWLEDGE_CONTEXT_CHANGED"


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


def sc_unconfigured(state, fake, monkeypatch, stack):
    _set_settings(monkeypatch, ollama_base_url=None)
    app.dependency_overrides.pop(get_ollama_client, None)
    return 503, UNAVAILABLE, "model_unavailable"


def sc_non_local_endpoint(state, fake, monkeypatch, stack):
    _set_settings(monkeypatch, ollama_base_url=SENTINEL_PUBLIC_URL)
    app.dependency_overrides.pop(get_ollama_client, None)
    return 503, UNAVAILABLE, "model_unavailable"


def sc_version_mismatch(state, fake, monkeypatch, stack):
    fake.version = {"version": "9.9.9"}
    _real_client(state, fake)
    return 503, UNAVAILABLE, "model_unavailable"


def sc_digest_mismatch(state, fake, monkeypatch, stack):
    fake.default_tags = {"models": [{"name": "qwen3.5:latest", "digest": "b" * 64}]}
    _real_client(state, fake)
    return 503, UNAVAILABLE, "model_unavailable"


def sc_dns_failure(state, fake, monkeypatch, stack):
    def failing(*args, **kwargs):
        raise socket.gaierror(-2, f"Name or service not known: {SENTINEL_HOST}")

    monkeypatch.setattr(oa.socket, "getaddrinfo", failing)
    state["use"](OllamaChatClient(_config(fake.port, host=SENTINEL_HOST)))  # 預設解析器 → 呼叫上面的假 getaddrinfo
    return 503, UNAVAILABLE, "model_unavailable"


def sc_connection_refused(state, fake, monkeypatch, stack):
    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()  # 關閉後該埠無人監聽
    addrs = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port))]
    state["use"](OllamaChatClient(_config(port, host=SENTINEL_HOST), resolver=lambda h, p, t: addrs))
    return 503, UNAVAILABLE, "model_unavailable"


def sc_http_non_200(state, fake, monkeypatch, stack):
    fake.chat_status = 500
    fake.chat_body = {"error": f"boom {SECRET_ANSWER} {SECRET_CONTEXT}"}
    _real_client(state, fake)
    return 503, UNAVAILABLE, "model_unavailable"


def sc_response_too_large(state, fake, monkeypatch, stack):
    fake.chat_body = (SECRET_ANSWER * 40000).encode("utf-8")  # > MAX_RESPONSE_BYTES
    _real_client(state, fake)
    return 503, UNAVAILABLE, "model_unavailable"


def sc_invalid_json_response(state, fake, monkeypatch, stack):
    fake.chat_body = f"{{not json {SECRET_ANSWER}".encode("utf-8")
    _real_client(state, fake)
    return 503, UNAVAILABLE, "model_unavailable"


def sc_incomplete_inference(state, fake, monkeypatch, stack):
    body = _chat_body(_answer("supported", SECRET_ANSWER, ["S1"]))
    body["done_reason"] = "length"
    fake.chat_body = body
    _real_client(state, fake)
    return 503, UNAVAILABLE, "model_unavailable"


def sc_deadline_expired(state, fake, monkeypatch, stack):
    fake.header_delay = 0.6
    _real_client(state, fake, timeout_seconds=0.3)
    return 503, UNAVAILABLE, "model_unavailable"


def sc_slot_full(state, fake, monkeypatch, stack):
    client = _real_client(state, fake)
    stack.enter_context(client.slot())  # 名額（max_concurrency=1）已被占用
    return 503, UNAVAILABLE, "model_unavailable"


def _contract(content: str) -> Scenario:
    def scenario(state, fake, monkeypatch, stack):
        state["use"](_FakeClient(content))
        return 503, UNAVAILABLE, "model_unavailable"

    return scenario


def sc_context_over_budget(state, fake, monkeypatch, stack):
    state["ranked"] = [ScoredChunk(_chunk(0, SECRET_CONTEXT + "字" * 5000), 1.0)]
    state["use"](_FakeClient(_answer("supported", SECRET_ANSWER, ["S1"]), num_ctx=4096))
    return 503, UNAVAILABLE, "model_unavailable"


def sc_r1_context_changed(state, fake, monkeypatch, stack):
    state["use"](_FakeClient(_answer("supported", SECRET_ANSWER, ["S1"])))
    state["verify"] = [KnowledgeContextChanged(f"{SECRET_CONTEXT} {SECRET_QUESTION}")]
    return 409, CHANGED, "http_409"


def sc_r1_content_changed(state, fake, monkeypatch, stack):
    state["use"](_FakeClient(_answer("supported", SECRET_ANSWER, ["S1"])))
    state["verify"] = [lambda refs: [_chunk(0, content_hash="changed"), _chunk(1)]]
    return 409, CHANGED, "http_409"


def sc_r2_context_changed(state, fake, monkeypatch, stack):
    state["use"](_FakeClient(_answer("supported", SECRET_ANSWER, ["S1"])))
    state["verify"] = [None, KnowledgeContextChanged(f"{SECRET_CONTEXT} {SECRET_ANSWER}")]
    return 409, CHANGED, "http_409"


def sc_r2_revision_changed(state, fake, monkeypatch, stack):
    state["use"](_FakeClient(_answer("supported", SECRET_ANSWER, ["S1"])))
    state["verify"] = [None, lambda refs: [_chunk(0), _chunk(1, revision=2)]]
    return 409, CHANGED, "http_409"


def sc_r2_database_error(state, fake, monkeypatch, stack):
    state["use"](_FakeClient(_answer("supported", SECRET_ANSWER, ["S1"])))
    state["verify"] = [None, OperationalError("SELECT 1", {}, Exception(f"db down {SECRET_CONTEXT}"))]
    return 503, UNAVAILABLE, "http_503"


def sc_r1_database_error(state, fake, monkeypatch, stack):
    state["use"](_FakeClient(_answer("supported", SECRET_ANSWER, ["S1"])))
    state["verify"] = [OperationalError("SELECT 1", {}, Exception(f"db down {SECRET_QUESTION}"))]
    return 503, UNAVAILABLE, "http_503"


def sc_r2_session_unauthorized(state, fake, monkeypatch, stack):
    state["use"](_FakeClient(_answer("supported", SECRET_ANSWER, ["S1"])))
    state["verify"] = [None, SessionUnauthorized(f"{SECRET_CONTEXT}")]
    return 401, "UNAUTHORIZED", "http_401"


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
    "contract_forged_citation": _contract(_answer("supported", SECRET_ANSWER, ["S9"])),
    "contract_extra_field": _contract(
        json.dumps({"evidence_status": "supported", "answer": SECRET_ANSWER, "citations": ["S1"], "tool": "x"})
    ),
    "contract_supported_without_citations": _contract(_answer("supported", SECRET_ANSWER, [])),
    "contract_output_not_json": _contract(SECRET_ANSWER),
    "context_over_budget": sc_context_over_budget,
    "r1_context_changed": sc_r1_context_changed,
    "r1_content_changed": sc_r1_content_changed,
    "r1_database_error": sc_r1_database_error,
    "r2_context_changed": sc_r2_context_changed,
    "r2_revision_changed": sc_r2_revision_changed,
    "r2_database_error": sc_r2_database_error,
    "r2_session_unauthorized": sc_r2_session_unauthorized,
}


@pytest.mark.parametrize("name", list(SCENARIOS))
def test_ask_failure_path_logs_contain_no_sensitive_content(name, api, fake_ollama, monkeypatch, caplog):
    client, state = api
    # 預設為合法的假 Ollama 設定；各情境再覆寫成要測的失敗條件。
    _set_settings(monkeypatch)
    caplog.set_level(logging.DEBUG)
    with ExitStack() as stack:
        status, code, outcome = SCENARIOS[name](state, fake_ollama, monkeypatch, stack)
        resp = client.post(
            "/api/v1/knowledge/ask",
            json={"question": SECRET_QUESTION},
            headers={"X-Request-ID": "00000000-0000-0000-0000-00000000abcd"},
        )

    # 確認真的走到目標失敗路徑：狀態碼、固定錯誤碼與 Ask 結構化記錄的 outcome 都吻合。
    assert resp.status_code == status, resp.text
    assert resp.json()["error"]["code"] == code
    for secret in (SECRET_ANSWER, SECRET_CONTEXT, SECRET_QUESTION, SENTINEL_HOST):
        assert secret not in resp.text
    ask_records = [r for r in caplog.records if r.name == "src.knowledge_ask"]
    assert [json.loads(r.getMessage().split(" ", 1)[1])["outcome"] for r in ask_records] == [outcome]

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
