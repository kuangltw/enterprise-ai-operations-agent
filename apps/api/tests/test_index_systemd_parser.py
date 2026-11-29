"""Linux systemd Parser 監督器單元測試（涵蓋 P2 回收、逾時預算、BrokenPipe 與緩衝區清零）。"""

from pathlib import Path
import socket
import subprocess
import sys
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

from src import index_systemd_parser
from src.document_index_worker import UnsafeWorkerConfiguration


class _FakeFence:
    def __init__(self) -> None:
        self.marked = 0
        self.cleared = 0

    def mark(self, unit: str, boot: str, job_id) -> None:
        self.marked += 1

    def clear(self) -> None:
        self.cleared += 1


class _FakeClock:
    boot_id = "0" * 32
    namespace_inode = 12345


class _FakeProcess:
    def __init__(self, returncode: int = 0) -> None:
        self.returncode = returncode
        self.wait_calls: list[float] = []

    def wait(self, timeout: float | None = None) -> int:
        self.wait_calls.append(-1.0 if timeout is None else timeout)
        return self.returncode


class _FakeChannel:
    def __init__(self, *, send_exc: BaseException | None = None, chunks: list[bytes] | None = None) -> None:
        self.send_exc = send_exc
        self.chunks = list(chunks or [b""])
        self.closed = False
        self.shutdown_calls: list[int] = []

    def send(self, data: memoryview | bytes) -> int:
        if self.send_exc is not None:
            raise self.send_exc
        return len(data)

    def shutdown(self, how: int) -> None:
        self.shutdown_calls.append(how)

    def recv(self, size: int) -> bytes:
        if self.chunks:
            return self.chunks.pop(0)
        return b""

    def close(self) -> None:
        self.closed = True


