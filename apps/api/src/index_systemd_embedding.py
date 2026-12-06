"""Linux systemd 隔離 Embedding 執行器。

對齊 M2-02 `index_systemd_parser.py` 與 `docs/development/M2-03-EMBEDDING-RUNNER.md` 安全契約：
1. 啟動前先以獨占目錄鎖 (`worker.lock`) 與 `embedding.pending` + `fsync` 落盤持久 fence；若 `mark()` 發現既有標記則立即失敗，絕不誤清。
2. 預載 (`PREPARED`) 與授權計算 (`ARM -> READY -> release_texts_hook -> embed`) 期限分離；`permit_hook` 可回傳受 DB `stage_permit` 與 `lease` 夾限的 `CLOCK_MONOTONIC` 硬截止。
3. 僅在確認 unit 已進入非作用態、InvocationID 吻合、且 cgroup `cgroup.events` 明確回報 `populated 0` 後才清除 `embedding.pending`；任何未確認回收（含啟動前失聯或管理面超時）均保留封鎖並拋出 `EmbeddingCleanupUnconfirmed(unit_name=unit)`。
"""

from contextlib import contextmanager
from dataclasses import dataclass
import fcntl
import json
import math
import os
from pathlib import Path
import re
import secrets
import select
import socket
import stat
import struct
import subprocess
import sys
import time
from typing import Any, Callable, Iterator, Sequence
from uuid import UUID, uuid4

from .document_index_broker import StageStartupExpired
from .document_index_worker import UnsafeWorkerConfiguration
from .embedding_provider import HybridEmbedding, SparseVector, validate_sparse_vector
from .index_parser_watchdog import ClockIdentity, read_clock_identity
from .vector_embedding_runner import (
    MAX_BATCH_CHUNKS,
    encode_normalized_vectors,
    validate_embedding_inputs,
)
from .vector_manifest import encode_sparse_vector


_LAUNCHER = "/usr/local/libexec/eaia-vector-embedding-systemd"
_ROOTFS = "/usr/local/lib/eaia-vector-embedding/rootfs"
_STATE = Path("/var/lib/eaia-embedding-worker")
_UNIT_PREFIX = "eaia-vector-embedding-"
_ENV = {"PATH": "/usr/bin:/bin", "LC_ALL": "C", "SYSTEMD_COLORS": "0"}
_PENDING = "embedding.pending"
_PREPARED_RE = re.compile(rb"P([0-9a-f]{32})\n")
_MAX_REQUEST_BYTES = 1_500_000
_MAX_RESPONSE_BYTES = 8_000_000
_PROPERTIES = (
    "ActiveState",
    "InvocationID",
    "Job",
    "ControlGroup",
    "ActiveEnterTimestampMonotonic",
    "RuntimeMaxUSec",
    "RootDirectory",
    "ExecMainCode",
    "ExecMainStatus",
    "Result",
)


class EmbeddingCleanupUnconfirmed(RuntimeError):
    """systemd unit 或 cgroup 回收未獲確認；持久 fence 必須保留並阻擋後續領用。"""

    def __init__(self, message: str, *, unit_name: str = "") -> None:
        super().__init__(message)
        self.unit_name = unit_name


