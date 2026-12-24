"""E2E 用的 Ollama 替身：固定規則回覆，或把連線原樣轉送到真實 Ollama。

固定回覆只驗證畫面與流程，不代表模型品質；最終驗收必須設定 `M3_OLLAMA_UPSTREAM` 使用真實模型。
"""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import socket
import threading
import time


def reply(system: str, user: dict) -> dict:
    if "分類器" not in system:
        return {"explanation": f"共分析 {user['總計'].get('商品數', 0)} 項商品。"}
    question = user["question"]
    if "慢速" in question:
        time.sleep(8)  # 讓畫面測試有時間按下取消
    intent = next((name for word, name in (("下單", "unsupported"), ("補貨", "replenishment"), ("銷售", "sales_summary"),
                                           ("未到貨", "open_orders"), ("庫存", "stock_status")) if word in question), "knowledge")
    return {"intent": intent, "skus": [word for word in question.split() if word.startswith("SKU-")]}


class Handler(BaseHTTPRequestHandler):
    def _send(self, body: dict) -> None:
        data = json.dumps(body, ensure_ascii=False).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:
        if self.path == "/api/version":
            self._send({"version": os.environ["OLLAMA_EXPECTED_VERSION"]})
        else:
            self._send({"models": [{"name": os.environ["OLLAMA_MODEL"], "digest": os.environ["OLLAMA_MODEL_DIGEST"]}]})

    def do_POST(self) -> None:
        messages = json.loads(self.rfile.read(int(self.headers["Content-Length"])))["messages"]
        content = json.dumps(reply(messages[0]["content"], json.loads(messages[1]["content"])), ensure_ascii=False)
        self._send({"done": True, "done_reason": "stop", "message": {"role": "assistant", "content": content},
                    "prompt_eval_count": 1, "eval_count": 1})

    def log_message(self, *_) -> None:
        pass


def forward(upstream: str) -> None:
    host, port = upstream.rsplit(":", 1)

    def copy(source: socket.socket, target: socket.socket) -> None:
        try:
            while data := source.recv(65536):
                if "慢速".encode() in data:
                    time.sleep(8)  # 真實模型太快，延後送出才來得及測試取消；仍由真實模型回答
                target.sendall(data)
        except OSError:
            pass
        finally:
            for item in (source, target):
                try:
                    item.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

    with socket.create_server(("0.0.0.0", 11434)) as server:
        while True:
            client, _ = server.accept()
            try:
                remote = socket.create_connection((host, int(port)), 5)
                remote.settimeout(None)
                # 只綁本機的 Ollama 會以 403 拒絕不認得的主機名稱。用戶端每個連線只送一個請求，標頭在第一段資料內。
                client.settimeout(5)
                remote.sendall(client.recv(65536).replace(b"Host: ollama:11434\r\n", b"Host: localhost:11434\r\n", 1))
                client.settimeout(None)
            except OSError:
                client.close()
                continue
            for pair in ((client, remote), (remote, client)):
                threading.Thread(target=copy, args=pair, daemon=True).start()


if __name__ == "__main__":
    if os.environ.get("M3_OLLAMA_UPSTREAM"):
        forward(os.environ["M3_OLLAMA_UPSTREAM"])
    else:
        ThreadingHTTPServer(("0.0.0.0", 11434), Handler).serve_forever()
