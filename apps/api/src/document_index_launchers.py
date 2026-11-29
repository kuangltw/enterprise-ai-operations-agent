"""MinIO 受監督下載啟動器，以及供隔離回歸的 Docker Parser 啟動器。

本模組實作 `SupervisedTaskHandle` 介面以對接
`document_index_broker.execute_supervised_index_job`：
- 正式 MinIO 啟動器以 Linux 空環境子程序配合一次性私有通道，等待 Broker 重驗後
  才交付單租戶憑證和物件鍵。下載與父程序採同一原硬截止，輸出有界且回收後清零。
- `MinioFetchHandle` 保留給明確注入的相容測試，使用固定大小的共享緩衝區。
- `DockerParserHandle`：於清除 `DOCKER_HOST` 與所有機密環境變數後，驗證本機
  Docker daemon 端點並以不可變 `sha256` 映像、嚴格硬化旗標（`--network=none`、
  `--read-only`、`--cap-drop=ALL`、`--security-opt=no-new-privileges:true`、
  `--pids-limit=32`、`--memory=256m`、`--memory-swap=256m`、`--cpus=1`、
  `--log-driver=none`、`-u 65534:65534`、`--init`、`-i`）啟動無網路容器，
  提供有界 pipe 排水與雙層（容器本體 + CLI 子程序）Fail-Closed 清理。
"""

from __future__ import annotations

import ctypes
import importlib.util
import json
import math
import multiprocessing
import os
from pathlib import Path
import re
import secrets
import select
import socket
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, Callable
from uuid import UUID, uuid4

from src.document_index_broker import BrokerLease, StagePermit, StageStartupExpired, validate_broker_lease
from src.document_index_worker import MAX_PDF_BYTES, StorageConfig
from src.index_minio_child import MAX_ACTIVATION_BYTES

MAX_PARSER_STDOUT_BYTES = 12_000_000
MAX_PARSER_STDERR_BYTES = 65_536
_uncertain_fetches_lock = threading.Lock()
_uncertain_fetches: set[object] = set()
_ALLOWED_DOCKER_CONTEXTS = frozenset({"default", "desktop-linux"})
_ALLOWED_DOCKER_ENDPOINTS = frozenset({
    "unix:///var/run/docker.sock",
    "npipe:////./pipe/dockerDesktopLinuxEngine",
})
_IMMUTABLE_IMAGE_RE = re.compile(
    r"^(?:sha256:[0-9a-f]{64}|[A-Za-z0-9._:/-]+@sha256:[0-9a-f]{64})$"
)
_CID_RE = re.compile(r"^[0-9a-f]{64}$")
_CONTAINER_NAME_RE = re.compile(r"^pdf-parser-[0-9a-f]{32}$")
_SAFE_HOST_ENV_KEYS = (
    "PATH",
    "HOME",
    "USER",
    "LOGNAME",
    "LANG",
    "LC_ALL",
    "XDG_RUNTIME_DIR",
    "SYSTEMROOT",
    "COMSPEC",
    "TEMP",
    "TMP",
)


def _zero_buffer(buf: Any) -> None:
    """盡力原地以 0x00 清零共用或本地可變位元組緩衝區。"""
    if buf is None:
        return
    try:
        size = len(buf)
    except Exception:
        return
    if size <= 0:
        return
    try:
        ctypes.memset(ctypes.addressof(buf), 0, size)
        return
    except Exception:
        pass
    try:
        mv = memoryview(buf)
        if not mv.readonly:
            mv[:] = b"\x00" * size
            return
    except Exception:
        pass
    try:
        buf[:] = b"\x00" * size
    except Exception:
        pass


def _download_child_secure(config: StorageConfig, key: str, buffer: Any, count: Any, status: Any) -> None:
    """MinIO 下載子程序：單次 GET、不重試、不外洩例外細節，失敗即清零已寫入區段。"""
    response = None
    offset = 0
    try:
        import urllib3
        from minio import Minio

        http = urllib3.PoolManager(timeout=urllib3.Timeout(connect=5, read=5), retries=False)
        client = Minio(
            config.endpoint,
            access_key=config.access_key,
            secret_key=config.secret_key,
            secure=config.secure,
            region=config.region,
            http_client=http,
        )
        response = client.get_object(config.bucket, key)
        while True:
            block = response.read(min(65536, MAX_PDF_BYTES + 1 - offset))
            if not block:
                break
            if len(block) > MAX_PDF_BYTES - offset:
                status.value = 2
                _zero_buffer(memoryview(buffer)[:offset])
                sys.exit(1)
            buffer[offset : offset + len(block)] = block
            offset += len(block)
        count.value = offset
        status.value = 1
    except SystemExit:
        raise
    except Exception:
        status.value = 2
        count.value = 0
        if offset > 0:
            try:
                _zero_buffer(memoryview(buffer)[:offset])
            except Exception:
                pass
        sys.exit(1)
    finally:
        if response is not None:
            try:
                response.close()
            finally:
                response.release_conn()