@dataclass(frozen=True)
class SystemdEmbeddingDeployment:
    """Embedding systemd 執行器部署設定；正式環境強制使用 `mode='system'`，rootless 測試模式須顯式設定 `allow_user_mode_for_tests=True`。"""

    mode: str = "system"
    allow_user_mode_for_tests: bool = False
    state_dir: Path = _STATE
    launcher_path: str = _LAUNCHER
    rootfs_path: str = _ROOTFS
    model_dir: str = "/opt/models/bge-m3"
    manifest_path: str = "/opt/models/bge-m3.manifest.json"
    guard_so: str = "/opt/libindex_parser_guard.so"
    python_bin: str = sys.executable
    api_root: Path = Path(__file__).resolve().parents[1]
    startup_timeout_seconds: float = 45.0
    memory_max: str = "8G"
    cpu_quota: str = "100%"
    tasks_max: int = 32

    def __post_init__(self) -> None:
        if self.mode not in {"system", "user"}:
            raise UnsafeWorkerConfiguration("deployment mode must be 'system' or 'user'")
        if not 0 < self.startup_timeout_seconds <= 120:
            raise UnsafeWorkerConfiguration("startup_timeout_seconds must be in (0, 120]")
        if self.mode == "user":
            if not self.allow_user_mode_for_tests:
                raise UnsafeWorkerConfiguration("systemd user mode requires explicit allow_user_mode_for_tests=True")
        else:
            if (
                self.state_dir != _STATE
                or self.launcher_path != _LAUNCHER
                or self.rootfs_path != _ROOTFS
                or self.model_dir != "/opt/models/bge-m3"
                or self.manifest_path != "/opt/models/bge-m3.manifest.json"
                or self.guard_so != "/opt/libindex_parser_guard.so"
            ):
                raise UnsafeWorkerConfiguration("system deployment paths must not be overridden")

    def resolved_host_manifest_path(self) -> Path:
        """回傳宿主機端安全檢查用 manifest 路徑（system 模式限定位於 rootfs 內且不允許 symlink）。"""
        if self.mode == "system":
            rootfs = Path(self.rootfs_path).resolve(strict=True)
            candidate = rootfs / self.manifest_path.lstrip("/")
            if candidate.is_symlink():
                raise UnsafeWorkerConfiguration("system manifest must not be a symlink")
            resolved = candidate.resolve(strict=True)
            if not resolved.is_relative_to(rootfs):
                raise UnsafeWorkerConfiguration("system manifest escapes rootfs")
            return resolved
        return Path(self.manifest_path)


class _ExecutionFence:
    """單一部署的持久啟動紀錄。持鎖且確認原請求已徹底回收才可清除。"""

    def __init__(self, directory_fd: int) -> None:
        self.directory_fd = directory_fd

    def mark(self, unit: str, boot_id: str, job_id: UUID | str) -> None:
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
        fd = os.open(_PENDING, flags, 0o600, dir_fd=self.directory_fd)
        with os.fdopen(fd, "wb") as marker:
            marker.write(f"{boot_id}\n{unit}\n{job_id}\n".encode("ascii"))
            marker.flush()
            os.fsync(marker.fileno())
        os.fsync(self.directory_fd)

    def clear(self) -> None:
        os.unlink(_PENDING, dir_fd=self.directory_fd)
        os.fsync(self.directory_fd)


def _systemctl_scope(mode: str) -> str:
    return "--system" if mode == "system" else "--user"


def _manager_env(mode: str) -> dict[str, str]:
    if mode == "system":
        return dict(_ENV)
    env = dict(_ENV)
    for key in ("XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS"):
        if key in os.environ:
            env[key] = os.environ[key]
    return env


def _manager_state(unit: str, timeout: float, *, mode: str) -> dict[str, str]:
    if timeout <= 0:
        raise TimeoutError("embedding observation deadline exceeded")
    result = subprocess.run(
        [
            "/usr/bin/systemctl",
            _systemctl_scope(mode),
            "show",
            "--no-pager",
            "--all",
            "--property=" + ",".join(_PROPERTIES),
            unit,
        ],
        env=_manager_env(mode),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        timeout=timeout,
        check=True,
    )
    values: dict[str, str] = {}
    for line in result.stdout.decode("utf-8", "strict").splitlines():
        key, sep, value = line.partition("=")
        if sep:
            values[key] = value
    if set(values.keys()) != set(_PROPERTIES):
        raise UnsafeWorkerConfiguration("incomplete systemd manager property set")
    return values


def _cgroup_empty(cgroup: str) -> bool:
    if not cgroup.startswith("/") or ".." in Path(cgroup).parts:
        return False
    if not Path("/sys/fs/cgroup/cgroup.controllers").is_file():
        return False
    cgroup_dir = Path("/sys/fs/cgroup") / cgroup.lstrip("/")
    events_path = cgroup_dir / "cgroup.events"
    procs_path = cgroup_dir / "cgroup.procs"
    try:
        events = events_path.read_text(encoding="ascii")
    except FileNotFoundError:
        return not cgroup_dir.exists()
    except OSError:
        return False
    if "populated 0" not in events.splitlines():
        return False
    try:
        return procs_path.read_text(encoding="ascii").strip() == ""
    except FileNotFoundError:
        return True
    except OSError:
        return False


