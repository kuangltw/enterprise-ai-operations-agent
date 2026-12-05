"""M2-04-C 單一本機 Ollama 非串流 Adapter。

職責：以部署設定固定的本機端點、模型名稱、模型 digest 與 Ollama 版本呼叫 `/api/chat`，
並把所有失敗收斂成 `OllamaUnavailable`（API 對外一律 503，不附任何生成文字）。

設計理由與不變條件（詳見 docs/development/M2-04-C-DESIGN.md 第 4.2 節）：
- 端點、模型與預算只來自部署設定；請求無法覆寫。端點限本機主機名與 http。
- 雲端路由由服務端 `OLLAMA_NO_CLOUD=1` 關閉（部署前驗收項）；本模組另於推論前後核對
  `/api/tags` 的 digest 且拒絕任何 `remote_*` 欄位，作為縱深防禦。
- 一律 `truncate:false`、`shift:false`：固定版本實測未帶 `truncate` 時會靜默截斷輸入
  （可能截掉系統指示），帶 `false` 時超出 context 會回 400。輸出達上限（`done_reason=length`）視同失敗。
- 單調時鐘整體期限：版本、兩次模型清單與推論共用；每次阻塞 I/O 前把 socket timeout 設為剩餘時間。
- 推論結果不明時絕不重送。併發名額在 socket 確實關閉後才釋放；固定版本實測斷線即取消推論，
  因此「連線已關閉」可作為後端停止推論的界線（換版須重驗）。
- 不記錄 Prompt、模型輸出或 Ollama 錯誤本文；例外訊息為固定字串，不含端點或模型名稱。
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
import http.client
import ipaddress
import json
import math
import re
import socket
import threading
import time
from typing import Any
from urllib.parse import urlparse

from .settings import settings

ALLOWED_OLLAMA_HOSTS = frozenset({"localhost", "127.0.0.1", "::1", "ollama"})
MAX_TIMEOUT_SECONDS = 120.0
MAX_CONCURRENCY = 8
MIN_NUM_CTX = 4096
MAX_NUM_CTX = 131072
MAX_OUTPUT_TOKENS = 4096
MAX_RESPONSE_BYTES = 256 * 1024
_READ_CHUNK_BYTES = 16 * 1024
_DIGEST_RE = re.compile(r"^[0-9a-f]{64}$")
_VERSION_RE = re.compile(r"^[0-9]+(\.[0-9]+){1,3}([-+][0-9A-Za-z.]+)?$")
# 模型名稱只允許 Ollama 本機命名字元；拒絕看似雲端或 URL 的值（例如含 "://"）。
_MODEL_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,127}:[A-Za-z0-9._-]{1,64}$")


class OllamaUnavailable(RuntimeError):
    """Ollama 設定、連線、期限、輸出或模型核對失敗；呼叫端一律回 503 且不得重送。"""


@dataclass(frozen=True)
class OllamaConfig:
    """已驗證的 Ollama 部署設定（不可由請求覆寫）。"""

    host: str
    port: int
    model: str
    model_digest: str
    expected_version: str
    timeout_seconds: float
    max_concurrency: int
    num_ctx: int
    max_output_tokens: int


@dataclass(frozen=True)
class ChatResult:
    """非串流推論結果；`content` 為不可信模型輸出，僅供呼叫端依契約驗證。"""

    content: str
    prompt_eval_count: int
    eval_count: int


def _positive_int(value: object, *, low: int, high: int) -> int:
    if type(value) is not int or not (low <= value <= high):
        raise OllamaUnavailable("Ollama 設定無效")
    return value


def load_ollama_config() -> OllamaConfig:
    """讀取並驗證部署設定；任一缺漏或越界即 OllamaUnavailable（fail-closed）。"""
    raw_url = settings.ollama_base_url
    model = settings.ollama_model
    digest = settings.ollama_model_digest
    version = settings.ollama_expected_version
    if not raw_url or not model or not digest or not version:
        raise OllamaUnavailable("Ollama 設定無效")
    try:
        # urlparse 本身（例如未閉合的 IPv6 括號）與 .port 都可能拋 ValueError，一律轉為固定訊息。
        parsed = urlparse(raw_url.strip())
        port = parsed.port
        host = (parsed.hostname or "").lower()
    except ValueError:
        raise OllamaUnavailable("Ollama 設定無效") from None
    if (
        parsed.scheme != "http"
        or host not in ALLOWED_OLLAMA_HOSTS
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path not in ("", "/")
        or parsed.params
        or parsed.query
        or parsed.fragment
    ):
        raise OllamaUnavailable("Ollama 設定無效")
    if not _MODEL_NAME_RE.fullmatch(model) or model.endswith("-cloud") or ":cloud" in model:
        raise OllamaUnavailable("Ollama 設定無效")
    digest = digest.strip().lower()
    if digest.startswith("sha256:"):
        digest = digest[len("sha256:"):]
    if not _DIGEST_RE.fullmatch(digest) or not _VERSION_RE.fullmatch(version.strip()):
        raise OllamaUnavailable("Ollama 設定無效")
    timeout = settings.ollama_request_timeout_seconds
    if (
        not isinstance(timeout, (int, float))
        or isinstance(timeout, bool)
        or not math.isfinite(float(timeout))
        or not (0.0 < float(timeout) <= MAX_TIMEOUT_SECONDS)
    ):
        raise OllamaUnavailable("Ollama 設定無效")
    num_ctx = _positive_int(settings.ollama_num_ctx, low=MIN_NUM_CTX, high=MAX_NUM_CTX)
    max_output = _positive_int(settings.ollama_max_output_tokens, low=16, high=MAX_OUTPUT_TOKENS)
    if max_output >= num_ctx:
        raise OllamaUnavailable("Ollama 設定無效")
    return OllamaConfig(
        host=host,
        port=port or 11434,
        model=model,
        model_digest=digest,
        expected_version=version.strip(),
        timeout_seconds=float(timeout),
        max_concurrency=_positive_int(settings.ollama_max_concurrency, low=1, high=MAX_CONCURRENCY),
        num_ctx=num_ctx,
        max_output_tokens=max_output,
    )


_slot_lock = threading.Lock()
_slots: dict[int, threading.BoundedSemaphore] = {}


def _semaphore_for(limit: int) -> threading.BoundedSemaphore:
    with _slot_lock:
        sem = _slots.get(limit)
        if sem is None:
            sem = threading.BoundedSemaphore(limit)
            _slots[limit] = sem
        return sem


# 期限輪詢間隔。期限一律以單調時鐘判斷、以 time.sleep 分段等待：實測 WSL2（Python 3.14、glibc 2.39）
# 的 threading 計時等待（Timer、Event.wait、Thread.join(timeout)）會被 CLOCK_REALTIME 倒退拉長
# （約 1.5 秒），time.sleep 走 CLOCK_MONOTONIC 不受影響。正式主機的 NTP 校時也可能讓實際時鐘倒退。
_DEADLINE_POLL_SECONDS = 0.02


def _sleep_until(done: Callable[[], bool], end: float, clock: Callable[[], float] = time.monotonic) -> None:
    """在 `done()` 為真或單調時鐘到達 `end` 前，以短間隔 time.sleep 等待（不受實際時鐘倒退影響）。"""
    while not done():
        remaining = end - clock()
        if remaining <= 0:
            return
        time.sleep(min(remaining, _DEADLINE_POLL_SECONDS))


class _DeadlineWatchdog(threading.Thread):
    """到達整體期限時執行 `on_expire`（對 socket 執行 shutdown）；`cancel()` 返回後保證不再執行。

    不用 threading.Timer：其等待會被實際時鐘倒退拉長，期限因而延後（見 `_DEADLINE_POLL_SECONDS`）。

    Invariant（不變條件）：取消旗標與到期回呼由同一把鎖保護。
    - 取消先取得鎖：回呼永遠不會開始。
    - 到期先取得鎖：`cancel()` 等到回呼結束才返回。
    因此呼叫端在 `cancel()` 返回後關閉 socket 是安全的，不會出現「關閉後才 shutdown」而打到
    已被其他連線重用的 fd。前置條件：`on_expire` 必須短且不得呼叫 `cancel()` 或等待呼叫端的清理
    （否則會死結）；輪詢睡眠在鎖外進行，`cancel()` 最多只需等一次回呼執行。
    """

    def __init__(self, deadline: float, clock: Callable[[], float], on_expire: Callable[[], None]) -> None:
        super().__init__(daemon=True)
        self._deadline = deadline
        self._clock = clock
        self._on_expire = on_expire
        self._cancelled = False
        self._lock = threading.Lock()

    def cancel(self) -> None:
        """取消監看；返回時進行中的回呼已結束，且之後不會再開始。"""
        with self._lock:
            self._cancelled = True

    def run(self) -> None:
        while True:
            with self._lock:
                if self._cancelled:
                    return
                remaining = self._deadline - self._clock()
                if remaining <= 0:
                    self._cancelled = True
                    self._on_expire()
                    return
            time.sleep(min(remaining, _DEADLINE_POLL_SECONDS))


# 本機名稱固定對應 loopback，不經 DNS；只有 Compose 服務名需要解析。
_STATIC_ADDRESSES = {
    "localhost": (socket.AF_INET, "127.0.0.1"),
    "127.0.0.1": (socket.AF_INET, "127.0.0.1"),
    "::1": (socket.AF_INET6, "::1"),
}
# 同時進行中的背景解析上限（含呼叫端已逾時、仍卡在 getaddrinfo 的執行緒）。
# 不得小於模型併發上限：同一時間每個名額持有者最多一個進行中的解析，否則正常並行請求會被誤判為 503。
MAX_INFLIGHT_RESOLUTIONS = MAX_CONCURRENCY
_resolution_slots = threading.BoundedSemaphore(MAX_INFLIGHT_RESOLUTIONS)


def _is_local_address(address: str) -> bool:
    """位址為 loopback 或私網時回傳 True；無法解析的字串視為不符。

    排除未指定位址與 link-local（169.254/16、fe80::/10）：後者含雲端 metadata 端點，
    不應作為模型服務位址。
    """
    try:
        ip = ipaddress.ip_address(address.split("%", 1)[0])
    except ValueError:
        return False
    if ip.is_unspecified or ip.is_link_local:
        return False
    return ip.is_loopback or ip.is_private


def _resolve(host: str, port: int, timeout: float) -> list[tuple]:
    """在期限內取得連線位址，且背景解析工作總數有上限。

    - `localhost`／字面 loopback 位址直接回傳固定位址，不建立執行緒。
    - 其餘允許的主機（Compose 服務名 `ollama`）以背景執行緒呼叫 `getaddrinfo`（無法中斷），
      呼叫端以單調時鐘短間隔輪詢（`_sleep_until`）界定等待，不用 `join(timeout)`，避免被實際時鐘
      倒退拉長。解析名額由背景執行緒在 `getaddrinfo` 真正結束時（成功或失敗）才歸還，
      因此呼叫端逾時返回後，殘留工作仍占名額；名額用盡時立即失敗，不再建立新執行緒。
    """
    static = _STATIC_ADDRESSES.get(host)
    if static is not None:
        family, address = static
        sockaddr = (address, port) if family == socket.AF_INET else (address, port, 0, 0)
        return [(family, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", sockaddr)]
    if not _resolution_slots.acquire(timeout=0):
        raise OllamaUnavailable("Ollama 連線失敗或逾時")
    result: dict[str, Any] = {}

    def _run() -> None:
        try:
            result["addrs"] = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        except Exception:  # noqa: BLE001 - 只記錄是否失敗，不外傳內容
            result["error"] = True
        finally:
            _resolution_slots.release()

    try:
        worker = threading.Thread(target=_run, daemon=True)
        worker.start()
    except Exception:
        _resolution_slots.release()
        raise OllamaUnavailable("Ollama 連線失敗或逾時") from None
    # 不用 worker.join(timeout)：其等待會被實際時鐘倒退拉長；改以單調時鐘輪詢。
    _sleep_until(lambda: not worker.is_alive(), time.monotonic() + timeout)
    if worker.is_alive() or "addrs" not in result:
        raise OllamaUnavailable("Ollama 連線失敗或逾時")
    return result["addrs"]


class OllamaChatClient:
    """以固定設定呼叫本機 Ollama 的非串流 Chat 客戶端（無工具、無重送）。"""

    def __init__(
        self,
        config: OllamaConfig,
        *,
        clock: Callable[[], float] = time.monotonic,
        resolver: Callable[[str, int, float], list[tuple]] = _resolve,
    ) -> None:
        self.config = config
        self._clock = clock
        self._resolver = resolver

    @contextmanager
    def slot(self) -> Iterator[None]:
        """取得本行程模型呼叫名額；取不到立即 OllamaUnavailable（尚未放行任何內容）。

        名額涵蓋 R1 放行到推論連線關閉為止。`chat()` 在 finally 對 socket 執行 shutdown 並關閉
        回應與連線，因此離開本區塊時後端推論已因斷線取消或已完成（固定版本實測）。
        上限為每行程，部署須依 worker 數換算。
        """
        sem = _semaphore_for(self.config.max_concurrency)
        if not sem.acquire(timeout=0):
            raise OllamaUnavailable("Ollama 併發名額已滿")
        try:
            yield
        finally:
            sem.release()

    def deadline(self) -> float:
        """回傳以單調時鐘計算的整體截止時間。"""
        return self._clock() + self.config.timeout_seconds

    def _remaining(self, deadline: float) -> float:
        remaining = deadline - self._clock()
        if remaining <= 0:
            raise OllamaUnavailable("Ollama 整體期限已到")
        return remaining

    def _open_socket(self, deadline: float) -> socket.socket:
        """在整體期限內解析並逐一嘗試位址；每次嘗試前重算剩餘時間。

        解析結果只接受 loopback 或私網位址：主機名（Compose 服務名）若因 DNS search domain
        等設定解析到公網，授權 Chunk 會以明文送出，因此跳過非私網位址，全部不符即失敗。
        """
        addrs = self._resolver(self.config.host, self.config.port, self._remaining(deadline))
        for family, socktype, proto, _canon, sockaddr in addrs:
            if not _is_local_address(sockaddr[0]):
                continue
            sock: socket.socket | None = None
            try:
                sock = socket.socket(family, socktype, proto)
                sock.settimeout(self._remaining(deadline))
                sock.connect(sockaddr)
                return sock
            except OllamaUnavailable:
                if sock is not None:
                    sock.close()
                raise
            except OSError:
                # 含 socket 建立失敗（例如 EMFILE）；改試下一個位址，全部失敗才回固定錯誤。
                if sock is not None:
                    sock.close()
        raise OllamaUnavailable("Ollama 連線失敗或逾時")

    def _request(self, method: str, path: str, body: dict[str, Any] | None, deadline: float) -> Any:
        """單次 HTTP 請求；期限、狀態碼、大小或 JSON 任一不符即 OllamaUnavailable。不重送。

        資源與期限：
        - 解析與連線由 `_open_socket` 在期限內完成；之後啟動期限監看執行緒（`_DeadlineWatchdog`，單調時鐘），截止時對 socket 執行
          shutdown，使 `http.client` 內部任何多次 `recv` 立即失敗（單次 timeout 會累加）。
        - 本模組自行持有原始 socket。`Connection: close` 時 `http.client` 會把連線所有權轉給
          HTTPResponse，因此 finally 依序關閉回應、連線，再對原始 socket 執行 shutdown 與 close；
          不依賴垃圾回收。呼叫端在本函式返回後才可能釋放名額。
        """
        sock: socket.socket | None = None
        conn: http.client.HTTPConnection | None = None
        resp: http.client.HTTPResponse | None = None
        watchdog: _DeadlineWatchdog | None = None
        try:
            # 初始化也在同一個例外與清理邊界內：任何資源取得失敗都轉成固定錯誤並完整清理。
            sock = self._open_socket(deadline)
            conn = http.client.HTTPConnection(self.config.host, self.config.port)
            conn.sock = sock  # 已連線；http.client 不會再自行連線
            opened = sock

            def _expire() -> None:
                try:
                    opened.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

            watchdog = _DeadlineWatchdog(deadline, self._clock, _expire)
            watchdog.start()
            sock.settimeout(self._remaining(deadline))
            payload = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers = {"Connection": "close"}
            if payload is not None:
                headers["Content-Type"] = "application/json"
            conn.request(method, path, body=payload, headers=headers)
            resp = conn.getresponse()
            chunks: list[bytes] = []
            total = 0
            while True:
                self._remaining(deadline)
                part = resp.read(_READ_CHUNK_BYTES)
                if not part:
                    break
                total += len(part)
                if total > MAX_RESPONSE_BYTES:
                    raise OllamaUnavailable("Ollama 回應過大")
                chunks.append(part)
            self._remaining(deadline)
            if resp.status != 200:
                raise OllamaUnavailable("Ollama 回應狀態異常")
            try:
                return json.loads(b"".join(chunks).decode("utf-8"))
            except (UnicodeDecodeError, ValueError, RecursionError):
                raise OllamaUnavailable("Ollama 回應格式無效") from None
        except OllamaUnavailable:
            raise
        except Exception:
            # 例外內容可能含端點或回應片段，切斷鏈結只留固定訊息。
            raise OllamaUnavailable("Ollama 連線失敗或逾時") from None
        finally:
            # 必須先取消監看再關閉：cancel() 返回後保證不會再有 shutdown 打到已關閉（可能被重用）的 fd。
            if watchdog is not None:
                watchdog.cancel()
            for closer in (
                resp.close if resp is not None else None,
                conn.close if conn is not None else None,
                (lambda: sock.shutdown(socket.SHUT_RDWR)) if sock is not None else None,
                sock.close if sock is not None else None,
            ):
                if closer is None:
                    continue
                try:
                    closer()
                except OSError:
                    pass

    def _verify_version(self, deadline: float) -> None:
        data = self._request("GET", "/api/version", None, deadline)
        if not isinstance(data, dict) or data.get("version") != self.config.expected_version:
            raise OllamaUnavailable("Ollama 版本與部署設定不符")

    def _verify_model(self, deadline: float) -> None:
        data = self._request("GET", "/api/tags", None, deadline)
        models = data.get("models") if isinstance(data, dict) else None
        if not isinstance(models, list):
            raise OllamaUnavailable("Ollama 模型清單格式無效")
        matches = [m for m in models if isinstance(m, dict) and m.get("name") == self.config.model]
        if len(matches) != 1:
            raise OllamaUnavailable("Ollama 模型未就緒")
        entry = matches[0]
        if any(str(key).startswith("remote") for key in entry):
            raise OllamaUnavailable("Ollama 模型不是本機模型")
        digest = entry.get("digest")
        if type(digest) is not str or digest.lower().removeprefix("sha256:") != self.config.model_digest:
            raise OllamaUnavailable("Ollama 模型 digest 與部署設定不符")

    def preflight(self, deadline: float) -> None:
        """推論前核對 Ollama 版本與模型 digest／本機性。"""
        self._verify_version(deadline)
        self._verify_model(deadline)

    def chat(self, *, system: str, user: str, json_schema: dict[str, Any], deadline: float) -> ChatResult:
        """送出單次非串流推論並於回應後再次核對模型 digest。

        前置條件：呼叫端已持有 `slot()` 名額、已完成 R1 放行與 token 預算核算。
        失敗語意：任何錯誤 OllamaUnavailable；送出後的失敗屬結果不明，不得重送。
        """
        body = {
            "model": self.config.model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "stream": False,
            "think": False,
            "truncate": False,
            "shift": False,
            "format": json_schema,
            "options": {
                "temperature": 0,
                "seed": 0,
                "num_ctx": self.config.num_ctx,
                "num_predict": self.config.max_output_tokens,
            },
        }
        data = self._request("POST", "/api/chat", body, deadline)
        if not isinstance(data, dict) or data.get("done") is not True or data.get("done_reason") != "stop":
            raise OllamaUnavailable("Ollama 推論未正常結束")
        message = data.get("message")
        if not isinstance(message, dict) or message.get("role") != "assistant":
            raise OllamaUnavailable("Ollama 回應結構無效")
        if message.get("tool_calls"):
            raise OllamaUnavailable("Ollama 回應含工具呼叫")
        content = message.get("content")
        prompt_eval = data.get("prompt_eval_count")
        eval_count = data.get("eval_count")
        if type(content) is not str or type(prompt_eval) is not int or type(eval_count) is not int:
            raise OllamaUnavailable("Ollama 回應結構無效")
        if prompt_eval < 0 or eval_count < 0 or prompt_eval + eval_count > self.config.num_ctx:
            raise OllamaUnavailable("Ollama 回應計數異常")
        # 推論後再核對：期間模型被替換時丟棄答案。
        self._verify_model(deadline)
        return ChatResult(content=content, prompt_eval_count=prompt_eval, eval_count=eval_count)


def get_ollama_client() -> OllamaChatClient:
    """FastAPI 依賴：每次請求以目前設定建立客戶端；設定無效時延後到使用時才回 503。

    延後失敗可確保 401／403／422 等前置驗證優先於依賴檢查，與 Search 的嵌入模型一致。
    """
    try:
        return OllamaChatClient(load_ollama_config())
    except OllamaUnavailable:
        return _UnconfiguredOllamaClient()  # type: ignore[return-value]


class _UnconfiguredOllamaClient:
    """設定無效時的延遲失敗替身；任何使用都回 OllamaUnavailable。"""

    config = None

    @contextmanager
    def slot(self) -> Iterator[None]:
        raise OllamaUnavailable("Ollama 設定無效")
        yield  # pragma: no cover

    def deadline(self) -> float:
        raise OllamaUnavailable("Ollama 設定無效")

    def preflight(self, deadline: float) -> None:
        raise OllamaUnavailable("Ollama 設定無效")

    def chat(self, **_: Any) -> ChatResult:
        raise OllamaUnavailable("Ollama 設定無效")