class MinioFetchHandle:
    """對接 `SupervisedTaskHandle` 的單租戶 MinIO 受監督下載控制柄。"""

    def __init__(
        self,
        *,
        config: StorageConfig,
        expected_tenant_id: UUID,
        lease: BrokerLease,
        mp_context: Any | None = None,
        target: Callable[..., None] = _download_child_secure,
    ) -> None:
        if not isinstance(config, StorageConfig):
            raise ValueError("invalid StorageConfig")
        validate_broker_lease(lease, expected_tenant_id)
        with _uncertain_fetches_lock:
            if _uncertain_fetches:
                raise RuntimeError("download cleanup unconfirmed")
        self._ctx = mp_context if mp_context is not None else multiprocessing.get_context("spawn")
        self._buffer = self._ctx.RawArray("B", MAX_PDF_BYTES + 1)
        # 結果只由子程序寫入。父程序在子程序退出後才會讀取或清除，
        # 避免強制終止後等待由子程序持有的共享鎖。
        self._count = self._ctx.RawValue("i", 0)
        self._status = self._ctx.RawValue("i", 0)
        self._process = self._ctx.Process(
            target=target,
            args=(config, lease.storage_key, self._buffer, self._count, self._status),
        )
        self._discarded = False
        self._closed = False
        self._process.start()

    def poll(self) -> int | None:
        """回傳 None 表示尚未退出；0 僅代表退出碼、下載狀態與長度皆有效。"""
        if self._discarded or self._closed or self._process is None:
            return 1
        code = self._process.exitcode
        if code is None:
            return None
        if code != 0:
            return code
        # 即使子程序意外以 0 結束，若狀態或長度不合法仍合成非零失敗碼。
        if self._status.value != 1 or not 0 <= self._count.value <= MAX_PDF_BYTES:
            return 1
        return 0

    def wait(self, timeout: float) -> int | None:
        """最多等待 timeout 秒（可為 0）；沿用 poll 的退出碼與失敗語意。"""
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not math.isfinite(timeout) or timeout < 0:
            raise ValueError("invalid wait timeout")
        if self._discarded or self._closed or self._process is None:
            return 1
        if self._process.exitcode is None:
            self._process.join(timeout)
        return self.poll()

    def kill_and_reap(self, timeout: float) -> bool:
        """在有限等待時間內終止並確認子程序退出；False 表示清理未確認。"""
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("invalid reap timeout")
        if self._closed or self._process is None:
            return True
        if self._process.exitcode is not None:
            try:
                self._process.join(0)
            except Exception:
                return False
            return not self._process.is_alive()
        try:
            self._process.kill()
        except Exception:
            pass
        try:
            self._process.join(timeout)
        except Exception:
            return False
        return not self._process.is_alive()

    def read_result(self) -> bytes:
        """僅在子程序成功退出且狀態有效後複製資料；不得於 discard 後讀取。"""
        if self._discarded:
            raise ValueError("fetch handle already discarded")
        if self._process is None or self._process.exitcode != 0:
            raise ValueError("download process did not succeed")
        n = int(self._count.value)
        if self._status.value != 1 or not 0 <= n <= MAX_PDF_BYTES:
            raise ValueError("download failed or exceeded limit")
        return bytes(memoryview(self._buffer)[:n])

    def discard(self) -> None:
        """停止對外提供結果，並在已確認子程序退出後清除共享資料。"""
        if self._closed:
            return
        self._discarded = True
        proc = self._process
        confirmed_exit = False
        try:
            if proc is not None and proc.exitcode is not None:
                proc.join(0)
                confirmed_exit = not proc.is_alive()
        except Exception:
            pass
        if not confirmed_exit:
            self._retain_uncertain_fetch()
        _zero_buffer(self._buffer)
        if self._count is not None:
            self._count.value = 0
        if self._status is not None:
            self._status.value = 0
        try:
            proc.close()
        except Exception:
            pass
        else:
            self._buffer = None
            self._closed = True
            with _uncertain_fetches_lock:
                _uncertain_fetches.discard(self)
            return
        self._retain_uncertain_fetch()

    def _retain_uncertain_fetch(self) -> None:
        # 監督呼叫返回後也保留緩衝區所有權，防止共享配置被其他下載重用。
        with _uncertain_fetches_lock:
            _uncertain_fetches.add(self)
        raise RuntimeError("download cleanup unconfirmed")