def _write_exact(sock: socket.socket, data: bytes, deadline: float) -> None:
    view = memoryview(data)
    sent = 0
    while sent < len(view):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("embedding channel write deadline exceeded")
        _, writable, _ = select.select([], [sock], [], remaining)
        if not writable:
            raise TimeoutError("embedding channel write deadline exceeded")
        sent += sock.send(view[sent:])


def _read_exact(sock: socket.socket, size: int, deadline: float) -> bytes:
    buf = bytearray()
    while len(buf) < size:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("embedding channel read deadline exceeded")
        readable, _, _ = select.select([sock], [], [], remaining)
        if not readable:
            raise TimeoutError("embedding channel read deadline exceeded")
        chunk = sock.recv(size - len(buf))
        if not chunk:
            raise EOFError("unexpected EOF on embedding channel")
        buf.extend(chunk)
    return bytes(buf)


def _read_line(sock: socket.socket, max_len: int, deadline: float) -> bytes:
    buf = bytearray()
    while len(buf) < max_len:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("embedding control line deadline exceeded")
        readable, _, _ = select.select([sock], [], [], remaining)
        if not readable:
            raise TimeoutError("embedding control line deadline exceeded")
        chunk = sock.recv(1)
        if not chunk:
            raise EOFError("unexpected EOF reading embedding control line")
        buf.extend(chunk)
        if chunk == b"\n":
            return bytes(buf)
    raise ValueError("embedding control line exceeded max length")


def _parse_runtime_usec(raw: str) -> int:
    text = raw.strip()
    if text == "infinity" or not text:
        return 0
    if text.isdigit():
        return int(text)
    total = 0
    units = {"min": 60_000_000, "s": 1_000_000, "ms": 1_000, "us": 1}
    pos = 0
    for match in re.finditer(r"\s*([0-9]+(?:\.[0-9]+)?)(min|s|ms|us)", text):
        if match.start() != pos:
            raise ValueError(f"unsupported RuntimeMaxUSec format: {raw!r}")
        total += int(float(match.group(1)) * units[match.group(2)])
        pos = match.end()
    if pos != len(text):
        raise ValueError(f"unsupported RuntimeMaxUSec format: {raw!r}")
    return total


