"""`MinioFetchHandle` 與 `DockerParserHandle` 純模擬單元測試（無須 Docker 或真實 MinIO）。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import gc
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
import time
import tempfile
import sys
import weakref
import unittest
from unittest.mock import patch
from uuid import uuid4

from src.document_index_broker import (
    StageStartupExpired,
    BrokerLease,
    StagePermit,
    WorkerAuthorizationError,
    WorkerInvalidPayloadError,
    WorkerStageProcessError,
    execute_supervised_index_job,
    run_with_stage_watchdog,
)
from src.document_index_launchers import (
    MAX_PARSER_STDERR_BYTES,
    MAX_PARSER_STDOUT_BYTES,
    DockerParserHandle,
    MinioFetchHandle,
    create_docker_parser_launcher,
    create_minio_fetch_launcher,
    validate_immutable_parser_image,
    verify_local_docker_engine,
)
from src.document_index_worker import MAX_PDF_BYTES, StorageConfig, UnsafeWorkerConfiguration, run_job


class _FakeValue:
    def __init__(self, _tc: str, value: int = 0) -> None:
        self.value = value


class _FakeProcess:
    def __init__(self, target, args) -> None:
        self._target = target
        self._args = args
        self.exitcode: int | None = None
        self.alive = False
        self.killed = False
        self.closed = False
        self.joined_with: list[float | None] = []

    def start(self) -> None:
        self.alive = True
        self._target(*self._args)

    def join(self, timeout: float | None = None) -> None:
        self.joined_with.append(timeout)

    def is_alive(self) -> bool:
        return self.alive

    def kill(self) -> None:
        self.killed = True

    def close(self) -> None:
        if self.alive:
            raise ValueError("cannot close a process while it is still running")
        self.closed = True


class _FakeMpContext:
    def __init__(self, process_cls=_FakeProcess) -> None:
        self.process_cls = process_cls
        self.last_buffer: bytearray | None = None
        self.last_process: _FakeProcess | None = None

    def RawArray(self, _tc: str, size: int) -> bytearray:
        self.last_buffer = bytearray(size)
        return self.last_buffer

    def RawValue(self, tc: str, value: int = 0) -> _FakeValue:
        return _FakeValue(tc, value)

    def Process(self, target, args) -> _FakeProcess:
        proc = self.process_cls(target=target, args=args)
        self.last_process = proc
        return proc


class _FakePipePopen:
    """模擬 Docker CLI subprocess.Popen（支援大流量 stdin 寫入與邊界排水）。"""

    def __init__(
        self,
        cmd,
        *,
        stdout_bytes: bytes = b'{"parser_version": "pypdf-7.1.0", "pages": ["ok"]}',
        stderr_bytes: bytes = b"",
        returncode: int = 0,
        delay_stdout: float = 0.0,
        never_exit: bool = False,
        cidfile_value: str | None = None,
        exit_before_stdout_done: bool = False,
    ) -> None:
        self.cmd = cmd
        self._stdout_bytes = stdout_bytes
        self._stderr_bytes = stderr_bytes
        self._final_rc = returncode
        self.returncode: int | None = 0 if exit_before_stdout_done else None
        self._delay_stdout = delay_stdout
        self._never_exit = never_exit
        self._exit_before_stdout_done = exit_before_stdout_done
        self.killed = False

        self.stdin_received = bytearray()
        self.stdin = _CollectingStdin(self.stdin_received)
        self.stdout = _DelayedBytesReader(stdout_bytes, delay=delay_stdout)
        self.stderr = _DelayedBytesReader(stderr_bytes, delay=0.0)

        if cidfile_value is not None and "--cidfile" in cmd:
            cid_path = cmd[cmd.index("--cidfile") + 1]
            with open(cid_path, "w", encoding="ascii") as fh:
                fh.write(cidfile_value)

    def poll(self) -> int | None:
        if self._never_exit and not self.killed:
            return None
        if self.returncode is not None:
            return self.returncode
        return None

    def wait(self, timeout: float | None = None) -> int:
        if self._never_exit and not self.killed:
            raise subprocess.TimeoutExpired(self.cmd, timeout or 0.0)
        if self.returncode is None:
            self.returncode = self._final_rc
        return self.returncode

    def kill(self) -> None:
        self.killed = True
        self.returncode = -9


class _CollectingStdin(io.RawIOBase):
    def __init__(self, target: bytearray) -> None:
        self._target = target
        self.closed_flag = False

    def write(self, b) -> int:
        if self.closed_flag:
            raise OSError("closed")
        chunk = bytes(b)
        self._target.extend(chunk)
        return len(chunk)

    def flush(self) -> None:
        pass

    def close(self) -> None:
        self.closed_flag = True
        super().close()


class _DelayedBytesReader(io.RawIOBase):
    def __init__(self, data: bytes, *, delay: float = 0.0) -> None:
        self._data = data
        self._offset = 0
        self._delay = delay
        self._delayed_once = False
        self.closed_flag = False

    def read1(self, n: int = -1) -> bytes:
        return self.read(n)

    def read(self, n: int = -1) -> bytes:
        if self.closed_flag:
            return b""
        if self._delay > 0 and not self._delayed_once:
            self._delayed_once = True
            time.sleep(self._delay)
        if self._offset >= len(self._data):
            return b""
        end = len(self._data) if n < 0 else min(len(self._data), self._offset + n)
        out = self._data[self._offset : end]
        self._offset = end
        return out

    def close(self) -> None:
        self.closed_flag = True
        super().close()


class _StubBrokerDB:
    def __init__(self, lease_row: dict) -> None:
        self.lease_row = lease_row
        self.cancelled: list[tuple] = []
        self.failed: list[tuple] = []
        self.permits = 0
        self.revoke_on_renew = False

    def claim(self, job_id):
        return self.lease_row

    def issue_stage_permit(self, job_id, token, gen, stage, ttl, prev):
        self.permits += 1
        now = datetime.now(timezone.utc)
        return {
            "permit_id": uuid4(),
            "issued_at": now,
            "expires_at": now + timedelta(seconds=ttl),
        }

    def renew_stage_permit(self, job_id, token, gen, permit_id, ttl):
        if self.revoke_on_renew:
            raise WorkerAuthorizationError("revoked")
        return datetime.now(timezone.utc) + timedelta(seconds=ttl)

    def cancel_lease(self, job_id, token, gen, binding_id, reason="cancelled"):
        self.cancelled.append((job_id, token, gen, binding_id, reason))
        return True

    def fail(self, job_id, token, gen, reason):
        self.failed.append((job_id, token, gen, reason))

    def commit(self):
        pass

    def rollback(self):
        pass


class _StubWriterDB:
    def __init__(self) -> None:
        self.finished: list[tuple] = []

    def finish(self, job_id, token, gen, permit_id, payload):
        self.finished.append((job_id, token, gen, permit_id, payload))
        return "completed"

    def reconcile_completion(self, job_id, token, gen, expected_hash):
        return "not_completed"

    def commit(self):
        pass

    def rollback(self):
        pass

    def close(self):
        pass


def _make_lease(tenant_id=None):
    tid = tenant_id or uuid4()
    doc_id = uuid4()
    ver_id = uuid4()
    gen = uuid4()
    return BrokerLease(
        job_id=uuid4(),
        tenant_id=tid,
        document_id=doc_id,
        version_id=ver_id,
        generation=gen,
        storage_key=f"{tid}/{doc_id}/{ver_id}/{gen}.pdf",
        digest="a" * 64,
        expected_size=12,
        token=uuid4(),
        binding_id=uuid4(),
        expires_at=datetime.now(timezone.utc) + timedelta(seconds=120),
        claim_started_mono=100.0,
        lease_deadline_mono=219.5,
    )


class MinioFetchHandleTests(unittest.TestCase):
    @unittest.skipUnless(sys.platform == "linux", "需要 Linux 進程強制終止")
    def test_real_forced_exit_allows_bounded_discard(self) -> None:
        from contextlib import nullcontext
        import multiprocessing
        import select
        import signal

        ctx = multiprocessing.get_context("fork")
        read_fd, write_fd = os.pipe()
        self.addCleanup(os.close, read_fd)
        self.addCleanup(os.close, write_fd)

        def write_then_pause(_cfg, _key, buffer, count, status):
            buffer[:5] = b"%PDF-"
            count.value = 5
            status.value = 1
            # 退回舊 Value 時，確保被殺的子程序正持鎖。
            lock = count.get_lock() if hasattr(count, "get_lock") else nullcontext()
            with lock:
                os.write(write_fd, b"1")
                signal.pause()

        def exercise():
            handle = MinioFetchHandle(
                config=self.config, expected_tenant_id=self.tenant, lease=self.lease,
                mp_context=ctx, target=write_then_pause,
            )
            buffer = handle._buffer
            try:
                self.assertTrue(select.select([read_fd], [], [], 2)[0])
                self.assertEqual(os.read(read_fd, 1), b"1")
                self.assertTrue(handle.kill_and_reap(2))
            finally:
                if handle._process.is_alive():
                    handle.kill_and_reap(2)
                handle.discard()
            self.assertEqual(bytes(buffer[:5]), bytes(5))

        watchdog = ctx.Process(target=exercise)
        watchdog.start()
        try:
            watchdog.join(8)
            self.assertEqual(watchdog.exitcode, 0, "強殺之後的下載清理不可超出測試期限")
        finally:
            if watchdog.is_alive():
                watchdog.kill()
                watchdog.join(2)
            watchdog.close()

    def setUp(self) -> None:
        self.tenant = uuid4()
        self.config = StorageConfig(
            endpoint="127.0.0.1:9000",
            access_key="tenant_ro",
            secret_key="synthetic-secret-only",
            bucket="docs",
            secure=False,
        )
        self.lease = _make_lease(self.tenant)
        self.permit = StagePermit(
            permit_id=uuid4(),
            job_id=self.lease.job_id,
            tenant_id=self.tenant,
            token=self.lease.token,
            generation=self.lease.generation,
            binding_id=self.lease.binding_id,
            stage="fetch",
            issued_at=datetime.now(timezone.utc),
            expires_at=datetime.now(timezone.utc) + timedelta(seconds=30),
            issued_started_mono=100.0,
            deadline_mono=129.5,
        )

    def test_cross_tenant_lease_rejected(self) -> None:
        launcher = create_minio_fetch_launcher(self.config, uuid4())
        with self.assertRaises(ValueError):
            launcher(self.lease, self.permit, 129.5)

    def test_success_read_and_idempotent_zero_discard(self) -> None:
        payload = b"%PDF-1.4\nabc"

        def _ok_target(_cfg, _key, buf, cnt, st):
            buf[: len(payload)] = payload
            cnt.value = len(payload)
            st.value = 1

        ctx = _FakeMpContext()
        launcher = create_minio_fetch_launcher(self.config, self.tenant, mp_context=ctx, target=_ok_target)
        handle = launcher(self.lease, self.permit, 129.5)
        ctx.last_process.alive = False
        ctx.last_process.exitcode = 0

        self.assertEqual(handle.wait(1.0), 0)
        self.assertEqual(handle.read_result(), payload)
        handle.discard()
        self.assertTrue(all(b == 0 for b in ctx.last_buffer))
        self.assertEqual(ctx.last_process.closed, True)
        with self.assertRaises(ValueError):
            handle.read_result()
        # 再次呼叫 discard 須維持冪等
        handle.discard()

    def test_status_not_one_even_with_exitcode_zero_synthesizes_failure(self) -> None:
        def _bad_status(_cfg, _key, buf, cnt, st):
            buf[:5] = b"%PDF-"
            cnt.value = 5
            st.value = 2

        ctx = _FakeMpContext()
        handle = MinioFetchHandle(
            config=self.config,
            expected_tenant_id=self.tenant,
            lease=self.lease,
            mp_context=ctx,
            target=_bad_status,
        )
        ctx.last_process.alive = False
        ctx.last_process.exitcode = 0

        self.assertEqual(handle.poll(), 1)
        with self.assertRaises(ValueError):
            handle.read_result()
        handle.discard()
        self.assertTrue(all(b == 0 for b in ctx.last_buffer))

    def test_discard_rejects_live_writer_and_clears_only_after_confirmed_exit(self) -> None:
        def _hang(_cfg, _key, buf, cnt, st):
            buf[:6] = b"secret"

        ctx = _FakeMpContext()
        handle = MinioFetchHandle(
            config=self.config,
            expected_tenant_id=self.tenant,
            lease=self.lease,
            mp_context=ctx,
            target=_hang,
        )
        # 模擬程序無法被殺死（is_alive 仍為 True）
        self.assertFalse(handle.kill_and_reap(0.5))
        self.assertTrue(ctx.last_process.killed)
        # 活程序仍可能寫入，不能把清零或 close 視為已清理。
        with self.assertRaisesRegex(RuntimeError, "download cleanup unconfirmed"):
            handle.discard()
        self.assertFalse(ctx.last_process.closed)
        self.assertEqual(bytes(ctx.last_buffer[:6]), b"secret")
        self.assertEqual(handle.poll(), 1)
        with self.assertRaisesRegex(RuntimeError, "download cleanup unconfirmed"):
            create_minio_fetch_launcher(self.config, self.tenant, mp_context=_FakeMpContext())(
                self.lease, self.permit, 129.5,
            )
        retained = weakref.ref(handle)
        del handle
        handle = retained()
        self.assertIsNotNone(handle)
        ctx.last_process.alive = False
        ctx.last_process.exitcode = -9
        handle.discard()
        self.assertTrue(ctx.last_process.closed)
        self.assertTrue(all(b == 0 for b in ctx.last_buffer))

    def test_closed_handle_guards_poll_wait_and_kill_and_reap(self) -> None:
        def _ok_target(_cfg, _key, buf, cnt, st):
            buf[:5] = b"%PDF-"
            cnt.value = 5
            st.value = 1

        ctx = _FakeMpContext()
        handle = MinioFetchHandle(
            config=self.config,
            expected_tenant_id=self.tenant,
            lease=self.lease,
            mp_context=ctx,
            target=_ok_target,
        )
        ctx.last_process.alive = False
        ctx.last_process.exitcode = 0
        handle.discard()
        self.assertTrue(ctx.last_process.closed)
        self.assertEqual(handle.poll(), 1)
        self.assertEqual(handle.wait(0.1), 1)
        self.assertTrue(handle.kill_and_reap(0.1))


class DockerParserHandleTests(unittest.TestCase):
    def test_feeder_rejects_output_even_if_expired_parser_returns_success(self) -> None:
        observed = iter((7.0, 8.0, 9.0, 10.0))
        run_fn, _ = self._ok_run_fn()
        processes = []

        def popen(args, **kwargs):
            proc = _FakePipePopen(args, stdout_bytes=b'{"pages":["synthetic"]}')
            processes.append(proc)
            return proc

        handle = DockerParserHandle(
            b"%PDF-1.4\nok", image=self.IMAGE, hard_deadline=10.0,
            clock=observed.__next__, docker_context="default", popen_fn=popen, run_fn=run_fn,
        )
        try:
            self.assertEqual(handle.wait(2.0), 1)
            self.assertEqual(processes[0].stdin_received, b"")
            self.assertEqual(handle.failure_reason, "transient")
            with self.assertRaisesRegex(ValueError, "startup input rejected"):
                handle.read_result()
        finally:
            handle.discard()

    def test_readonly_docker_check_uses_stage_budget_and_timeout_cannot_start(self) -> None:
        timeouts = []

        def timed_out(args, **kwargs):
            timeouts.append(kwargs["timeout"])
            raise subprocess.TimeoutExpired(args, kwargs["timeout"])

        with tempfile.TemporaryDirectory() as root, patch.object(tempfile, "tempdir", root):
            for deadline in (10.0, 100.0):
                with self.assertRaises(StageStartupExpired) as caught:
                    DockerParserHandle(
                        b"%PDF-1.4\nok", image=self.IMAGE, hard_deadline=deadline,
                        clock=lambda: 8.5, docker_context="default", run_fn=timed_out,
                        popen_fn=lambda *args, **kwargs: self.fail("查核逾時不得啟動"),
                    )
                self.assertIsNone(caught.exception.__context__)
            self.assertEqual(timeouts, [1.5, 10.0])
            self.assertEqual(list(Path(root).iterdir()), [])

    def test_preflight_cannot_start_parser_on_or_after_deadline(self) -> None:
        for sample in (10.0, 11.0, float("nan"), 8.0, True):
            with self.subTest(sample=sample):
                observed = iter((9.0, sample))
                run_fn, calls = self._ok_run_fn()
                with self.assertRaises(StageStartupExpired):
                    DockerParserHandle(
                        b"%PDF-1.4\nok", image=self.IMAGE, hard_deadline=10.0,
                        clock=observed.__next__, docker_context="default", run_fn=run_fn,
                        popen_fn=lambda *args, **kwargs: self.fail("已失效的時鐘不得啟動"),
                    )
                self.assertEqual(len(calls), 1)

    def test_expiry_after_owner_file_sync_leaves_no_local_identity(self) -> None:
        observed = iter((8.0, 9.0, 10.0))
        run_fn, _ = self._ok_run_fn()
        with tempfile.TemporaryDirectory() as root, patch.object(tempfile, "tempdir", root):
            with self.assertRaises(StageStartupExpired):
                DockerParserHandle(
                    b"%PDF-1.4\nok", image=self.IMAGE, hard_deadline=10.0,
                    clock=observed.__next__, docker_context="default", run_fn=run_fn,
                    popen_fn=lambda *args, **kwargs: self.fail("已逾期不得啟動"),
                )
            self.assertEqual(list(Path(root).iterdir()), [])

    IMAGE = "pdf-parser@sha256:" + ("b" * 64)

    def test_existing_overflow_is_reaped_before_waiting_for_blocked_cli(self) -> None:
        run_fn, _ = self._ok_run_fn()
        handle = DockerParserHandle(
            b"%PDF-1.4\nok", image=self.IMAGE, hard_deadline=time.monotonic() + 60, docker_context="default",
            popen_fn=lambda cmd, **kwargs: _FakePipePopen(cmd, never_exit=True), run_fn=run_fn,
        )
        now = [100.0]
        calls = []

        def blocked_wait(timeout):
            now[0] += timeout
            raise subprocess.TimeoutExpired("synthetic", timeout)

        try:
            handle._overflow.set()
            with patch("src.document_index_launchers.time.monotonic", side_effect=lambda: now[0]), \
                 patch.object(handle._proc, "poll", return_value=None), \
                 patch.object(handle._proc, "wait", side_effect=blocked_wait), \
                 patch.object(handle, "kill_and_reap", side_effect=lambda timeout: calls.append(timeout) or True):
                self.assertEqual(handle.wait(1.0), 1)
                self.assertEqual(calls, [1.0])
                self.assertEqual(now[0], 100.0)
        finally:
            handle._tmp_dir.cleanup()  # 純模擬，不含 Docker 容器。

    def test_overflow_during_wait_is_reaped_at_next_wait_entry(self) -> None:
        run_fn, _ = self._ok_run_fn()
        handle = DockerParserHandle(
            b"%PDF-1.4\nok", image=self.IMAGE, hard_deadline=time.monotonic() + 60, docker_context="default",
            popen_fn=lambda cmd, **kwargs: _FakePipePopen(cmd, never_exit=True), run_fn=run_fn,
        )
        now = [100.0]
        calls = []

        def blocked_wait(timeout):
            handle._overflow.set()
            now[0] += timeout
            raise subprocess.TimeoutExpired("synthetic", timeout)

        try:
            with patch("src.document_index_launchers.time.monotonic", side_effect=lambda: now[0]), \
                 patch.object(handle._proc, "poll", return_value=None), \
                 patch.object(handle._proc, "wait", side_effect=blocked_wait), \
                 patch.object(handle, "kill_and_reap", side_effect=lambda timeout: calls.append(timeout) or True):
                self.assertIsNone(handle.wait(1.0))
                self.assertEqual(handle.wait(1.0), 1)
                self.assertEqual(calls, [1.0])
                self.assertEqual(now[0], 101.0)
        finally:
            handle._tmp_dir.cleanup()  # 純模擬，不含 Docker 容器。

    def test_success_is_rejected_when_daemon_cleanup_is_unknown(self) -> None:
        def run_fn(cmd, **kwargs):
            if "context" in cmd:
                return subprocess.CompletedProcess(cmd, 0, stdout="unix:///var/run/docker.sock\n", stderr="")
            if "ps" in cmd:
                raise OSError("synthetic daemon failure")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        handle = DockerParserHandle(
            b"%PDF-1.4\nok", image=self.IMAGE, hard_deadline=time.monotonic() + 60, docker_context="default",
            popen_fn=lambda cmd, **kwargs: _FakePipePopen(cmd, exit_before_stdout_done=True),
            run_fn=run_fn,
        )
        with self.assertRaises(RuntimeError):
            handle.wait(2.0)
        with self.assertRaises((RuntimeError, ValueError)):
            handle.read_result()
        handle._tmp_dir.cleanup()  # 僅為不啟動真實容器的模擬測試清理。

    def test_cleanup_checks_remove_result_and_verifies_no_remaining_container(self) -> None:
        for scenario in ("remove_fails", "still_present", "removed"):
            with self.subTest(scenario=scenario):
                state = {"removed": False, "ps_calls": 0}

                def run_fn(cmd, **kwargs):
                    if "context" in cmd:
                        return subprocess.CompletedProcess(cmd, 0, stdout="unix:///var/run/docker.sock\n", stderr="")
                    if "ps" in cmd:
                        state["ps_calls"] += 1
                        present = not state["removed"] or scenario == "still_present"
                        return subprocess.CompletedProcess(cmd, 0, stdout=("a" * 64 + "\n") if present else "", stderr="")
                    if "rm" in cmd:
                        state["removed"] = True
                        return subprocess.CompletedProcess(cmd, 1 if scenario == "remove_fails" else 0, stdout="", stderr="")
                    return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

                handle = DockerParserHandle(
                    b"%PDF-1.4\nok", image=self.IMAGE, hard_deadline=time.monotonic() + 60, docker_context="default",
                    popen_fn=lambda cmd, **kwargs: _FakePipePopen(cmd, exit_before_stdout_done=True),
                    run_fn=run_fn,
                )
                try:
                    if scenario == "removed":
                        self.assertEqual(handle.wait(2.0), 0)
                        self.assertGreaterEqual(state["ps_calls"], 2)
                        self.assertTrue(handle.read_result())
                        handle.discard()
                    else:
                        with self.assertRaises(RuntimeError):
                            handle.wait(2.0)
                        with self.assertRaises((RuntimeError, ValueError)):
                            handle.read_result()
                        self.assertFalse(handle._cleaned_daemon)
                finally:
                    handle._tmp_dir.cleanup()  # 無真實 Docker 容器，僅清除此測試目錄。

    def test_discard_retries_unknown_cleanup_and_never_silently_succeeds(self) -> None:
        def run_fn(cmd, **kwargs):
            if "context" in cmd:
                return subprocess.CompletedProcess(cmd, 0, stdout="unix:///var/run/docker.sock\n", stderr="")
            if "ps" in cmd:
                raise OSError("synthetic daemon failure")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        handle = DockerParserHandle(
            b"%PDF-1.4\nok", image=self.IMAGE, hard_deadline=time.monotonic() + 60, docker_context="default",
            popen_fn=lambda cmd, **kwargs: _FakePipePopen(cmd, exit_before_stdout_done=True),
            run_fn=run_fn,
        )
        try:
            for _ in range(2):
                with self.assertRaises(RuntimeError):
                    handle.discard()
                self.assertFalse(handle._cleaned_daemon)
        finally:
            handle._tmp_dir.cleanup()

    def test_unknown_cleanup_retains_owner_identity_through_garbage_collection(self) -> None:
        def run_fn(cmd, **kwargs):
            if "context" in cmd:
                return subprocess.CompletedProcess(cmd, 0, stdout="unix:///var/run/docker.sock\n", stderr="")
            if "ps" in cmd:
                raise OSError("synthetic daemon failure")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        handle = DockerParserHandle(
            b"%PDF-1.4\nok", image=self.IMAGE, hard_deadline=time.monotonic() + 60, docker_context="default",
            popen_fn=lambda cmd, **kwargs: _FakePipePopen(cmd, exit_before_stdout_done=True),
            run_fn=run_fn,
        )
        directory = Path(handle._tmp_dir.name)
        expected_name = handle._container_name
        try:
            with self.assertRaises(RuntimeError):
                handle.wait(2.0)
            for thread in (handle._stdin_thread, handle._stdout_thread, handle._stderr_thread):
                thread.join(timeout=2.0)
            del handle
            gc.collect()
            identity = json.loads((directory / "owner.json").read_text(encoding="utf-8"))
            self.assertEqual(identity, {
                "schema_version": 1, "container_name": expected_name, "docker_context": "default"
            })
        finally:
            shutil.rmtree(directory)  # 僅清除本測試的模擬臨時目錄，未啟動真實容器。

    def test_reap_uses_one_deadline_and_discard_does_not_restart_docker_cleanup(self) -> None:
        state = {"now": 100.0, "commands": []}

        def run_fn(cmd, **kwargs):
            if "context" in cmd:
                return subprocess.CompletedProcess(cmd, 0, stdout="unix:///var/run/docker.sock\n", stderr="")
            state["commands"].append((list(cmd), kwargs["timeout"]))
            if "kill" in cmd:
                state["now"] += 2.0
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        handle = DockerParserHandle(
            b"%PDF-1.4\nok", image=self.IMAGE, hard_deadline=time.monotonic() + 60, docker_context="default",
            popen_fn=lambda cmd, **kwargs: _FakePipePopen(cmd, never_exit=True),
            run_fn=run_fn,
        )
        try:
            with patch("src.document_index_launchers.time.monotonic", side_effect=lambda: state["now"]):
                self.assertFalse(handle.kill_and_reap(1.0))
                self.assertEqual(len(state["commands"]), 1)
                self.assertIn("kill", state["commands"][0][0])
                self.assertLessEqual(state["commands"][0][1], 1.0)
                with self.assertRaises(RuntimeError):
                    handle.discard()
                self.assertEqual(len(state["commands"]), 1)
        finally:
            handle._tmp_dir.cleanup()  # 無真實 Docker 容器。

    def test_post_exit_cleanup_stops_docker_operations_after_deadline(self) -> None:
        state = {"now": 100.0, "commands": []}

        def run_fn(cmd, **kwargs):
            if "context" in cmd:
                return subprocess.CompletedProcess(cmd, 0, stdout="unix:///var/run/docker.sock\n", stderr="")
            state["commands"].append(list(cmd))
            if "ps" in cmd:
                state["now"] += 6.0
                return subprocess.CompletedProcess(cmd, 0, stdout="a" * 64 + "\n", stderr="")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        handle = DockerParserHandle(
            b"%PDF-1.4\nok", image=self.IMAGE, hard_deadline=time.monotonic() + 60, docker_context="default",
            popen_fn=lambda cmd, **kwargs: _FakePipePopen(cmd, exit_before_stdout_done=True),
            run_fn=run_fn,
        )
        try:
            for thread in (handle._stdin_thread, handle._stdout_thread, handle._stderr_thread):
                thread.join(timeout=2.0)
            with patch("src.document_index_launchers.time.monotonic", side_effect=lambda: state["now"]):
                with self.assertRaises(RuntimeError):
                    handle.wait(5.0)
                self.assertEqual(len(state["commands"]), 1)
                self.assertIn("ps", state["commands"][0])
                with self.assertRaises(RuntimeError):
                    handle.discard()
                self.assertEqual(len(state["commands"]), 1)
        finally:
            handle._tmp_dir.cleanup()

    def test_wait_with_exhausted_budget_does_not_start_daemon_queries(self) -> None:
        run_fn, calls = self._ok_run_fn()
        handle = DockerParserHandle(
            b"%PDF-1.4\nok", image=self.IMAGE, hard_deadline=time.monotonic() + 60, docker_context="default",
            popen_fn=lambda cmd, **kwargs: _FakePipePopen(cmd, exit_before_stdout_done=True),
            run_fn=run_fn,
        )
        try:
            for thread in (handle._stdin_thread, handle._stdout_thread, handle._stderr_thread):
                thread.join(timeout=2.0)
            calls.clear()
            with patch("src.document_index_launchers.time.monotonic", return_value=100.0):
                self.assertIsNone(handle.wait(0.0))
            self.assertFalse(any("ps" in cmd or "rm" in cmd for cmd in calls))
        finally:
            handle._tmp_dir.cleanup()

    def test_wait_with_exhausted_budget_does_not_reap_overflow(self) -> None:
        run_fn, calls = self._ok_run_fn()
        handle = DockerParserHandle(
            b"%PDF-1.4\nok", image=self.IMAGE, hard_deadline=time.monotonic() + 60, docker_context="default",
            popen_fn=lambda cmd, **kwargs: _FakePipePopen(cmd, exit_before_stdout_done=True),
            run_fn=run_fn,
        )
        try:
            for thread in (handle._stdin_thread, handle._stdout_thread, handle._stderr_thread):
                thread.join(timeout=2.0)
            handle._overflow.set()
            calls.clear()
            with patch("src.document_index_launchers.time.monotonic", return_value=100.0):
                self.assertIsNone(handle.wait(0.0))
            self.assertFalse(any("kill" in cmd or "rm" in cmd or "ps" in cmd for cmd in calls))
        finally:
            handle._tmp_dir.cleanup()  # 僅有測試替身，未啟動真正的 Docker 容器。

    def _ok_run_fn(self, remaining_ids: list[str] | None = None):
        calls: list[list[str]] = []

        def _run(cmd, **kwargs):
            calls.append(cmd)
            if "context" in cmd and "inspect" in cmd:
                return subprocess.CompletedProcess(cmd, 0, stdout="unix:///var/run/docker.sock\n", stderr="")
            if "ps" in cmd:
                out = "\n".join(remaining_ids or [])
                return subprocess.CompletedProcess(cmd, 0, stdout=out, stderr="")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        return _run, calls

    def test_rejects_mutable_tag_and_remote_docker_endpoint(self) -> None:
        with self.assertRaises(ValueError):
            validate_immutable_parser_image("pdf-parser:latest")
        with self.assertRaises(ValueError):
            validate_immutable_parser_image("--privileged@sha256:" + "a" * 64)

        def _remote_run(cmd, **kwargs):
            return subprocess.CompletedProcess(cmd, 0, stdout="tcp://10.0.0.5:2375\n", stderr="")

        with self.assertRaises(RuntimeError):
            verify_local_docker_engine("default", run_fn=_remote_run)

        def _npipe_run(cmd, **kwargs):
            self.assertNotIn("DOCKER_HOST", kwargs["env"])
            return subprocess.CompletedProcess(
                cmd, 0, stdout="npipe:////./pipe/dockerDesktopLinuxEngine\n", stderr=""
            )

        with patch.dict(os.environ, {"DOCKER_HOST": "tcp://evil:2375"}, clear=False):
            ep = verify_local_docker_engine("desktop-linux", run_fn=_npipe_run)
        self.assertEqual(ep, "npipe:////./pipe/dockerDesktopLinuxEngine")

    def test_hardened_flags_sanitized_env_and_piped_drain(self) -> None:
        run_fn, calls = self._ok_run_fn()
        captured_popen = {}
        large_pdf = b"%PDF-1.4\n" + b"0" * (256 * 1024)

        def _popen(cmd, **kwargs):
            captured_popen["cmd"] = cmd
            captured_popen["env"] = kwargs["env"]
            proc = _FakePipePopen(
                cmd,
                stdout_bytes=b'{"parser_version":"pypdf-7.1.0","pages":["p1"]}',
                delay_stdout=0.02,
                exit_before_stdout_done=True,
            )
            captured_popen["proc"] = proc
            return proc

        with patch.dict(
            os.environ,
            {"DOCKER_HOST": "tcp://evil:2375", "MINIO_SECRET_KEY": "topsecret", "DATABASE_URL": "pg://x"},
            clear=False,
        ):
            launcher = create_docker_parser_launcher(
                self.IMAGE, docker_context="default", popen_fn=_popen, run_fn=run_fn
            )
            handle = launcher(large_pdf, time.monotonic() + 60)
            rc = handle.wait(2.0)
            self.assertEqual(rc, 0)
            self.assertEqual(handle.read_result(), b'{"parser_version":"pypdf-7.1.0","pages":["p1"]}')
            cid_path = captured_popen["cmd"][captured_popen["cmd"].index("--cidfile") + 1]
            handle.discard()

        cmd = captured_popen["cmd"]
        for required_flag in (
            "--rm", "--init", "--pull=never", "--log-driver=none",
            "--network=none", "--read-only", "--cap-drop=ALL",
            "--security-opt=no-new-privileges:true", "--pids-limit=32",
            "--memory=256m", "--memory-swap=256m", "--cpus=1",
            "--tmpfs=/tmp:rw,noexec,nosuid,nodev,size=16m", "-u", "65534:65534", "-i",
        ):
            self.assertIn(required_flag, cmd)
        self.assertEqual(cmd[-1], self.IMAGE)
        for forbidden_env in ("DOCKER_HOST", "MINIO_SECRET_KEY", "DATABASE_URL"):
            self.assertNotIn(forbidden_env, captured_popen["env"])
        self.assertEqual(bytes(captured_popen["proc"].stdin_received), large_pdf)
        self.assertFalse(os.path.exists(cid_path))
        self.assertFalse(Path(cid_path).parent.exists())
        self.assertTrue(any("context" in c and "inspect" in c for c in calls))

    def test_stdout_overflow_triggers_limit_and_kill_and_reap(self) -> None:
        run_fn, calls = self._ok_run_fn()
        huge_stdout = b"x" * (MAX_PARSER_STDOUT_BYTES + 128)

        def _popen(cmd, **kwargs):
            return _FakePipePopen(cmd, stdout_bytes=huge_stdout, returncode=0)

        handle = DockerParserHandle(
            b"%PDF-1.4\nok",
            image=self.IMAGE,
            hard_deadline=time.monotonic() + 60,
            docker_context="default",
            popen_fn=_popen,
            run_fn=run_fn,
        )
        rc = handle.wait(2.0)
        self.assertEqual(rc, 1)
        self.assertEqual(handle.failure_reason, "limit")
        with self.assertRaises(ValueError):
            handle.read_result()
        handle.discard()
        self.assertTrue(any("rm" in c and "-f" in c for c in calls))

    def test_stderr_overflow_and_overflow_reap_failure_fail_closed(self) -> None:
        run_fn, _ = self._ok_run_fn()
        huge_stderr = b"SECRET_STDERR_" + b"y" * (MAX_PARSER_STDERR_BYTES + 128)
        handle = DockerParserHandle(
            b"%PDF-1.4\nok",
            image=self.IMAGE,
            hard_deadline=time.monotonic() + 60,
            docker_context="default",
            popen_fn=lambda cmd, **kw: _FakePipePopen(cmd, stdout_bytes=b"{}", stderr_bytes=huge_stderr, returncode=0),
            run_fn=run_fn,
        )
        self.assertEqual(handle.wait(2.0), 1)
        self.assertEqual(handle.failure_reason, "limit")
        handle.discard()

        # 若溢出強殺時容器仍殘留（kill_and_reap 回 False），必須 fail closed 拋 RuntimeError
        run_fn_leaked, _ = self._ok_run_fn(remaining_ids=["leaked_cid"])
        handle_leaked = DockerParserHandle(
            b"%PDF-1.4\nok",
            image=self.IMAGE,
            hard_deadline=time.monotonic() + 60,
            docker_context="default",
            popen_fn=lambda cmd, **kw: _FakePipePopen(cmd, stdout_bytes=b"z" * (MAX_PARSER_STDOUT_BYTES + 64), returncode=0),
            run_fn=run_fn_leaked,
        )
        with self.assertRaises(RuntimeError):
            handle_leaked.wait(2.0)
        with self.assertRaises(RuntimeError):
            handle_leaked.discard()
        handle_leaked._tmp_dir.cleanup()  # 測試使用假 Docker，沒有真實容器。

    def test_kill_and_reap_uses_cidfile_and_fails_closed_if_container_remains(self) -> None:
        cid = "c" * 64
        run_fn, calls = self._ok_run_fn()
        handle = DockerParserHandle(
            b"%PDF-1.4\nok",
            image=self.IMAGE,
            hard_deadline=time.monotonic() + 60,
            docker_context="default",
            popen_fn=lambda cmd, **kw: _FakePipePopen(cmd, never_exit=True, cidfile_value=cid),
            run_fn=run_fn,
        )
        self.assertTrue(handle.kill_and_reap(1.0))
        self.assertTrue(any("kill" in c and cid in c for c in calls))
        self.assertTrue(any("rm" in c and "-f" in c and cid in c for c in calls))
        handle.discard()

        # 缺失 cidfile 時回退使用唯一 --name 清理且無殘留 -> 回傳 True
        run_fn_fallback, calls_fb = self._ok_run_fn(remaining_ids=[])
        handle_fb = DockerParserHandle(
            b"%PDF-1.4\nok",
            image=self.IMAGE,
            hard_deadline=time.monotonic() + 60,
            docker_context="default",
            popen_fn=lambda cmd, **kw: _FakePipePopen(cmd, never_exit=True, cidfile_value=None),
            run_fn=run_fn_fallback,
        )
        self.assertTrue(handle_fb.kill_and_reap(1.0))
        self.assertTrue(any(c[-1].startswith("pdf-parser-") for c in calls_fb if "rm" in c))
        handle_fb.discard()

        # 若殘留容器仍出現在 docker ps -aq，必回傳 False（fail closed）
        run_fn_leaked, _ = self._ok_run_fn(remaining_ids=[cid])
        handle2 = DockerParserHandle(
            b"%PDF-1.4\nok",
            image=self.IMAGE,
            hard_deadline=time.monotonic() + 60,
            docker_context="default",
            popen_fn=lambda cmd, **kw: _FakePipePopen(cmd, never_exit=True, cidfile_value=None),
            run_fn=run_fn_leaked,
        )
        self.assertFalse(handle2.kill_and_reap(1.0))
        with self.assertRaises(RuntimeError):
            handle2.discard()
        handle2._tmp_dir.cleanup()  # 測試使用假 Docker，沒有真實容器。

    def test_invalid_pdf_exit_converges_via_execute_supervised_index_job(self) -> None:
        run_fn, _ = self._ok_run_fn()
        pdf = b"%PDF-1.4\nbad"
        import hashlib

        tenant = uuid4()
        doc_id = uuid4()
        ver_id = uuid4()
        gen = uuid4()
        job_id = uuid4()
        lease_row = {
            "job_id": job_id,
            "document_id": doc_id,
            "version_id": ver_id,
            "generation": gen,
            "storage_key": f"{tenant}/{doc_id}/{ver_id}/{gen}.pdf",
            "digest": hashlib.sha256(pdf).hexdigest(),
            "expected_size": len(pdf),
            "token": uuid4(),
            "binding_id": uuid4(),
            "expires_at": datetime.now(timezone.utc) + timedelta(seconds=120),
        }
        broker_db = _StubBrokerDB(lease_row)
        writer_db = _StubWriterDB()

        def _ok_fetch_target(_cfg, _key, buf, cnt, st):
            buf[: len(pdf)] = pdf
            cnt.value = len(pdf)
            st.value = 1

        class _DoneFakeProcess(_FakeProcess):
            def start(self) -> None:
                super().start()
                self.alive = False
                self.exitcode = 0

        mp_ctx = _FakeMpContext(process_cls=_DoneFakeProcess)
        cfg = StorageConfig(
            endpoint="127.0.0.1:9000",
            access_key="ro",
            secret_key="sec",
            bucket="docs",
            secure=False,
        )
        with self.assertRaises(WorkerInvalidPayloadError):
            execute_supervised_index_job(
                broker_db_factory=lambda: broker_db,
                writer_db_factory=lambda: writer_db,
                reconcile_db_factory=lambda: _StubWriterDB(),
                expected_tenant_id=tenant,
                job_id=job_id,
                fetch_launcher=create_minio_fetch_launcher(cfg, tenant, mp_context=mp_ctx, target=_ok_fetch_target),
                parse_launcher=create_docker_parser_launcher(
                    self.IMAGE,
                    docker_context="default",
                    popen_fn=lambda cmd, **kw: _FakePipePopen(
                        cmd, stdout_bytes=b"", stderr_bytes=b"invalid_or_unsupported_pdf\n", returncode=1
                    ),
                    run_fn=run_fn,
                ),
            )
        self.assertEqual(len(broker_db.failed), 1)
        self.assertEqual(broker_db.failed[0][3], "invalid_pdf")
        self.assertEqual(writer_db.finished, [])
        with self.assertRaises(UnsafeWorkerConfiguration):
            run_job(job_id)


if __name__ == "__main__":
    unittest.main()