class _GatedMinioFetch:
    """Linux 正式下載控制柄，啟動器交還控制權後才可傳送一次憑證。"""

    def __init__(self, config, key, deadline):
        if sys.platform != "linux":
            raise RuntimeError("gated MinIO download requires Linux")
        if not math.isfinite(deadline) or time.monotonic() >= deadline:
            raise StageStartupExpired("download startup deadline exceeded")
        spec = importlib.util.find_spec("minio")
        if spec is None or not spec.origin:
            raise RuntimeError("MinIO dependency unavailable")
        root = Path(spec.origin).resolve().parents[1]
        self._challenge = secrets.token_hex(16)
        self._deadline = deadline
        self._credentials = (config, key)
        self._ready = False
        self._sent = False
        self._discarded = False
        self._buffer = bytearray()
        self._overflow = False
        parent, child = socket.socketpair(type=socket.SOCK_SEQPACKET)
        self._channel = parent
        parent.setblocking(False)
        try:
            self._proc = subprocess.Popen(
                [sys.executable, "-I", "-B", str(Path(__file__).with_name("index_minio_child.py")),
                 str(child.fileno()), self._challenge, str(deadline), str(MAX_PDF_BYTES), str(root),
                 str(os.getpid())],
                pass_fds=(child.fileno(),), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL, env={}, close_fds=True,
            )
        except BaseException:
            parent.close()
            raise
        finally:
            child.close()
        self._reader = threading.Thread(target=self._read_output, daemon=True)
        try:
            self._reader.start()
        except BaseException:
            # 沒有送出憑證。關閉控制端讓子程序退出；子程序也有自身截止。
            self._channel.close()
            self._credentials = None
            try:
                self._proc.wait(timeout=1.0)
                self._proc.stdout.close()
            except (OSError, subprocess.SubprocessError):
                with _uncertain_fetches_lock:
                    _uncertain_fetches.add(self)
            raise

    def wait_ready(self, remaining: float) -> None:
        """等待子程序回傳相符的就緒識別；逾時或不符均拒絕。"""
        if remaining <= 0 or not select.select([self._channel], [], [], remaining)[0]:
            raise TimeoutError("download not ready before deadline")
        self._ready = self._channel.recv(64) == self._challenge.encode("ascii")
        if not self._ready:
            raise RuntimeError("download readiness rejected")

    def activate(self) -> None:
        """呼叫端須先重驗階段授權；本方法僅允許一次交付，失敗不重送。"""
        if time.monotonic() >= self._deadline:
            raise TimeoutError("download activation deadline exceeded")
        if not self._ready or self._sent or self._credentials is None:
            raise RuntimeError("download activation rejected")
        config, key = self._credentials
        self._credentials = None
        self._sent = True
        try:
            frame = json.dumps({
                "challenge": self._challenge, "key": key, "endpoint": config.endpoint,
                "bucket": config.bucket, "access_key": config.access_key, "secret_key": config.secret_key,
                "region": config.region, "secure": config.secure,
            }, separators=(",", ":")).encode()
            # 尚未 send 才能確定是無資料副作用的逾期；送出不明須維持拒絕。
            expired = time.monotonic() >= self._deadline
            if not expired and len(frame) <= MAX_ACTIVATION_BYTES and self._channel.send(frame) == len(frame):
                return
        except (OSError, ValueError):
            expired = False
        finally:
            self._channel.close()
        if expired:
            raise TimeoutError("download activation deadline exceeded")
        raise RuntimeError("download activation rejected")

    def _read_output(self) -> None:
        """由讀取執行緒收集有界輸出；超限或 I/O 失敗時拒絕結果。"""
        try:
            with self._proc.stdout as pipe:
                while block := pipe.read1(65536):
                    if len(self._buffer) + len(block) > MAX_PDF_BYTES:
                        self._overflow = True
                        return
                    self._buffer.extend(block)
        except OSError:
            self._overflow = True

    def poll(self) -> int | None:
        """子程序與讀取執行緒皆結束後才回傳結果；未交付或超限視為失敗。"""
        code = self._proc.poll()
        if code is None or self._reader.is_alive():
            return None
        return 1 if self._overflow or not self._sent or self._discarded else code

    def wait(self, timeout: float) -> int | None:
        """在同一等待預算內等候子程序及輸出讀取執行緒。"""
        deadline = time.monotonic() + timeout
        try:
            self._proc.wait(timeout)
        except subprocess.TimeoutExpired:
            return None
        self._reader.join(max(0.0, deadline - time.monotonic()))
        return self.poll()

    def kill_and_reap(self, timeout: float) -> bool:
        """撤除尚未交付的憑證並關閉控制通道；False 表示未確認完整退出。"""
        self._credentials = None
        self._channel.close()
        try:
            if self._proc.poll() is None:
                self._proc.kill()
            return self.wait(timeout) is not None
        except (OSError, subprocess.SubprocessError):
            return False

    def read_result(self) -> bytes:
        """僅在 poll 回傳 0 後複製輸出；呼叫端仍須驗證來源與內容。"""
        if self.poll() != 0:
            raise RuntimeError("download result unavailable")
        return bytes(self._buffer)

    def discard(self) -> None:
        """拒絕後續結果；確認程序與讀取者退出後才清除緩衝區。"""
        self._credentials = None
        self._channel.close()
        self._discarded = True
        if self._proc.poll() is None or self._reader.is_alive():
            with _uncertain_fetches_lock:
                _uncertain_fetches.add(self)
            raise RuntimeError("download cleanup unconfirmed")
        _zero_buffer(self._buffer)
        self._buffer.clear()
        with _uncertain_fetches_lock:
            _uncertain_fetches.discard(self)