class SystemdEmbeddingExecutor:
    """持有全域安全鎖並管理單一隔離 Embedding 子程序的生命週期。"""

    def __init__(self, fence: _ExecutionFence, clock: ClockIdentity, deployment: SystemdEmbeddingDeployment) -> None:
        self._fence = fence
        self._clock = clock
        self._deployment = deployment
        self._last_runtime_usec: int | None = None
        self.last_run_evidence: dict[str, Any] | None = None

    def _start_unit(self, instance: str, unit: str, runtime_seconds: int, worker_sock: socket.socket) -> subprocess.Popen[bytes]:
        if self._deployment.mode == "system":
            cmd = [
                "/usr/bin/sudo",
                "-n",
                "--",
                self._deployment.launcher_path,
                "start",
                instance,
                str(runtime_seconds),
                self._clock.boot_id,
                str(self._clock.namespace_inode),
            ]
            env = _ENV
        else:
            env = {
                **_manager_env("user"),
                "PYTHONPATH": str(self._deployment.api_root),
            }
            cmd = [
                "/usr/bin/systemd-run",
                "--user",
                "--wait",
                "--pipe",
                "--quiet",
                f"--unit={unit}",
                "--setenv=HF_HUB_OFFLINE=1",
                "--setenv=TRANSFORMERS_OFFLINE=1",
                "--setenv=TOKENIZERS_PARALLELISM=false",
                "--setenv=OMP_NUM_THREADS=1",
                "--setenv=OPENBLAS_NUM_THREADS=1",
                "--setenv=MKL_NUM_THREADS=1",
                f"--setenv=PYTHONPATH={self._deployment.api_root}",
                f"--property=RuntimeMaxSec={runtime_seconds}",
                "--property=KillMode=control-group",
                "--property=KillSignal=SIGKILL",
                "--property=TimeoutStopSec=5s",
                f"--property=MemoryMax={self._deployment.memory_max}",
                f"--property=CPUQuota={self._deployment.cpu_quota}",
                f"--property=TasksMax={self._deployment.tasks_max}",
                "--property=NoNewPrivileges=yes",
                "--property=LimitCORE=0",
                self._deployment.python_bin,
                "-m",
                "src.vector_embedding_sandbox",
                "--systemd-user",
                self._deployment.model_dir,
                self._deployment.manifest_path,
                self._clock.boot_id,
                str(self._clock.namespace_inode),
                self._deployment.guard_so,
            ]
        return subprocess.Popen(
            cmd,
            env=env,
            stdin=worker_sock,
            stdout=worker_sock,
            stderr=subprocess.DEVNULL,
            close_fds=True,
        )

    def _stop_unit(self, instance: str, unit: str, timeout: float = 10.0) -> None:
        env = _manager_env(self._deployment.mode)
        try:
            if self._deployment.mode == "system":
                subprocess.run(
                    ["/usr/bin/sudo", "-n", "--", self._deployment.launcher_path, "stop", instance],
                    env=env,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=timeout,
                    check=False,
                )
            else:
                subprocess.run(
                    ["/usr/bin/systemctl", "--user", "kill", "--signal=SIGKILL", "--kill-whom=all", unit],
                    env=env,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=timeout,
                    check=False,
                )
                subprocess.run(
                    ["/usr/bin/systemctl", "--user", "stop", unit],
                    env=env,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=timeout,
                    check=False,
                )
        except (OSError, subprocess.SubprocessError):
            pass

    def _check_empty(self, instance: str, cgroup: str, timeout: float = 5.0) -> bool:
        if not cgroup:
            return False
        try:
            if self._deployment.mode == "system":
                res = subprocess.run(
                    ["/usr/bin/sudo", "-n", "--", self._deployment.launcher_path, "check-empty", instance],
                    env=_ENV,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=timeout,
                    check=False,
                )
                return res.returncode == 0
            return _cgroup_empty(cgroup)
        except (OSError, subprocess.SubprocessError):
            return False

    def _verify_unit_active(self, unit: str, invocation: str, runtime_seconds: int, timeout: float) -> str:
        state = _manager_state(unit, timeout, mode=self._deployment.mode)
        if state["ActiveState"] != "active" or state["InvocationID"] != invocation:
            raise UnsafeWorkerConfiguration("systemd embedding unit identity mismatch")
        cgroup = state["ControlGroup"]
        if not cgroup.startswith("/") or ".." in Path(cgroup).parts or not cgroup.endswith(f"/{unit}"):
            raise UnsafeWorkerConfiguration("systemd embedding unit ControlGroup mismatch")
        if self._deployment.mode == "system" and cgroup != f"/system.slice/{unit}":
            raise UnsafeWorkerConfiguration("systemd embedding unit slice mismatch")
        if int(state["ActiveEnterTimestampMonotonic"] or "0") <= 0:
            raise UnsafeWorkerConfiguration("systemd embedding unit missing monotonic start timestamp")
        runtime_usec = _parse_runtime_usec(state["RuntimeMaxUSec"])
        if runtime_usec <= 0 or runtime_usec > runtime_seconds * 1_000_000:
            raise UnsafeWorkerConfiguration("systemd embedding RuntimeMaxUSec mismatch")
        if self._deployment.mode == "system" and state["RootDirectory"] != self._deployment.rootfs_path:
            raise UnsafeWorkerConfiguration("systemd embedding RootDirectory mismatch")
        self._last_runtime_usec = runtime_usec
        return cgroup

    def _reap(self, proc: subprocess.Popen[bytes], instance: str, unit: str, invocation: str, cgroup: str, timeout: float = 10.0) -> bool:
        deadline = time.monotonic() + timeout
        try:
            proc.wait(timeout=max(0.1, timeout))
        except (OSError, subprocess.SubprocessError):
            return False
        if not cgroup or not invocation:
            return False
        while time.monotonic() < deadline:
            try:
                state = _manager_state(unit, max(0.2, deadline - time.monotonic()), mode=self._deployment.mode)
            except Exception:
                # 任何管理面連線、逾時或輸出剖析異常 (含 ValueError) 一律 fail-closed，保留持久 fence
                return False
            if (
                state["ActiveState"] in {"inactive", "failed"}
                and not state["Job"]
                and state["InvocationID"] in {"", "0" * 32, invocation}
                and state["ControlGroup"] in {"", cgroup}
            ):
                if self._check_empty(instance, cgroup, timeout=max(0.5, deadline - time.monotonic())):
                    if self.last_run_evidence is not None and self.last_run_evidence.get("unit") == unit:
                        if self.last_run_evidence.get("exec_main_code") is None:
                            self.last_run_evidence["exec_main_code"] = state.get("ExecMainCode")
                            self.last_run_evidence["exec_main_status"] = state.get("ExecMainStatus")
                            self.last_run_evidence["result"] = state.get("Result")
                            self.last_run_evidence["active_state"] = state.get("ActiveState")
                    return True
            time.sleep(0.05)
        return False

    def _kill_and_reap(
        self,
        proc: subprocess.Popen[bytes] | None,
        instance: str,
        unit: str,
        invocation: str,
        cgroup: str,
    ) -> bool:
        # 先短暫等待與採樣，以區分「核心計時器 SIGKILL 先行終止」與「父程序逾時後的補救強殺」
        fallback_needed = True
        if proc is not None and invocation and cgroup:
            try:
                proc.wait(timeout=0.4)
            except (OSError, subprocess.SubprocessError):
                pass
            if proc.poll() is not None:
                try:
                    pre_state = _manager_state(unit, 1.0, mode=self._deployment.mode)
                    if (
                        pre_state["ActiveState"] in {"inactive", "failed"}
                        and not pre_state["Job"]
                        and pre_state["InvocationID"] == invocation
                        and pre_state["ExecMainCode"] == "2"
                        and pre_state["ExecMainStatus"] == "9"
                    ):
                        fallback_needed = False
                        if self.last_run_evidence is not None and self.last_run_evidence.get("unit") == unit:
                            self.last_run_evidence["parent_kill_fallback"] = False
                            self.last_run_evidence["exec_main_code"] = pre_state.get("ExecMainCode")
                            self.last_run_evidence["exec_main_status"] = pre_state.get("ExecMainStatus")
                            self.last_run_evidence["result"] = pre_state.get("Result")
                            self.last_run_evidence["active_state"] = pre_state.get("ActiveState")
                except Exception:
                    fallback_needed = True

        if fallback_needed:
            if self.last_run_evidence is not None and self.last_run_evidence.get("unit") == unit:
                self.last_run_evidence["parent_kill_fallback"] = True
            self._stop_unit(instance, unit)
            if proc is not None and proc.poll() is None:
                try:
                    proc.kill()
                except OSError:
                    pass
        if proc is None:
            return False
        return self._reap(proc, instance, unit, invocation, cgroup, timeout=10.0)

    def run_batch(
        self,
        *,
        job_id: UUID | str,
        model_spec_hash: str,
        dimensions: int,
        deadline: float,
        permit_hook: Callable[[str, str], float | None] | None = None,
        release_texts_hook: Callable[[], Sequence[str]],
        profile_version: str = "dense_v1",
        vocab_size: int | None = None,
    ) -> list[list[float]] | list[HybridEmbedding]:
        """執行單次隔離 Embedding 批次；預載完成 (`PREPARED`) 後才取得 DB permit 並將受夾限截止交予核心計時器，於 `READY` 後原子放行文字。"""
        now = time.monotonic()
        if deadline - now <= 0.5:
            raise StageStartupExpired("remaining deadline too short to start embedding unit")
        runtime_seconds = max(5, min(120, math.ceil(self._deployment.startup_timeout_seconds + (deadline - now) + 5)))
        instance = uuid4().hex
        unit = f"{_UNIT_PREFIX}{instance}.service"
        self._fence.mark(unit, self._clock.boot_id, job_id)

        parent_sock, worker_sock = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        proc: subprocess.Popen[bytes] | None = None
        invocation = ""
        cgroup = ""
        reaped = False
        self._last_runtime_usec = None
        self.last_run_evidence = {
            "unit": unit,
            "invocation": "",
            "cgroup": "",
            "effective_deadline": deadline,
            "armed_deadline_ns": None,
            "runtime_seconds": runtime_seconds,
            "runtime_usec": None,
            "parent_kill_fallback": None,
            "exec_main_code": None,
            "exec_main_status": None,
            "result": None,
            "active_state": None,
        }
        try:
            proc = self._start_unit(instance, unit, runtime_seconds, worker_sock)
            worker_sock.close()

            startup_deadline = min(deadline, time.monotonic() + self._deployment.startup_timeout_seconds)
            prepared_line = _read_line(parent_sock, 64, startup_deadline)
            match = _PREPARED_RE.fullmatch(prepared_line)
            if match is None:
                raise UnsafeWorkerConfiguration("invalid embedding PREPARED frame")
            invocation = match.group(1).decode("ascii")
            self.last_run_evidence["invocation"] = invocation

            cgroup = self._verify_unit_active(
                unit,
                invocation,
                runtime_seconds,
                timeout=startup_deadline - time.monotonic(),
            )
            self.last_run_evidence["cgroup"] = cgroup
            self.last_run_evidence["runtime_usec"] = self._last_runtime_usec

            effective_deadline = deadline
            if permit_hook is not None:
                hook_deadline = permit_hook(unit, invocation)
                if hook_deadline is not None:
                    effective_deadline = min(effective_deadline, hook_deadline)
            self.last_run_evidence["effective_deadline"] = effective_deadline

            if time.monotonic() >= effective_deadline - 0.5:
                raise StageStartupExpired("deadline expired before arming embedding guard")

            deadline_ns = math.floor(effective_deadline * 1_000_000_000)
            self.last_run_evidence["armed_deadline_ns"] = deadline_ns
            challenge = secrets.token_hex(16)
            _write_exact(parent_sock, f"A{deadline_ns}:{challenge}\n".encode("ascii"), effective_deadline)

            expected_ready = f"R{invocation}:{challenge}\n".encode("ascii")
            ready_line = _read_line(parent_sock, len(expected_ready) + 8, effective_deadline)
            if ready_line != expected_ready:
                raise UnsafeWorkerConfiguration("embedding READY challenge mismatch")

            if time.monotonic() >= effective_deadline - 0.2:
                raise StageStartupExpired("deadline expired before releasing chunk texts")

            # 嚴格於核心硬截止與 TSYNC seccomp 就緒後，才向 DB 讀取/放行 chunk 文字
            texts = list(release_texts_hook())
            clean = validate_embedding_inputs(texts)
            if len(clean) > MAX_BATCH_CHUNKS:
                raise ValueError("embedding batch exceeds MAX_BATCH_CHUNKS")
            req_bytes = json.dumps(
                {"model_spec_hash": model_spec_hash, "texts": clean},
                ensure_ascii=False,
                separators=(",", ":"),
            ).encode("utf-8")
            if len(req_bytes) > _MAX_REQUEST_BYTES:
                raise ValueError("embedding request exceeded _MAX_REQUEST_BYTES")

            _write_exact(parent_sock, struct.pack(">I", len(req_bytes)) + req_bytes, effective_deadline)
            len_raw = _read_exact(parent_sock, 4, effective_deadline)
            (resp_len,) = struct.unpack(">I", len_raw)
            if resp_len == 0 or resp_len > _MAX_RESPONSE_BYTES:
                raise ValueError("invalid embedding response length")
            resp_raw = _read_exact(parent_sock, resp_len, effective_deadline)
            resp = json.loads(resp_raw.decode("ascii", errors="strict"))
            if not isinstance(resp, dict) or "vectors" not in resp:
                raise ValueError("invalid embedding response payload")
            vectors = encode_normalized_vectors(
                resp["vectors"],
                expected_count=len(clean),
                dimensions=dimensions,
            )
            hybrid_results: list[HybridEmbedding] | None = None
            if profile_version == "hybrid_v1":
                if vocab_size is None or not isinstance(resp.get("sparse_vectors"), list) or len(resp["sparse_vectors"]) != len(clean):
                    raise ValueError("invalid hybrid sparse_vectors response payload")
                hybrid_results = []
                for dense_vec, sp_raw in zip(vectors, resp["sparse_vectors"], strict=True):
                    if not isinstance(sp_raw, dict) or set(sp_raw.keys()) != {"indices", "values"}:
                        raise ValueError("invalid sparse vector entry in embedding response")
                    sp_idx_raw = sp_raw["indices"]
                    sp_val_raw = sp_raw["values"]
                    if not isinstance(sp_idx_raw, list) or not isinstance(sp_val_raw, list):
                        raise ValueError("sparse indices and values must be lists")
                    sp_idx, sp_bytes = encode_sparse_vector(sp_idx_raw, sp_val_raw, vocab_size=vocab_size)
                    sp_vals = tuple(struct.unpack(f"<{len(sp_idx)}f", sp_bytes)) if sp_idx else ()
                    sp_obj = SparseVector(indices=sp_idx, values=sp_vals)
                    validate_sparse_vector(sp_obj, vocab_size=vocab_size)
                    hybrid_results.append(HybridEmbedding(dense=dense_vec, sparse=sp_obj))
            parent_sock.close()

            reaped = self._reap(proc, instance, unit, invocation, cgroup, timeout=10.0)
            if not reaped:
                raise TimeoutError("systemd embedding unit did not exit before reap timeout")
            self._fence.clear()
            if proc.returncode != 0:
                raise RuntimeError(f"systemd embedding sandbox exited with code {proc.returncode}")
            return hybrid_results if hybrid_results is not None else vectors
        except BaseException as exc:
            try:
                parent_sock.close()
            except OSError:
                pass
            try:
                worker_sock.close()
            except OSError:
                pass
            if not reaped:
                confirmed = self._kill_and_reap(proc, instance, unit, invocation, cgroup)
                if confirmed:
                    self._fence.clear()
                else:
                    raise EmbeddingCleanupUnconfirmed(
                        f"embedding cleanup unconfirmed after error: {exc}",
                        unit_name=unit,
                    ) from exc
            raise