class SystemdParserUnitTests(unittest.TestCase):
    def _make_handle(self, pdf: bytes = b"%PDF-1.4\ntest", ttl: float = 25.0):
        fence = _FakeFence()
        handle = index_systemd_parser._SystemdParser(
            fence, _FakeClock(), uuid4(), pdf, time.monotonic() + ttl
        )
        return handle, fence

    def test_kill_and_reap_before_invocation_stops_unit_waits_process_and_keeps_pending(self) -> None:
        handle, fence = self._make_handle()
        handle.pending = True
        handle.invocation = None
        proc = _FakeProcess(returncode=-15)
        handle.process = proc

        with patch.object(index_systemd_parser.subprocess, "run") as mock_run:
            ok = handle.kill_and_reap(3.0)

        self.assertFalse(ok)
        self.assertTrue(handle.pending)
        self.assertEqual(fence.cleared, 0)
        self.assertEqual(len(proc.wait_calls), 1)
        mock_run.assert_called_once()
        cmd = mock_run.call_args.args[0]
        self.assertEqual(cmd[-2:], ["stop", handle.instance])

    def test_wait_reap_uses_full_reap_budget_not_short_wait_slice(self) -> None:
        handle, fence = self._make_handle(ttl=30.0)
        handle.pending = True
        handle.invocation = "a" * 32
        handle.ready = True
        handle.activated = True
        handle.sent = len(handle.pdf)
        handle.input_closed = True
        handle.channel = None
        handle.process = _FakeProcess(returncode=0)

        captured_until: list[float] = []

        def fake_reap(until: float, code: int | None) -> bool:
            captured_until.append(until)
            handle.fence.clear()
            handle.pending = False
            return True

        with patch.object(handle, "_reap", side_effect=fake_reap):
            code = handle.wait(0.01)

        self.assertEqual(code, 0)
        self.assertEqual(len(captured_until), 1)
        self.assertGreater(captured_until[0] - time.monotonic(), 2.0)
        self.assertLessEqual(captured_until[0], handle.deadline + 1e-6)

    def test_wait_handles_broken_pipe_and_returns_process_exit_code(self) -> None:
        handle, _ = self._make_handle(pdf=b"%PDF-1.4\n" + b"x" * 100, ttl=25.0)
        handle.pending = True
        handle.invocation = "b" * 32
        handle.ready = True
        handle.activated = True
        handle.process = _FakeProcess(returncode=1)
        handle.channel = _FakeChannel(send_exc=BrokenPipeError("pipe closed"), chunks=[b""])

        with (
            patch.object(index_systemd_parser.select, "select", side_effect=[([handle.channel], [handle.channel], []), ([handle.channel], [], [])]),
            patch.object(handle, "_reap", return_value=True) as mock_reap,
        ):
            code = handle.wait(2.0)

        self.assertEqual(code, 1)
        self.assertTrue(handle.input_closed)
        mock_reap.assert_called_once()

    def test_wait_output_exceeding_max_output_sets_limit_and_reaps(self) -> None:
        handle, _ = self._make_handle(ttl=25.0)
        handle.pending = True
        handle.invocation = "c" * 32
        handle.ready = True
        handle.activated = True
        handle.sent = len(handle.pdf)
        handle.input_closed = True
        oversized = b"a" * (index_systemd_parser._MAX_OUTPUT + 1)
        chan = _FakeChannel(chunks=[oversized])
        handle.channel = chan

        with (
            patch.object(index_systemd_parser.select, "select", return_value=([chan], [], [])),
            patch.object(handle, "kill_and_reap", return_value=True) as mock_reap,
        ):
            code = handle.wait(2.0)

        self.assertEqual(code, 1)
        self.assertEqual(handle.failure_reason, "limit")
        self.assertTrue(chan.closed)
        self.assertIsNone(handle.channel)
        mock_reap.assert_called_once()

    def test_discard_zeroes_and_clears_output_buffer(self) -> None:
        handle, _ = self._make_handle()
        handle.output.extend(b"sensitive-parsed-text")
        handle.discard()
        self.assertEqual(len(handle.output), 0)

    def test_wait_handles_recv_connection_reset_and_reaps(self) -> None:
        handle, _ = self._make_handle(ttl=25.0)
        handle.pending = True
        handle.invocation = "d" * 32
        handle.ready = True
        handle.activated = True
        handle.sent = len(handle.pdf)
        handle.input_closed = True
        handle.process = _FakeProcess(returncode=1)

        class _ResetChannel(_FakeChannel):
            def recv(self, size: int) -> bytes:
                raise ConnectionResetError("peer reset")

        chan = _ResetChannel()
        handle.channel = chan

        with (
            patch.object(index_systemd_parser.select, "select", return_value=([chan], [], [])),
            patch.object(handle, "_reap", return_value=True) as mock_reap,
        ):
            code = handle.wait(2.0)

        self.assertEqual(code, 1)
        self.assertTrue(chan.closed)
        mock_reap.assert_called_once()

    def test_reap_does_not_overwrite_existing_limit_failure_reason(self) -> None:
        handle, _ = self._make_handle(ttl=25.0)
        handle.pending = True
        handle.invocation = "e" * 32
        handle.failure_reason = "limit"
        handle.process = _FakeProcess(returncode=1)

        observation = {
            "ActiveState": "inactive",
            "InvocationID": handle.invocation,
            "Job": "",
            "ControlGroup": "",
            "ActiveEnterTimestampMonotonic": "100",
            "RuntimeMaxUSec": "20s",
            "RootDirectory": index_systemd_parser._ROOTFS,
            "ExecMainCode": "1",
            "ExecMainStatus": "1",
        }
        with (
            patch.object(index_systemd_parser, "_manager_state", return_value=observation),
            patch.object(index_systemd_parser.subprocess, "run"),
        ):
            ok = handle._reap(time.monotonic() + 5.0, 1)

        self.assertTrue(ok)
        self.assertEqual(handle.failure_reason, "limit")

    @unittest.skipIf(sys.platform != "linux", "systemd_parser_launcher requires Linux")
    def test_launcher_rejects_unsafe_dir_lock_or_pending(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp)
            state_dir.chmod(0o755)
            with patch.object(index_systemd_parser, "_STATE", state_dir):
                with self.assertRaisesRegex(UnsafeWorkerConfiguration, "unsafe parser fence directory"):
                    with index_systemd_parser.systemd_parser_launcher(uuid4()):
                        pass

            state_dir.chmod(0o700)
            lock_file = state_dir / "worker.lock"
            lock_file.write_bytes(b"")
            lock_file.chmod(0o644)
            with patch.object(index_systemd_parser, "_STATE", state_dir):
                with self.assertRaisesRegex(UnsafeWorkerConfiguration, "unsafe parser fence lock"):
                    with index_systemd_parser.systemd_parser_launcher(uuid4()):
                        pass

            lock_file.chmod(0o600)
            (state_dir / "parser.pending").write_text("pending\n", encoding="ascii")
            with patch.object(index_systemd_parser, "_STATE", state_dir):
                with self.assertRaisesRegex(UnsafeWorkerConfiguration, "previous parser cleanup unconfirmed"):
                    with index_systemd_parser.systemd_parser_launcher(uuid4()):
                        pass


if __name__ == "__main__":
    unittest.main()
