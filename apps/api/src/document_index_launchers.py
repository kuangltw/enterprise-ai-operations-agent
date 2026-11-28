"""可信無網路 Parser 容器啟動器與 MinIO 受監督下載啟動器。

本模組實作 `SupervisedTaskHandle` 介面以對接
`document_index_broker.execute_supervised_index_job`：
- `MinioFetchHandle`：以 `spawn` 隔離子程序 + 固定大小 `RawArray` 執行單次、
  不重試的單租戶 MinIO `GetObject`，並在 `discard()` 時原地以 `0x00` 清零緩衝區。
- `DockerParserHandle`：於清除 `DOCKER_HOST` 與所有機密環境變數後，驗證本機
  Docker daemon 端點並以不可變 `sha256` 映像、嚴格硬化旗標（`--network=none`、
  `--read-only`、`--cap-drop=ALL`、`--security-opt=no-new-privileges:true`、
  `--pids-limit=32`、`--memory=256m`、`--memory-swap=256m`、`--cpus=1`、
  `--log-driver=none`、`-u 65534:65534`、`--init`、`-i`）啟動無網路容器，
  提供有界 pipe 排水與雙層（容器本體 + CLI 子程序）Fail-Closed 清理。
"""

from __future__ import annotations

import ctypes
import json
import math
import multiprocessing
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, Callable
from uuid import UUID, uuid4

from src.document_index_broker import BrokerLease, StagePermit, StageStartupExpired, validate_broker_lease
from src.document_index_worker import MAX_PDF_BYTES, StorageConfig

MAX_PARSER_STDOUT_BYTES = 12_000_000
MAX_PARSER_STDERR_BYTES = 65_536
_uncertain_fetches_lock = threading.Lock()
_uncertain_fetches: set[MinioFetchHandle] = set()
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
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not math.isfinite(timeout) or timeout < 0:
            raise ValueError("invalid wait timeout")
        if self._discarded or self._closed or self._process is None:
            return 1
        if self._process.exitcode is None:
            self._process.join(timeout)
        return self.poll()

    def kill_and_reap(self, timeout: float) -> bool:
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


def create_minio_fetch_launcher(
    config: StorageConfig,
    expected_tenant_id: UUID,
    *,
    mp_context: Any | None = None,
    target: Callable[..., None] = _download_child_secure,
) -> Callable[[BrokerLease, StagePermit, float], MinioFetchHandle]:
    """建立對接 `execute_supervised_index_job` 的單租戶 MinIO 下載啟動器。"""
    if not isinstance(config, StorageConfig):
        raise ValueError("invalid StorageConfig")
    if not isinstance(expected_tenant_id, UUID):
        raise ValueError("invalid expected_tenant_id")

    def _launch(lease: BrokerLease, _permit: StagePermit, _hard_deadline: float) -> MinioFetchHandle:
        return MinioFetchHandle(
            config=config,
            expected_tenant_id=expected_tenant_id,
            lease=lease,
            mp_context=mp_context,
            target=target,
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
    """無網路、只讀、零憑證的隔離 PDF Parser 容器控制柄。"""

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
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("parser cleanup deadline exceeded")
        return min(cap, remaining)

    def _remaining_containers(self, cid: str | None, deadline: float) -> list[str]:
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
        if not self._overflow_reaped:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            if not self.kill_and_reap(min(2.0, remaining)):
                raise RuntimeError("parser output overflow container failed to terminate")
            self._overflow_reaped = True
        return True

    def poll(self) -> int | None:
        if not self._cleaned_daemon and not self._discarded:
            return None
        return self._proc.poll() if not self._discarded else 1

    def _poll_until(self, deadline: float) -> int | None:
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
