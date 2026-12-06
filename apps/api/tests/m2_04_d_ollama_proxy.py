"""M2-04-D 模型實收記錄代理（測試專用，設計 §6）。

職責：在 127.0.0.1 上轉送 API 對 Ollama 的所有 HTTP 請求，並把「收到」與「上游結果」各寫一筆 JSONL，
讓零洩漏檢查能看到模型**實際收到**的完整請求本文。不新增產品設定或端點；只在測試程序／執行器內使用。

不變條件：
- 轉送前先記錄 `received`（含完整本文），因此「只要代理收到請求，不論上游成敗」都能做模型實收檢查。
- 上游失敗時區分 `sent`：連線建立並寫出請求後才失敗為 True（結果不明，Ollama 可能已處理）；
  連線被拒等送出前失敗為 False。回給客戶端一律 502，不重送。
- 計數供與 Ollama 伺服器日誌的 `/api/chat` 筆數對帳：預期 `sent` 數 == Ollama 日誌請求數。
"""

from __future__ import annotations

import http.client
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any


class OllamaRecordingProxy:
    def __init__(self, upstream_host: str, upstream_port: int, log_path: Path | str, *, listen_port: int = 0,
                 upstream_timeout: float = 600.0) -> None:
        self._up = (upstream_host, upstream_port)
        self._timeout = upstream_timeout
        self._log = Path(log_path)
        self._lock = threading.Lock()
        self._records: list[dict[str, Any]] = []
        self._seq = 0
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.0"

            def log_message(self, *_a: Any) -> None:
                pass

            def _handle(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length) if length else b""
                status, data, ctype = outer._forward(self.command, self.path, body)
                self.send_response(status)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            do_POST = do_GET = do_PUT = do_DELETE = do_HEAD = _handle

        self._server = ThreadingHTTPServer(("127.0.0.1", listen_port), Handler)
        self._server.daemon_threads = True
        self.port: int = self._server.server_address[1]
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    # ---- 生命週期 ----
    def __enter__(self) -> "OllamaRecordingProxy":
        self._log.parent.mkdir(parents=True, exist_ok=True)
        self._log.touch()
        self._thread.start()
        return self

    def __exit__(self, *_exc: Any) -> None:
        self._server.shutdown()
        self._server.server_close()

    # ---- 記錄 ----
    def _add(self, rec: dict[str, Any]) -> None:
        with self._lock:
            self._records.append(rec)
            with self._log.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(rec, ensure_ascii=False) + "\n")

    def _forward(self, method: str, path: str, body: bytes) -> tuple[int, bytes, str]:
        with self._lock:
            self._seq += 1
            seq = self._seq
        self._add({"event": "received", "seq": seq, "ts": time.time(), "method": method, "path": path,
                   "body": body.decode("utf-8", "replace")})
        sent = False
        try:
            conn = http.client.HTTPConnection(*self._up, timeout=self._timeout)
            conn.connect()
            conn.request(method, path, body=body or None, headers={"Content-Type": "application/json"})
            sent = True
            resp = conn.getresponse()
            data = resp.read()
            ctype = resp.getheader("Content-Type") or "application/json"
            self._add({"event": "upstream", "seq": seq, "ts": time.time(), "path": path, "status": resp.status,
                       "body": data.decode("utf-8", "replace")})
            conn.close()
            return resp.status, data, ctype
        except Exception as exc:  # noqa: BLE001 - 任何上游失敗都記錄並回 502，不重送
            self._add({"event": "upstream_error", "seq": seq, "ts": time.time(), "path": path, "sent": sent,
                       "error": type(exc).__name__})
            return 502, b'{"error":"proxy upstream failure"}', "application/json"

    # ---- 查詢 ----
    def mark(self) -> int:
        with self._lock:
            return len(self._records)

    def records_since(self, mark: int) -> list[dict[str, Any]]:
        with self._lock:
            return list(self._records[mark:])

    def count(self, path: str | None = None) -> dict[str, int]:
        with self._lock:
            recs = [r for r in self._records if path is None or r.get("path") == path]
        sent_err = sum(1 for r in recs if r["event"] == "upstream_error" and r["sent"])
        ok = sum(1 for r in recs if r["event"] == "upstream")
        return {
            "received": sum(1 for r in recs if r["event"] == "received"),
            "upstream_ok": ok,
            "upstream_error": sum(1 for r in recs if r["event"] == "upstream_error"),
            "sent": ok + sent_err,
        }
