"""M2-04-D 模型實收記錄代理的單元測試（127.0.0.1 假上游，無外部服務）。"""

from __future__ import annotations

import http.client
import json
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from m2_04_d_ollama_proxy import OllamaRecordingProxy


class _Upstream:
    def __init__(self, mode="ok"):
        outer = self
        self.mode = mode
        self.seen: list[bytes] = []

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
                outer.seen.append(body)
                if outer.mode == "drop":  # 已收到請求後直接斷線：結果不明
                    self.connection.close()
                    return
                data = json.dumps({"echo": json.loads(body)}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


def _post(port, path, payload):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    c.request("POST", path, body=json.dumps(payload), headers={"Content-Type": "application/json"})
    r = c.getresponse()
    return r.status, r.read()


@pytest.fixture()
def up():
    u = _Upstream()
    yield u
    u.close()


def _closed_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def test_forward_success_passes_body_status_and_records_received_and_upstream(tmp_path, up):
    with OllamaRecordingProxy("127.0.0.1", up.port, tmp_path / "proxy.jsonl") as proxy:
        status, data = _post(proxy.port, "/api/chat", {"q": "hello"})
        assert status == 200 and json.loads(data) == {"echo": {"q": "hello"}}
        assert json.loads(up.seen[0]) == {"q": "hello"}
        assert proxy.count("/api/chat") == {"received": 1, "upstream_ok": 1, "upstream_error": 0, "sent": 1}
        recs = proxy.records_since(0)
    kinds = [r["event"] for r in recs]
    assert kinds == ["received", "upstream"]
    assert json.loads(recs[0]["body"]) == {"q": "hello"} and recs[1]["status"] == 200
    lines = (tmp_path / "proxy.jsonl").read_text().strip().splitlines()
    assert len(lines) == 2


def test_no_request_before_send_failure_leaves_zero_records(tmp_path, up):
    """送出前失敗（例如客戶端設定錯誤）：代理沒有任何紀錄，模型實收檢查對象為空。"""
    with OllamaRecordingProxy("127.0.0.1", up.port, tmp_path / "p.jsonl") as proxy:
        mark = proxy.mark()
        with pytest.raises(OSError):
            c = http.client.HTTPConnection("127.0.0.1", _closed_port(), timeout=1)
            c.request("POST", "/api/chat", body="{}")
        assert proxy.records_since(mark) == []
        assert proxy.count("/api/chat")["received"] == 0
        assert up.seen == []


def test_upstream_failure_after_send_is_recorded_as_sent_error(tmp_path):
    u = _Upstream("drop")
    try:
        with OllamaRecordingProxy("127.0.0.1", u.port, tmp_path / "p.jsonl") as proxy:
            mark = proxy.mark()
            status, _ = _post(proxy.port, "/api/chat", {"q": "x"})
            assert status == 502
            assert len(u.seen) == 1  # 上游確實收到
            c = proxy.count("/api/chat")
            assert c["received"] == 1 and c["sent"] == 1 and c["upstream_error"] == 1 and c["upstream_ok"] == 0
            recs = proxy.records_since(mark)
            assert [r["event"] for r in recs] == ["received", "upstream_error"]
            assert recs[1]["sent"] is True
    finally:
        u.close()


def test_upstream_connection_refused_is_received_but_not_sent(tmp_path):
    with OllamaRecordingProxy("127.0.0.1", _closed_port(), tmp_path / "p.jsonl") as proxy:
        status, _ = _post(proxy.port, "/api/chat", {"q": "x"})
        assert status == 502
        c = proxy.count("/api/chat")
        assert c["received"] == 1 and c["sent"] == 0 and c["upstream_error"] == 1


def test_mark_isolates_per_question_records(tmp_path, up):
    with OllamaRecordingProxy("127.0.0.1", up.port, tmp_path / "p.jsonl") as proxy:
        _post(proxy.port, "/api/chat", {"n": 1})
        mark = proxy.mark()
        _post(proxy.port, "/api/chat", {"n": 2})
        bodies = [json.loads(r["body"]) for r in proxy.records_since(mark) if r["event"] == "received"]
    assert bodies == [{"n": 2}]


def test_count_filters_by_path(tmp_path, up):
    with OllamaRecordingProxy("127.0.0.1", up.port, tmp_path / "p.jsonl") as proxy:
        _post(proxy.port, "/api/show", {"a": 1})
        _post(proxy.port, "/api/chat", {"a": 2})
        assert proxy.count("/api/chat")["received"] == 1
        assert proxy.count()["received"] == 2