@contextmanager
def systemd_embedding_launcher(deployment: SystemdEmbeddingDeployment | None = None) -> Iterator[SystemdEmbeddingExecutor]:
    """在領用前取得全域互斥鎖與持久 fence 檢查；若殘留 `embedding.pending` 則跨重啟阻擋執行。"""
    if sys.platform != "linux":
        raise UnsafeWorkerConfiguration("systemd embedding worker requires Linux")
    cfg = deployment or SystemdEmbeddingDeployment()
    flags = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    directory_fd = os.open(cfg.state_dir, flags)
    try:
        info = os.fstat(directory_fd)
        if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
            raise UnsafeWorkerConfiguration("unsafe embedding fence directory")
        lock_flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK
        lock_fd = os.open("worker.lock", lock_flags, dir_fd=directory_fd)
        try:
            lock_info = os.fstat(lock_fd)
            if (
                lock_info.st_uid != os.geteuid()
                or not stat.S_ISREG(lock_info.st_mode)
                or lock_info.st_nlink != 1
                or stat.S_IMODE(lock_info.st_mode) != 0o600
            ):
                raise UnsafeWorkerConfiguration("unsafe embedding fence lock")
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                os.stat(_PENDING, dir_fd=directory_fd, follow_symlinks=False)
            except FileNotFoundError:
                pass
            else:
                raise UnsafeWorkerConfiguration("previous embedding cleanup unconfirmed")
            fence = _ExecutionFence(directory_fd)
            clock = read_clock_identity()
            yield SystemdEmbeddingExecutor(fence, clock, cfg)
        finally:
            os.close(lock_fd)
    finally:
        os.close(directory_fd)
