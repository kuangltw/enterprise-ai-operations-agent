"""合成 checkpoint 單次寫入與唯讀恢復測試。"""

import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from cleanup_checkpoint import encode_checkpoint
from cleanup_container_spec import ExperimentSpec
from cleanup_experiment_ledger import LedgerSnapshot
from cleanup_checkpoint_store import StoreUnavailable, persist_once, recover


@unittest.skipUnless(sys.platform == "linux", "需要原生 Linux 檔案語意")
class CheckpointStoreTest(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory(dir="/tmp"))
        self.path = Path(folder)
        self.fd = os.open(folder, os.O_DIRECTORY | os.O_RDONLY)
        self.addCleanup(os.close, self.fd)
        spec = ExperimentSpec("a" * 32, "engine-local", "sha256:" + "b" * 64)
        snapshot = LedgerSnapshot(spec, "create_pending", 1, 10, 1, None, None)
        self.data = encode_checkpoint(snapshot, "c" * 64)

    def test_pending_record_is_preserved_and_never_authorizes_restart(self):
        persist_once(self.fd, self.data)
        with self.assertRaises(StoreUnavailable):
            persist_once(self.fd, self.data)
        observation = recover(self.fd)
        self.assertEqual(observation.recovery_state, "create_unknown")
        self.assertFalse(observation.resume_authorized)

    def test_file_sync_failure_leaves_store_blocked(self):
        with patch("cleanup_checkpoint_store.os.fsync", side_effect=OSError):
            with self.assertRaises(StoreUnavailable):
                persist_once(self.fd, self.data)
        with self.assertRaises(StoreUnavailable):
            persist_once(self.fd, self.data)
        with self.assertRaises(StoreUnavailable):
            recover(self.fd)

    def test_recovery_rejects_symlink(self):
        alternate = self.path / "alternate"
        alternate.write_bytes(self.data)
        (self.path / "checkpoint").symlink_to(alternate)
        with self.assertRaises(StoreUnavailable):
            recover(self.fd)

    def test_directory_lock_held_by_another_process_blocks_write(self):
        script = (
            "import fcntl, os, sys\n"
            "fd = os.open(sys.argv[1], os.O_RDONLY | os.O_DIRECTORY)\n"
            "fcntl.flock(fd, fcntl.LOCK_EX)\n"
            "print('locked', flush=True)\n"
            "sys.stdin.read()\n"
        )
        with subprocess.Popen(
            [sys.executable, "-I", "-B", "-c", script, str(self.path)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        ) as child:
            try:
                import select
                self.assertTrue(select.select([child.stdout], [], [], 5)[0])
                self.assertEqual(child.stdout.readline(), b"locked\n")
                with self.assertRaises(StoreUnavailable):
                    persist_once(self.fd, self.data)
            finally:
                child.stdin.close()
                try:
                    child.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait(timeout=5)
        persist_once(self.fd, self.data)

    def test_directory_sync_failure_never_allows_second_write(self):
        with patch("cleanup_checkpoint_store.os.fsync", side_effect=[None, OSError]):
            with self.assertRaises(StoreUnavailable):
                persist_once(self.fd, self.data)
        with self.assertRaises(StoreUnavailable):
            persist_once(self.fd, self.data)
        self.assertFalse(recover(self.fd).resume_authorized)

    def test_short_write_and_rename_failure_preserve_pending(self):
        for operation, options in (
            ("write", {"return_value": 1}), ("rename", {"side_effect": OSError}),
        ):
            with self.subTest(operation=operation), tempfile.TemporaryDirectory(dir="/tmp") as folder:
                fd = os.open(folder, os.O_DIRECTORY | os.O_RDONLY)
                try:
                    with patch(f"cleanup_checkpoint_store.os.{operation}", **options):
                        with self.assertRaises(StoreUnavailable):
                            persist_once(fd, self.data)
                    self.assertTrue((Path(folder) / "checkpoint.pending").is_file())
                    with self.assertRaises(StoreUnavailable):
                        recover(fd)
                finally:
                    os.close(fd)

    def test_pending_takes_precedence_over_valid_record(self):
        persist_once(self.fd, self.data)
        (self.path / "checkpoint.pending").touch()
        with self.assertRaises(StoreUnavailable):
            recover(self.fd)

    def test_recovery_rejects_wider_permissions_and_multiple_links(self):
        persist_once(self.fd, self.data)
        record = self.path / "checkpoint"
        record.chmod(0o644)
        with self.assertRaises(StoreUnavailable):
            recover(self.fd)
        record.chmod(0o600)
        os.link(record, self.path / "alias")
        with self.assertRaises(StoreUnavailable):
            recover(self.fd)

    def test_recovery_rejects_malformed_record_without_retaining_cause(self):
        persist_once(self.fd, self.data)
        (self.path / "checkpoint").write_bytes(b"invalid")
        with self.assertRaises(StoreUnavailable) as caught:
            recover(self.fd)
        self.assertIsNone(caught.exception.__context__)

    def test_separate_lock_in_same_process_blocks_write(self):
        import fcntl

        fcntl.flock(self.fd, fcntl.LOCK_EX)
        try:
            with self.assertRaises(StoreUnavailable):
                persist_once(self.fd, self.data)
        finally:
            fcntl.flock(self.fd, fcntl.LOCK_UN)

    def test_unsafe_directory_is_rejected_without_creating_a_record(self):
        self.path.chmod(0o750)
        with self.assertRaises(StoreUnavailable):
            persist_once(self.fd, self.data)
        self.assertEqual(list(self.path.iterdir()), [])

    def test_recovery_rejects_fifo_and_oversized_record(self):
        record = self.path / "checkpoint"
        os.mkfifo(record, 0o600)
        with self.assertRaises(StoreUnavailable):
            recover(self.fd)
        record.unlink()
        record.write_bytes(bytes(4097))
        record.chmod(0o600)
        with self.assertRaises(StoreUnavailable):
            recover(self.fd)

    def test_short_read_does_not_produce_recovery_observation(self):
        persist_once(self.fd, self.data)
        with patch("cleanup_checkpoint_store.os.read", return_value=b""):
            with self.assertRaises(StoreUnavailable):
                recover(self.fd)