def create_minio_fetch_launcher(
    config: StorageConfig,
    expected_tenant_id: UUID,
    *,
    mp_context: Any | None = None,
    target: Callable[..., None] | None = None,
) -> Callable[[BrokerLease, StagePermit, float], MinioFetchHandle | _GatedMinioFetch]:
    """建立單租戶下載啟動器。預設需 Linux 且使用持有 handle 後的授權閘門。"""
    if not isinstance(config, StorageConfig):
        raise ValueError("invalid StorageConfig")
    if not isinstance(expected_tenant_id, UUID):
        raise ValueError("invalid expected_tenant_id")

    def _launch(lease: BrokerLease, _permit: StagePermit, hard_deadline: float) -> MinioFetchHandle | _GatedMinioFetch:
        if mp_context is None and target is None:
            validate_broker_lease(lease, expected_tenant_id)
            with _uncertain_fetches_lock:
                if _uncertain_fetches:
                    raise RuntimeError("download cleanup unconfirmed")
            return _GatedMinioFetch(config, lease.storage_key, hard_deadline)
        return MinioFetchHandle(
            config=config,
            expected_tenant_id=expected_tenant_id,
            lease=lease,
            mp_context=mp_context,
            target=target or _download_child_secure,
        )

    return _launch


def _default_docker_context() -> str:
    return "desktop-linux" if sys.platform == "win32" else "default"


def _sanitized_docker_env() -> dict[str, str]:
    """僅保留最小安全 OS 變數，徹底移除 DOCKER_HOST 與所有憑證／資料庫變數。"""
    env: dict[str, str] = {}
    for key in _SAFE_HOST_ENV_KEYS:
        val = os.environ.get(key)
        if val is not None:
            env[key] = val
    return env


def validate_immutable_parser_image(image: str) -> str:
    """只允許不可變 `sha256:` 或 `repo@sha256:` 映像識別，拒絕可變 tag 與參數注入。"""
    if (
        not isinstance(image, str)
        or not image
        or image.startswith("-")
        or any(ch.isspace() or ord(ch) < 32 for ch in image)
        or _IMMUTABLE_IMAGE_RE.fullmatch(image) is None
    ):
        raise ValueError("parser image must be an immutable sha256 digest reference")
    return image


