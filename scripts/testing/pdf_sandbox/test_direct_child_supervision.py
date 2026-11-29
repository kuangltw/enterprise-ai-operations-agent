"""以獨立 Linux 程序驗證 Broker 消失後的合成子程序回收。"""

import os
from pathlib import Path
import select
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from direct_child_supervision import supervise_once


def _supervisor_peer(control_fd, directory_fd, ready_fd, release_fd, deadline):
    real_popen = subprocess.Popen

    def delay_reply(*args, **kwargs):
        child = real_popen(*args, **kwargs)
        # 真 Popen 已返回測試替身。通知外層後等到 Broker 已被終止。
        try:
            os.write(ready_fd, str(child.pid).encode("ascii"))
            if select.select([release_fd], [], [], 3)[0]:
                os.read(release_fd, 1)
        except OSError:
            pass
        return child

    with socket.socket(fileno=control_fd) as control, patch.object(subprocess, "Popen", delay_reply):
        print(supervise_once(control, directory_fd, deadline), flush=True)


@unittest.skipUnless(sys.platform == "linux" and hasattr(os, "pidfd_open"), "需要 Linux pidfd")
class DirectChildSupervisionTest(unittest.TestCase):
    def setUp(self):
        self.folder = Path(tempfile.mkdtemp(prefix="direct-child-supervision-", dir="/tmp"))
        self.preserve_scope = False
        self.addCleanup(self._cleanup_scope)
        self.directory = os.open(self.folder, os.O_RDONLY | os.O_DIRECTORY)
        self.addCleanup(os.close, self.directory)

    def _cleanup_scope(self):
        if self.preserve_scope:
            print(f"保留清理未確認的測試目錄：{self.folder}", file=sys.stderr)
        else:
            self.assertEqual(self.folder.resolve().parent, Path("/tmp").resolve())
            shutil.rmtree(self.folder)

    def test_disconnect_before_request_does_not_create_intent(self):
        parent, broker = socket.socketpair(type=socket.SOCK_SEQPACKET)
        with parent:
            broker.close()
            with patch.object(subprocess, "Popen") as spawn:
                self.assertEqual(supervise_once(parent, self.directory, time.monotonic() + 2), "blocked")
            spawn.assert_not_called()
        self.assertEqual(list(self.folder.iterdir()), [])

    def test_existing_intent_cannot_spawn_second_child(self):
        (self.folder / "direct-child.pending").touch()
        parent, broker = socket.socketpair(type=socket.SOCK_SEQPACKET)
        with parent, broker:
            broker.sendall(b"S")
            with patch.object(subprocess, "Popen") as spawn:
                self.assertEqual(supervise_once(parent, self.directory, time.monotonic() + 2), "blocked")
            spawn.assert_not_called()

    def test_failed_intent_sync_leaves_marker_and_blocks_spawn(self):
        for operation, side_effect in (
            ("fsync", [OSError]),
            ("fsync", [None, OSError]),
            ("write", [0]),
        ):
            with self.subTest(operation=operation, failure=side_effect):
                with tempfile.TemporaryDirectory(dir=self.folder) as scope:
                    directory = os.open(scope, os.O_RDONLY | os.O_DIRECTORY)
                    parent, broker = socket.socketpair(type=socket.SOCK_SEQPACKET)
                    try:
                        with parent, broker:
                            broker.sendall(b"S")
                            with (
                                patch(f"cleanup_checkpoint_store.os.{operation}", side_effect=side_effect),
                                patch.object(subprocess, "Popen") as spawn,
                            ):
                                self.assertEqual(supervise_once(parent, directory, time.monotonic() + 2), "blocked")
                            spawn.assert_not_called()
                        self.assertTrue((Path(scope) / "direct-child.pending").is_file())
                    finally:
                        os.close(directory)

    def test_deadline_reaps_child_even_if_broker_remains_connected(self):
        parent, broker = socket.socketpair(type=socket.SOCK_SEQPACKET)
        with parent, broker:
            broker.sendall(b"S")
            self.preserve_scope = True
            self.assertEqual(supervise_once(parent, self.directory, time.monotonic() + 1), "deadline_reaped")
            self.preserve_scope = False

    def test_duplicate_frames_block_spawn_and_keep_pending(self):
        parent, broker = socket.socketpair(type=socket.SOCK_SEQPACKET)
        with parent, broker:
            broker.sendall(b"S")
            broker.sendall(b"S")
            with patch.object(subprocess, "Popen") as spawn:
                self.assertEqual(supervise_once(parent, self.directory, time.monotonic() + 2), "blocked")
            spawn.assert_not_called()
        self.assertTrue((self.folder / "direct-child.pending").is_file())

    def test_unconfirmed_child_identity_keeps_pending(self):
        parent, broker = socket.socketpair(type=socket.SOCK_SEQPACKET)
        with parent, broker:
            broker.sendall(b"S")
            with patch("direct_child_supervision.DirectChildSupervisor") as supervisor:
                child = supervisor.return_value
                child.start.return_value = False
                self.assertEqual(
                    supervise_once(parent, self.directory, time.monotonic() + 2), "cleanup_unknown",
                )
                child.request_stop.assert_not_called()
        self.assertTrue((self.folder / "direct-child.pending").is_file())

    def test_supervisor_reaps_owned_child_after_broker_dies_during_start(self):
        deadline = time.monotonic() + 8
        parent, broker = socket.socketpair(type=socket.SOCK_SEQPACKET)
        ready_read, ready_write = os.pipe()
        release_read, release_write = os.pipe()
        for fd in (ready_read, ready_write, release_read, release_write):
            self.addCleanup(os.close, fd)
        self.preserve_scope = True
        with parent, broker, subprocess.Popen(
            [sys.executable, "-B", __file__, "supervise", str(parent.fileno()), str(self.directory),
             str(ready_write), str(release_read), str(deadline)],
            pass_fds=(parent.fileno(), self.directory, ready_write, release_read),
            stdout=subprocess.PIPE,
        ) as supervisor:
            parent.close()
            with subprocess.Popen(
                [sys.executable, "-I", "-B", "-c",
                 "import socket, sys, time; s=socket.socket(fileno=int(sys.argv[1]));"
                 "s.sendall(b'S'); time.sleep(10)", str(broker.fileno())],
                pass_fds=(broker.fileno(),),
            ) as broker_process:
                broker.close()
                try:
                    self.assertTrue(select.select([ready_read], [], [], 3)[0])
                    child_pid = int(os.read(ready_read, 32))
                    child_fd = os.pidfd_open(child_pid)
                    self.addCleanup(os.close, child_fd)
                    self.assertEqual(select.select([child_fd], [], [], 0)[0], [])
                    self.assertEqual(
                        (self.folder / "direct-child.pending").read_bytes(),
                        b"synthetic-direct-child/v1:pending\n",
                    )
                    broker_process.kill()
                    self.assertEqual(broker_process.wait(2), -9)
                    self.assertIsNone(supervisor.poll())
                finally:
                    if broker_process.poll() is None:
                        broker_process.kill()
                    os.write(release_write, b"1")
            try:
                output, _ = supervisor.communicate(timeout=6)
            except subprocess.TimeoutExpired:
                supervisor.kill()
                supervisor.communicate(timeout=2)
                raise
            self.assertEqual(supervisor.returncode, 0)
            self.assertEqual(output.strip(), b"control_closed_or_empty_reaped")
            self.assertTrue(select.select([child_fd], [], [], 0)[0])
            self.assertLess(time.monotonic(), deadline)
        self.assertTrue((self.folder / "direct-child.pending").is_file())
        self.preserve_scope = False


if __name__ == "__main__" and sys.argv[1:2] == ["supervise"]:
    _supervisor_peer(*map(int, sys.argv[2:6]), float(sys.argv[6]))
