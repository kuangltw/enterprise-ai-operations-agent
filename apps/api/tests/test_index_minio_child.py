"""下載子程序入口的有界、一次性放行測試。"""

import json
import os
import select
import signal
import sys
import time
import unittest
from unittest.mock import Mock, patch
from threading import Thread

from src.document_index_launchers import _GatedMinioFetch
from src.document_index_worker import StorageConfig

from src.index_minio_child import MAX_ACTIVATION_BYTES, _activate, _arm_parent_death, main


class IndexMinioChildTest(unittest.TestCase):
    def test_failed_parent_guard_never_opens_gate_or_downloads(self):
        with (patch("src.index_minio_child.sys.argv", ["child", "3", "nonce", "10", "100", "/tmp", "42"]),
              patch("src.index_minio_child._arm_parent_death", return_value=False),
              patch("src.index_minio_child._activate") as activate,
              patch("src.index_minio_child._download") as download):
            self.assertEqual(main(), 1)
        activate.assert_not_called()
        download.assert_not_called()

    @unittest.skipUnless(sys.platform == "linux", "Linux prctl required")
    def test_armed_child_exits_when_its_parent_dies(self):
        read_fd, write_fd = os.pipe()
        parent = os.fork()
        if parent == 0:
            os.close(read_fd)
            child = os.fork()
            if child == 0:
                if not _arm_parent_death(os.getppid()):
                    os._exit(2)
                os.write(write_fd, b"ready")
                while True:
                    signal.pause()
            os.close(write_fd)
            while True:
                signal.pause()
        os.close(write_fd)
        try:
            self.assertTrue(select.select([read_fd], [], [], 5)[0])
            self.assertEqual(os.read(read_fd, 5), b"ready")
            os.kill(parent, signal.SIGKILL)
            os.waitpid(parent, 0)
            parent = None
            self.assertTrue(select.select([read_fd], [], [], 5)[0])
            self.assertEqual(os.read(read_fd, 1), b"")
        finally:
            if parent is not None:
                os.kill(parent, signal.SIGKILL)
                os.waitpid(parent, 0)
            os.close(read_fd)

    def test_parent_death_guard_rejects_parent_change_or_prctl_failure(self):
        for result, parents in ((-1, (42,)), (0, (42, 1)), (0, (1,))):
            with self.subTest(result=result, parents=parents):
                prctl = Mock(return_value=result)
                with (patch("src.index_minio_child.os.getppid", side_effect=parents),
                      patch("src.index_minio_child.signal.SIGKILL", 9, create=True)):
                    self.assertFalse(_arm_parent_death(42, prctl=prctl))

    def test_parent_death_guard_arms_before_accepting_matching_parent(self):
        prctl = Mock(return_value=0)
        with (patch("src.index_minio_child.os.getppid", side_effect=(42, 42)),
              patch("src.index_minio_child.signal.SIGKILL", 9, create=True)):
            self.assertTrue(_arm_parent_death(42, prctl=prctl))
        prctl.assert_called_once_with(1, 9, 0, 0, 0)

    def test_deadline_passed_during_encoding_sends_no_credentials(self):
        handle = object.__new__(_GatedMinioFetch)
        handle._ready = True
        handle._sent = False
        handle._deadline = 2.0
        handle._challenge = "a" * 32
        handle._credentials = (StorageConfig(
            endpoint="127.0.0.1:1", bucket="synthetic",
            access_key="synthetic-access", secret_key="synthetic-value",
        ), "synthetic-key")
        handle._channel = Mock()
        with patch("src.document_index_launchers.time.monotonic", side_effect=[1.0, 2.0]):
            with self.assertRaises(TimeoutError):
                handle.activate()
        handle._channel.send.assert_not_called()
        handle._channel.close.assert_called_once()
        self.assertIsNone(handle._credentials)

    def test_reader_start_failure_closes_gate_before_any_credentials_are_sent(self):
        config = StorageConfig(
            endpoint="127.0.0.1:1", bucket="synthetic",
            access_key="synthetic-access", secret_key="synthetic-value",
        )
        parent, child = Mock(), Mock()
        with (
            patch("src.document_index_launchers.sys.platform", "linux"),
            patch("src.document_index_launchers.importlib.util.find_spec", return_value=Mock(origin=__file__)),
            patch("src.document_index_launchers.socket.socketpair", return_value=(parent, child)),
            patch("src.document_index_launchers.subprocess.Popen") as popen,
            patch("src.document_index_launchers.threading.Thread") as reader,
        ):
            child.fileno.return_value = 42
            reader.return_value.start.side_effect = RuntimeError("synthetic reader failure")
            with self.assertRaisesRegex(RuntimeError, "synthetic reader failure"):
                _GatedMinioFetch(config, "synthetic-key", time.monotonic() + 2)
            self.assertEqual(popen.call_args.kwargs["env"], {})
            self.assertNotIn(config.secret_key, " ".join(popen.call_args.args[0]))
        parent.send.assert_not_called()
        parent.close.assert_called_once()
        child.close.assert_called_once()
        popen.return_value.wait.assert_called_once_with(timeout=1.0)

    def test_partial_or_blocked_send_is_never_retried(self):
        for failure in (BlockingIOError(), OSError(), 1):
            with self.subTest(failure=type(failure)):
                handle = object.__new__(_GatedMinioFetch)
                handle._ready = True
                handle._sent = False
                handle._deadline = time.monotonic() + 2
                handle._challenge = "a" * 32
                handle._credentials = (StorageConfig(
                    endpoint="127.0.0.1:1", bucket="synthetic",
                    access_key="synthetic-access", secret_key="synthetic-value",
                ), "synthetic-key")
                handle._channel = Mock()
                if isinstance(failure, OSError):
                    handle._channel.send.side_effect = failure
                else:
                    handle._channel.send.return_value = failure
                for _ in range(2):
                    with self.assertRaisesRegex(RuntimeError, "download activation rejected") as caught:
                        handle.activate()
                    self.assertIsNone(caught.exception.__context__)
                handle._channel.send.assert_called_once()
                handle._channel.close.assert_called_once()
                self.assertIsNone(handle._credentials)

    def test_unfinished_output_reader_keeps_buffer_until_confirmed_cleanup(self):
        handle = object.__new__(_GatedMinioFetch)
        handle._credentials = None
        handle._channel = Mock()
        handle._proc = Mock()
        handle._proc.poll.return_value = 0
        handle._reader = Mock(spec=Thread)
        handle._reader.is_alive.return_value = True
        handle._buffer = bytearray(b"synthetic")
        with self.assertRaisesRegex(RuntimeError, "download cleanup unconfirmed"):
            handle.discard()
        self.assertEqual(handle._buffer, bytearray(b"synthetic"))
        handle._reader.is_alive.return_value = False
        handle.discard()
        self.assertEqual(handle._buffer, bytearray())

    def test_rejects_unbound_or_truncated_activation(self):
        frame = {
            "challenge": "a" * 32, "key": "synthetic-key", "endpoint": "127.0.0.1:1",
            "bucket": "synthetic", "access_key": "synthetic-access",
            "secret_key": "synthetic-value", "region": "us-east-1", "secure": False,
        }
        valid = json.dumps({**frame, "challenge": "b" * 32}).encode()
        duplicate = valid.replace(b'"challenge":', b'"challenge": "x", "challenge":', 1)
        wrong_type = json.dumps({**frame, "challenge": "b" * 32, "secure": 1}).encode()
        for raw in (b"", b"x" * (MAX_ACTIVATION_BYTES + 1), json.dumps(frame).encode(),
                    valid[:-3], duplicate, wrong_type):
            with self.subTest(size=len(raw)):
                channel = Mock()
                channel.recv.return_value = raw
                self.assertIsNone(_activate(channel, "b" * 32, time.monotonic() + 2))
                channel.recv.assert_called_once_with(MAX_ACTIVATION_BYTES + 1)

    def test_expired_child_sends_no_readiness_and_accepts_no_data(self):
        channel = Mock()
        self.assertIsNone(_activate(channel, "a" * 32, time.monotonic() - 1))
        channel.sendall.assert_not_called()
        channel.recv.assert_not_called()