def verify_local_docker_engine(
    docker_context: str,
    *,
    run_fn: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    timeout: float = 10.0,
) -> str:
    """驗證指定本機 Docker context 端點，防止透過 DOCKER_HOST 劫持至遠端 daemon。"""
    if not isinstance(docker_context, str) or docker_context not in _ALLOWED_DOCKER_CONTEXTS:
        raise ValueError("unsupported docker context")
    if type(timeout) not in (int, float) or not 0 < timeout <= 10.0:
        raise ValueError("invalid Docker context timeout")
    res = run_fn(
        [
            "docker",
            "--context",
            docker_context,
            "context",
            "inspect",
            docker_context,
            "--format",
            "{{.Endpoints.docker.Host}}",
        ],
        check=True,
        capture_output=True,
        text=True,
        timeout=timeout,
        env=_sanitized_docker_env(),
    )
    endpoint = res.stdout.strip()
    if endpoint not in _ALLOWED_DOCKER_ENDPOINTS:
        raise RuntimeError("docker context endpoint is not an allowed local daemon")
    return endpoint


class DockerParserHandle:
    """供隔離回歸的無網路、唯讀、零憑證 PDF Parser 容器控制柄。"""

    def __init__(
        self,
        pdf_bytes: bytes,
        *,
        image: str,
        hard_deadline: float,
        docker_context: str | None = None,
        popen_fn: Callable[..., Any] = subprocess.Popen,
        run_fn: Callable[..., Any] = subprocess.run,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if (
            not isinstance(pdf_bytes, bytes)
            or not 5 <= len(pdf_bytes) <= MAX_PDF_BYTES
            or not pdf_bytes.startswith(b"%PDF-")
        ):
            raise ValueError("invalid PDF bytes for parser container")

        if (
            isinstance(hard_deadline, bool)
            or not isinstance(hard_deadline, (int, float))
            or not math.isfinite(hard_deadline)
        ):
            raise ValueError("invalid parser startup deadline")
        last_now = -math.inf

        def reject_expired_start() -> None:
            nonlocal last_now
            try:
                now = clock()
                if (
                    type(now) in (int, float) and math.isfinite(now)
                    and last_now <= now < hard_deadline
                ):
                    last_now = now
                    return
            except Exception:
                pass
            raise StageStartupExpired("parser startup deadline exceeded")

        reject_expired_start()
        validated_image = validate_immutable_parser_image(image)
        ctx = docker_context if docker_context is not None else _default_docker_context()
        preflight_timed_out = False
        try:
            verify_local_docker_engine(
                ctx, run_fn=run_fn, timeout=min(10.0, hard_deadline - last_now),
            )
        except subprocess.TimeoutExpired:
            # 這裡只有唯讀查核，尚未建立任何 Parser 資源。
            preflight_timed_out = True
        if preflight_timed_out:
            raise StageStartupExpired("parser startup deadline exceeded")
        reject_expired_start()

        self._docker_context = ctx
        self._run_fn = run_fn
        self._container_name = f"pdf-parser-{uuid4().hex}"
        if _CONTAINER_NAME_RE.fullmatch(self._container_name) is None:
            raise ValueError("invalid container name")

        # 清理狀態未知時保留識別資訊，不能交由 GC 自動刪除。
        self._tmp_dir = tempfile.TemporaryDirectory(prefix="pdf-parser-cid-", delete=False)
        try:
            os.chmod(self._tmp_dir.name, 0o700)
        except OSError:
            pass
        self._cid_path = Path(self._tmp_dir.name) / "container.cid"
        if self._cid_path.exists():
            self._tmp_dir.cleanup()
            raise RuntimeError("cidfile path unexpectedly exists")

        # 即使 Docker 尚未寫入 cidfile，仍能辨識應查核的容器與 daemon。
        owner_path = Path(self._tmp_dir.name) / "owner.json"
        try:
            fd = os.open(owner_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as owner:
                json.dump({"schema_version": 1, "container_name": self._container_name, "docker_context": ctx}, owner)
                owner.flush()
                os.fsync(owner.fileno())
        except Exception:
            self._tmp_dir.cleanup()
            raise RuntimeError("parser identity preparation failed") from None

        self._cmd = [
            "docker",
            "--context",
            ctx,
            "run",
            "--rm",
            "--init",
            "--pull=never",
            "--log-driver=none",
            "--name",
            self._container_name,
            "--cidfile",
            str(self._cid_path),
            "--network=none",
            "--read-only",
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges:true",
            "--pids-limit=32",
            "--memory=256m",
            "--memory-swap=256m",
            "--cpus=1",
            "--tmpfs=/tmp:rw,noexec,nosuid,nodev,size=16m",
            "-u",
            "65534:65534",
            "-i",
            validated_image,
        ]

        self._stop_event = threading.Event()
        self._startup_input_rejected = threading.Event()
        self._overflow = threading.Event()
        self._buf_lock = threading.Lock()
        self._stdout_buf = bytearray()
        self._stderr_buf = bytearray()
        self._discarded = False
        self._cleaned_daemon = False
        self._overflow_reaped = False
        self._reap_attempted = False
        self._reap_succeeded = False
        self._pdf_ref: bytes | None = pdf_bytes

        # 查核與身分檔同步都可能耗時。在還沒有送出建立請求時可安全拒絕。
        try:
            reject_expired_start()
        except StageStartupExpired:
            self._pdf_ref = None
            self._tmp_dir.cleanup()
            raise
        try:
            self._proc = popen_fn(
                self._cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=_sanitized_docker_env(),
                close_fds=True,
            )
        except Exception:
            self._pdf_ref = None
            # 啟動結果不明時保留識別檔，避免失去後續查核依據。
            raise

        self._stdin_thread = threading.Thread(
            target=self._feed_stdin, args=(reject_expired_start,), name="pdf-parser-stdin", daemon=True
        )
        self._stdout_thread = threading.Thread(
            target=self._read_stream,
            args=(self._proc.stdout, self._stdout_buf, MAX_PARSER_STDOUT_BYTES),
            name="pdf-parser-stdout",
            daemon=True,
        )
        self._stderr_thread = threading.Thread(
            target=self._read_stream,
            args=(self._proc.stderr, self._stderr_buf, MAX_PARSER_STDERR_BYTES),
            name="pdf-parser-stderr",
            daemon=True,
        )
        self._stdin_thread.start()
        self._stdout_thread.start()
        self._stderr_thread.start()

    def _feed_stdin(self, check_startup_deadline: Callable[[], None]) -> None:
        """由單一執行緒取得 PDF 參照，輸入前查核啟動截止並負責關閉 stdin。"""
        # 啟動前查核不等同於整段 I/O 的硬截止保證。
        stdin = self._proc.stdin
        data = self._pdf_ref
        self._pdf_ref = None
        try:
            if stdin is None or data is None:
                return
            # Popen 或執行緒排程可能已跨截止。關閉空白 stdin，保留 handle 供 Watchdog 回收。
            try:
                check_startup_deadline()
            except StageStartupExpired:
                self._startup_input_rejected.set()
                return
            view = memoryview(data)
            offset = 0
            total = len(view)
            while offset < total and not self._stop_event.is_set():
                chunk = view[offset : offset + 65536]
                stdin.write(chunk)
                offset += len(chunk)
            stdin.flush()
        except OSError:
            pass
        finally:
            data = None
            if stdin is not None:
                try:
                    stdin.close()
                except OSError:
                    pass

    def _read_stream(self, stream: Any, target_buf: bytearray, limit: int) -> None:
        """獨立排水避免 pipe 阻塞；在鎖內限制累積輸出並拒絕已丟棄的結果。"""
        if stream is None:
            return
        read_fn = getattr(stream, "read1", stream.read)
        try:
            while not self._stop_event.is_set():
                chunk = read_fn(65536)
                if not chunk:
                    break
                with self._buf_lock:
                    if self._discarded:
                        break
                    if len(target_buf) + len(chunk) > limit:
                        self._overflow.set()
                        _zero_buffer(target_buf)
                        target_buf.clear()
                        break
                    target_buf.extend(chunk)
        except OSError:
            pass
        finally:
            try:
                stream.close()
            except OSError:
                pass

    def _read_cid(self) -> str | None:
        """讀取並驗證容器識別；None 可能表示尚未寫入或讀取失敗。"""
        try:
            if self._cid_path.is_file():
                raw = self._cid_path.read_text(encoding="ascii", errors="ignore").strip()
                if _CID_RE.fullmatch(raw):
                    return raw
        except OSError:
            pass
        return None

    @staticmethod
    def _remaining_budget(deadline: float, cap: float) -> float:
        """從共同單調時鐘截止扣除已用時間，避免各步驟重新取得完整預算。"""
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("parser cleanup deadline exceeded")
        return min(cap, remaining)

    def _remaining_containers(self, cid: str | None, deadline: float) -> list[str]:
        """依預留名稱及可用的容器 ID 查詢；查詢失敗須由上層視為未知。"""
        found: list[str] = []
        filters = [f"name=^/{self._container_name}$"]
        if cid is not None:
            filters.append(f"id={cid}")
        env = _sanitized_docker_env()
        for f_expr in filters:
            res = self._run_fn(
                ["docker", "--context", self._docker_context, "ps", "-aq", "--filter", f_expr],
                capture_output=True,
                text=True,
                timeout=self._remaining_budget(deadline, 5.0),
                check=True,
                env=env,
            )
            for line in res.stdout.splitlines():
                val = line.strip()
                if val:
                    found.append(val)
        return found

    def _ensure_post_exit_clean(self, deadline: float) -> None:
        """查核及移除已知容器；只有查詢成功且無殘留才標記清理完成。"""
        # 本次查詢不證明尚未完成的建立請求日後不會產生資源。
        if self._cleaned_daemon:
            return
        cid = self._read_cid()
        env = _sanitized_docker_env()
        try:
            if self._remaining_containers(cid, deadline):
                target = cid if cid is not None else self._container_name
                result = self._run_fn(
                    ["docker", "--context", self._docker_context, "rm", "-f", target],
                    capture_output=True,
                    text=True,
                    timeout=self._remaining_budget(deadline, 5.0),
                    check=True,
                    env=env,
                )
                if result.returncode != 0:
                    raise RuntimeError("parser cleanup unconfirmed")
            if self._remaining_containers(cid, deadline):
                raise RuntimeError("parser cleanup unconfirmed")
        except Exception:
            raise RuntimeError("parser cleanup unconfirmed") from None
        self._cleaned_daemon = True

    @property
    def failure_reason(self) -> str | None:
        """將已辨識的失敗轉為固定分類；None 表示沒有對應分類。"""
        if self._startup_input_rejected.is_set():
            return "transient"
        if self._overflow.is_set():
            return "limit"
        with self._buf_lock:
            err = bytes(self._stderr_buf)
        if self._proc.poll() == 1 and err == b"invalid_or_unsupported_pdf\n":
            return "invalid_pdf"
        return None

    def _reap_overflow_or_fail_closed(self, deadline: float) -> bool:
        """輸出超限時先回收；未能確認終止即拒絕，不交付部分結果。"""
        if not self._overflow_reaped:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            if not self.kill_and_reap(min(2.0, remaining)):
                raise RuntimeError("parser output overflow container failed to terminate")
            self._overflow_reaped = True
        return True

    def poll(self) -> int | None:
        """即使 CLI 已退出，尚未丟棄且清理未確認時仍回傳 None。"""
        if not self._cleaned_daemon and not self._discarded:
            return None
        return self._proc.poll() if not self._discarded else 1

    def _poll_until(self, deadline: float) -> int | None:
        """確認 CLI 與所有管線執行緒結束，再於截止內核對容器狀態。"""
        if self._discarded:
            return 1
        if self._overflow.is_set():
            return 1 if self._reap_overflow_or_fail_closed(deadline) else None
        rc = self._proc.poll()
        if rc is None:
            return None
        if any(th.is_alive() for th in (self._stdin_thread, self._stdout_thread, self._stderr_thread)):
            return None
        if not self._cleaned_daemon and time.monotonic() >= deadline:
            return None
        self._ensure_post_exit_clean(deadline)
        return 1 if self._startup_input_rejected.is_set() else rc

    def wait(self, timeout: float) -> int | None:
        """以同一等待預算處理 CLI、管線排水與回收確認。"""
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not math.isfinite(timeout) or timeout < 0:
            raise ValueError("invalid wait timeout")
        if self._discarded:
            return 1
        deadline = time.monotonic() + timeout
        # 超限後先回收；若先等待卡住的 CLI，可能每次都耗盡回收預算。
        if self._overflow.is_set():
            return 1 if self._reap_overflow_or_fail_closed(deadline) else None
        rc = self._proc.poll()
        if rc is None:
            try:
                rc = self._proc.wait(timeout=max(0.0, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                if self._overflow.is_set():
                    return 1 if self._reap_overflow_or_fail_closed(deadline) else None
                return None
        for th in (self._stdout_thread, self._stderr_thread, self._stdin_thread):
            rem = deadline - time.monotonic()
            if th.is_alive() and rem > 0:
                th.join(timeout=rem)
        return self._poll_until(deadline)

    def kill_and_reap(self, timeout: float) -> bool:
        """終止已知容器與 CLI、等待管線結束並查核容器是否仍存在。"""
        # 首次結果會保留供後續呼叫使用；未知結果不能當成成功。
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("invalid reap timeout")
        if self._reap_attempted:
            return self._reap_succeeded
        self._reap_attempted = True
        self._stop_event.set()
        deadline = time.monotonic() + timeout
        cid = self._read_cid()
        target = cid if cid is not None else self._container_name
        env = _sanitized_docker_env()
        docker_ok = True

        # 雙層強制終止：必須先向 Docker daemon 停掉並移除容器本體，再回收本地 CLI 程序。
        for subcmd in ("kill", "rm"):
            args = ["docker", "--context", self._docker_context, subcmd]
            if subcmd == "rm":
                args.append("-f")
            args.append(target)
            try:
                self._run_fn(
                    args,
                    capture_output=True,
                    text=True,
                    timeout=self._remaining_budget(deadline, 5.0),
                    check=False,
                    env=env,
                )
            except Exception:
                docker_ok = False

        if self._proc.poll() is None:
            try:
                self._proc.kill()
            except OSError:
                pass
        try:
            self._proc.wait(timeout=self._remaining_budget(deadline, timeout))
        except Exception:
            docker_ok = False

        for th in (self._stdin_thread, self._stdout_thread, self._stderr_thread):
            remaining = deadline - time.monotonic()
            if remaining > 0:
                th.join(timeout=min(remaining, 2.0))

        for pipe, th in zip(
            (self._proc.stdin, self._proc.stdout, self._proc.stderr),
            (self._stdin_thread, self._stdout_thread, self._stderr_thread),
        ):
            if pipe is not None and not th.is_alive():
                try:
                    pipe.close()
                except OSError:
                    pass

        try:
            if self._remaining_containers(cid, deadline):
                return False
        except Exception:
            return False

        success = (
            docker_ok
            and self._proc.poll() is not None
            and not self._stdin_thread.is_alive()
            and not self._stdout_thread.is_alive()
            and not self._stderr_thread.is_alive()
        )
        self._cleaned_daemon = success
        self._reap_succeeded = success
        return success

    def read_result(self) -> bytes:
        """僅在成功退出、管線結束且清理已確認時複製完整 stdout。"""
        if self._discarded:
            raise ValueError("parser handle already discarded")
        if self._startup_input_rejected.is_set():
            raise ValueError("parser startup input rejected")
        if self._overflow.is_set():
            raise ValueError("parser output limit exceeded")
        if self._proc.poll() != 0 or any(
            th.is_alive() for th in (self._stdin_thread, self._stdout_thread, self._stderr_thread)
        ):
            raise ValueError("parser container did not succeed")
        if not self._cleaned_daemon:
            raise RuntimeError("parser cleanup unconfirmed")
        with self._buf_lock:
            return bytes(self._stdout_buf)

    def discard(self) -> None:
        """禁止再取用輸出並清除本地緩衝區；清理未知時保留容器識別資料。"""
        if self._discarded:
            if not self._cleaned_daemon:
                raise RuntimeError("parser cleanup unconfirmed")
            return
        self._discarded = True
        self._stop_event.set()
        self._pdf_ref = None
        for pipe, th in zip(
            (self._proc.stdin, self._proc.stdout, self._proc.stderr),
            (self._stdin_thread, self._stdout_thread, self._stderr_thread),
        ):
            if pipe is not None and not th.is_alive():
                try:
                    pipe.close()
                except OSError:
                    pass
        with self._buf_lock:
            _zero_buffer(self._stdout_buf)
            self._stdout_buf.clear()
            _zero_buffer(self._stderr_buf)
            self._stderr_buf.clear()
        if not self._cleaned_daemon:
            raise RuntimeError("parser cleanup unconfirmed")
        try:
            self._tmp_dir.cleanup()
        except OSError:
            pass


def create_docker_parser_launcher(
    image: str,
    *,
    docker_context: str | None = None,
    popen_fn: Callable[..., Any] = subprocess.Popen,
    run_fn: Callable[..., Any] = subprocess.run,
    clock: Callable[[], float] = time.monotonic,
) -> Callable[[bytes, float], DockerParserHandle]:
    """建立無網路 Parser 啟動器。clock 須與 Broker 的單調時鐘位於同一時鐘域。"""
    validated_image = validate_immutable_parser_image(image)
    ctx = docker_context if docker_context is not None else _default_docker_context()
    verify_local_docker_engine(ctx, run_fn=run_fn)

    def _launch(pdf_bytes: bytes, hard_deadline: float) -> DockerParserHandle:
        return DockerParserHandle(
            pdf_bytes,
            image=validated_image,
            docker_context=ctx,
            popen_fn=popen_fn,
            run_fn=run_fn,
            hard_deadline=hard_deadline,
            clock=clock,
        )

    return _launch
