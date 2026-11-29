"""儲存能力探針的預設拒絕、ext4 雙重驗證與完整生命週期純模擬測試。"""

import builtins
import ctypes
import errno
import io
import os
import stat
import subprocess
import sys
import unittest
from unittest.mock import Mock, call, patch

import storage_capability_probe as subject


def _stat_info(*, mode, uid=1000, gid=1000, dev=10, ino=100, nlink=1):
    return Mock(
        st_mode=mode,
        st_uid=uid,
        st_gid=gid,
        st_dev=dev,
        st_ino=ino,
        st_nlink=nlink,
    )


class StorageProbeTest(unittest.TestCase):
    def test_import_has_no_filesystem_or_process_side_effects(self):
        import importlib.util

        spec = importlib.util.spec_from_file_location("isolated_storage_probe", subject.__file__)
        module = importlib.util.module_from_spec(spec)
        with patch.object(os, "open", side_effect=AssertionError("open during import")), \
             patch.object(os, "stat", side_effect=AssertionError("stat during import")), \
             patch.object(os, "lstat", side_effect=AssertionError("lstat during import")), \
             patch.object(os, "mkdir", side_effect=AssertionError("mkdir during import")), \
             patch.object(os, "unlink", side_effect=AssertionError("unlink during import")), \
             patch.object(subprocess, "Popen", side_effect=AssertionError("process during import")), \
             patch.object(ctypes, "CDLL", side_effect=AssertionError("CDLL during import")):
            spec.loader.exec_module(module)
        self.assertNotIn("DirectChildSupervisor", module.__dict__)
        self.assertNotIn("cleanup_experiment", module.__dict__)

    def test_default_cli_does_not_run_probe(self):
        with patch.object(subject, "run_probe", side_effect=AssertionError("probe invoked")) as probe:
            rc = subject.main([])
            probe.assert_not_called()
            self.assertEqual(rc, 0)

    def test_root_mismatched_uid_gid_and_platform_rejected_without_mkdir(self):
        for real_uid, effective_uid, real_gid, effective_gid in (
            (0, 0, 0, 0),
            (1000, 0, 1000, 1000),
            (0, 1000, 1000, 1000),
            (1000, 1001, 1000, 1000),
            (1000, 1000, 0, 0),
            (1000, 1000, 1000, 1001),
        ):
            with self.subTest(uid=(real_uid, effective_uid), gid=(real_gid, effective_gid)), \
                 patch.object(subject.os, "getuid", return_value=real_uid), \
                 patch.object(subject.os, "geteuid", return_value=effective_uid), \
                 patch.object(subject.os, "getgid", return_value=real_gid), \
                 patch.object(subject.os, "getegid", return_value=effective_gid), \
                 patch.object(subject.os, "mkdir") as mkdir:
                with self.assertRaises(subject.ProbeError):
                    subject._preflight()
                mkdir.assert_not_called()

        for plat, mach in (("win32", "x86_64"), ("linux", "aarch64")):
            with self.subTest(plat=plat, mach=mach), \
                 patch.object(subject.os, "getuid", return_value=1000), \
                 patch.object(subject.os, "geteuid", return_value=1000), \
                 patch.object(subject.os, "getgid", return_value=1000), \
                 patch.object(subject.os, "getegid", return_value=1000), \
                 patch.object(subject.os, "getresuid", return_value=(1000, 1000, 1000)), \
                 patch.object(subject.sys, "platform", plat), \
                 patch.object(subject.platform, "machine", return_value=mach), \
                 patch.object(subject.os, "mkdir") as mkdir:
                with self.assertRaises(subject.ProbeError):
                    subject._preflight()
                mkdir.assert_not_called()

    def test_preflight_rejects_untrusted_paths_acl_or_filesystem_without_mkdir(self):
        root = _stat_info(mode=stat.S_IFDIR | 0o755, uid=0, gid=0, dev=1, ino=10)
        tmp = _stat_info(mode=stat.S_IFDIR | 0o1777, uid=0, gid=0, dev=1, ino=11)
        bad_root_owner = _stat_info(mode=stat.S_IFDIR | 0o755, uid=1000, gid=0, dev=1, ino=10)
        bad_root_gid = _stat_info(mode=stat.S_IFDIR | 0o755, uid=0, gid=1000, dev=1, ino=10)
        bad_root_mode = _stat_info(mode=stat.S_IFDIR | 0o775, uid=0, gid=0, dev=1, ino=10)
        bad_root_symlink = _stat_info(mode=stat.S_IFLNK | 0o755, uid=0, gid=0, dev=1, ino=10)
        bad_tmp_owner = _stat_info(mode=stat.S_IFDIR | 0o1777, uid=1000, gid=0, dev=1, ino=11)
        bad_tmp_mode = _stat_info(mode=stat.S_IFDIR | 0o777, uid=0, gid=0, dev=1, ino=11)
        not_directory = _stat_info(mode=stat.S_IFLNK | 0o777, uid=0, gid=0, dev=1, ino=11)

        def acl_default_only(fd, name):
            if name == "system.posix_acl_access":
                raise OSError(errno.ENODATA, "absent")
            return b"synthetic-default-acl"

        for failure in (
            "baseline", "root_owner", "root_gid", "root_mode", "root_symlink",
            "tmp_owner", "tmp_mode", "tmp_symlink", "open_root", "open_tmp",
            "acl_present", "acl_default_only", "acl_unknown", "fstype_false", "mountinfo_oserror",
        ):
            with self.subTest(failure=failure), \
                 patch.object(subject.os, "getuid", return_value=1000), \
                 patch.object(subject.os, "geteuid", return_value=1000), \
                 patch.object(subject.os, "getgid", return_value=1000), \
                 patch.object(subject.os, "getegid", return_value=1000), \
                 patch.object(subject.os, "getresuid", return_value=(1000, 1000, 1000)), \
                 patch.object(subject.sys, "platform", "linux"), \
                 patch.object(subject.platform, "machine", return_value="x86_64"), \
                 patch.object(subject.os, "open", side_effect=[101, 102]) as opened, \
                 patch.object(subject.os, "fstat", side_effect=[root, tmp]) as fstat, \
                 patch.object(subject.os, "getxattr", side_effect=OSError(errno.ENODATA, "absent")) as xattr, \
                 patch.object(subject, "_verify_ext4", return_value=True) as filesystem, \
                 patch.object(subject.os, "close") as close, \
                 patch.object(subject.os, "mkdir") as mkdir:
                if failure == "root_owner":
                    fstat.side_effect = [bad_root_owner, tmp]
                elif failure == "root_gid":
                    fstat.side_effect = [bad_root_gid, tmp]
                elif failure == "root_mode":
                    fstat.side_effect = [bad_root_mode, tmp]
                elif failure == "root_symlink":
                    fstat.side_effect = [bad_root_symlink, tmp]
                elif failure == "tmp_owner":
                    fstat.side_effect = [root, bad_tmp_owner]
                elif failure == "tmp_mode":
                    fstat.side_effect = [root, bad_tmp_mode]
                elif failure == "tmp_symlink":
                    fstat.side_effect = [root, not_directory]
                elif failure == "open_root":
                    opened.side_effect = OSError("synthetic-secret")
                elif failure == "open_tmp":
                    opened.side_effect = [101, OSError("synthetic-secret")]
                elif failure == "acl_present":
                    xattr.side_effect = None
                    xattr.return_value = b"synthetic-acl"
                elif failure == "acl_default_only":
                    xattr.side_effect = acl_default_only
                elif failure == "acl_unknown":
                    xattr.side_effect = OSError(errno.EACCES, "synthetic-secret")
                elif failure == "fstype_false":
                    filesystem.return_value = False
                elif failure == "mountinfo_oserror":
                    filesystem.side_effect = OSError(errno.EIO, "synthetic-secret")

                if failure == "baseline":
                    self.assertEqual(subject._preflight(), (101, 102))
                    mkdir.assert_not_called()
                    close.assert_not_called()  # 成功後由呼叫端持有並關閉。
                    continue

                with self.assertRaises(subject.ProbeError) as raised:
                    subject._preflight()
                self.assertNotIn("synthetic-secret", str(raised.exception))
                self.assertIsNone(raised.exception.__context__)
                self.assertIsNone(raised.exception.__cause__)
                mkdir.assert_not_called()
                # 每個成功開啟的 fd 至多關閉一次，且絕不嘗試關閉其他 fd。
                self.assertLessEqual(close.call_args_list.count(call(101)), 1)
                self.assertLessEqual(close.call_args_list.count(call(102)), 1)
                if failure != "open_root":
                    self.assertIn(call(101), close.call_args_list)
                for item in close.call_args_list:
                    self.assertIn(item, (call(101), call(102)))

    def test_verify_ext4_positive_and_negative_cases(self):
        dev_root = os.makedev(8, 16)
        dev_tmp = os.makedev(8, 32)
        root_stat = _stat_info(mode=stat.S_IFDIR | 0o755, uid=0, gid=0, dev=dev_root, ino=2)
        tmp_stat_same = _stat_info(mode=stat.S_IFDIR | 0o1777, uid=0, gid=0, dev=dev_root, ino=3)
        tmp_stat_sep = _stat_info(mode=stat.S_IFDIR | 0o1777, uid=0, gid=0, dev=dev_tmp, ino=4)

        valid_single = b"22 1 8:16 / / rw,relatime - ext4 /dev/sdb rw\n"
        valid_split = (
            b"22 1 8:16 / / rw,relatime - ext4 /dev/sdb rw\n"
            b"25 22 8:32 / /tmp rw,nosuid,nodev - ext4 /dev/sdc rw\n"
        )
        ext2_line = b"22 1 8:16 / / rw,relatime - ext2 /dev/sdb rw\n"
        ext3_line = b"22 1 8:16 / / rw,relatime - ext3 /dev/sdb rw\n"
        wrong_dev = b"22 1 8:99 / / rw,relatime - ext4 /dev/sdb rw\n"
        duplicate_root = valid_single + valid_single
        duplicate_tmp = valid_split + b"26 22 8:32 / /tmp rw - ext4 /dev/sdc rw\n"
        no_root = b"25 22 8:32 / /tmp rw - ext4 /dev/sdc rw\n"
        malformed = b"22 1 8:16 / / rw\n"

        # 合法單一掛載與獨立 /tmp 掛載皆應通過
        with patch.object(subject, "_fstatfs_magic", return_value=0xEF53), \
             patch.object(subject, "_read_proc_mountinfo", return_value=valid_single), \
             patch.object(subject.os, "fstat", side_effect=[root_stat, tmp_stat_same]):
            self.assertTrue(subject._verify_ext4(101, 102))

        with patch.object(subject, "_fstatfs_magic", return_value=0xEF53), \
             patch.object(subject, "_read_proc_mountinfo", return_value=valid_split), \
             patch.object(subject.os, "fstat", side_effect=[root_stat, tmp_stat_sep]):
            self.assertTrue(subject._verify_ext4(101, 102))

        # fstatfs 失敗或 magic 非 0xEF53
        for bad_magic in (None, 0x01021994, 0x9FA0):
            with self.subTest(bad_magic=bad_magic), \
                 patch.object(subject, "_fstatfs_magic", return_value=bad_magic):
                self.assertFalse(subject._verify_ext4(101, 102))

        # 各種 mountinfo 負向情境
        for label, mount_data in (
            ("none_too_large", None),
            ("ext2", ext2_line),
            ("ext3", ext3_line),
            ("wrong_dev", wrong_dev),
            ("duplicate_root", duplicate_root),
            ("duplicate_tmp", duplicate_tmp),
            ("no_root", no_root),
            ("malformed", malformed),
        ):
            with self.subTest(label=label), \
                 patch.object(subject, "_fstatfs_magic", return_value=0xEF53), \
                 patch.object(subject, "_read_proc_mountinfo", return_value=mount_data), \
                 patch.object(subject.os, "fstat", side_effect=[root_stat, tmp_stat_sep if "tmp" in label else tmp_stat_same]):
                self.assertFalse(subject._verify_ext4(101, 102))

    def test_read_proc_mountinfo_verifies_procfs_magic_regular_file_and_size_limit(self):
        reg_stat = _stat_info(mode=stat.S_IFREG | 0o444, uid=0, gid=0, dev=5, ino=1)
        fifo_stat = _stat_info(mode=stat.S_IFIFO | 0o600, uid=0, gid=0, dev=5, ino=1)

        # 非 regular file 拒絕
        with patch.object(subject.os, "open", return_value=55), \
             patch.object(subject.os, "fstat", return_value=fifo_stat), \
             patch.object(subject.os, "close") as close:
            self.assertIsNone(subject._read_proc_mountinfo())
            close.assert_called_once_with(55)

        # 非 PROC_SUPER_MAGIC 拒絕
        with patch.object(subject.os, "open", return_value=55), \
             patch.object(subject.os, "fstat", return_value=reg_stat), \
             patch.object(subject, "_fstatfs_magic", return_value=0xEF53), \
             patch.object(subject.os, "close") as close:
            self.assertIsNone(subject._read_proc_mountinfo())
            close.assert_called_once_with(55)

        # 超過 1 MiB 上限拒絕
        with patch.object(subject.os, "open", return_value=55), \
             patch.object(subject.os, "fstat", return_value=reg_stat), \
             patch.object(subject, "_fstatfs_magic", return_value=0x9FA0), \
             patch.object(subject.os, "read", side_effect=[b"a" * 1048577]), \
             patch.object(subject.os, "close") as close:
            self.assertIsNone(subject._read_proc_mountinfo())
            close.assert_called_once_with(55)

    def _run_probe_harness(
        self,
        *,
        child_results=((True, True), (True, True)),
        read_payloads=(b"synthetic B", b"synthetic A"),
        write_lengths=(len(b"synthetic A"), len(b"synthetic B")),
        close_fail_fds=(),
        unlink_side_effect=None,
        rmdir_side_effect=None,
        replace_side_effect=None,
        cleanup_dir_changed=False,
        cleanup_file_changed=False,
        dup_open_succeeds=False,
    ):
        root_fd, tmp_fd, dir_fd = 10, 11, 12
        lock_fd, old_fd, new_fd, current_fd, dup_fd = 20, 21, 22, 23, 24

        tmp_info = _stat_info(mode=stat.S_IFDIR | 0o1777, uid=0, gid=0, dev=8, ino=2)
        dir_info = _stat_info(mode=stat.S_IFDIR | 0o700, uid=1000, gid=1000, dev=8, ino=100)
        dir_info_changed = _stat_info(mode=stat.S_IFDIR | 0o700, uid=1000, gid=1000, dev=8, ino=999)
        lock_info = _stat_info(mode=stat.S_IFREG | 0o600, uid=1000, gid=1000, dev=8, ino=201)
        old_info = _stat_info(mode=stat.S_IFREG | 0o600, uid=1000, gid=1000, dev=8, ino=202)
        new_info = _stat_info(mode=stat.S_IFREG | 0o600, uid=1000, gid=1000, dev=8, ino=203)
        file_changed = _stat_info(mode=stat.S_IFREG | 0o600, uid=1000, gid=1000, dev=8, ino=888)

        open_seq = [dir_fd, lock_fd]
        if dup_open_succeeds:
            open_seq.append(dup_fd)
        else:
            open_seq.append(FileExistsError("exists"))
        open_seq.extend([old_fd, new_fd, current_fd])
        open_iter = iter(open_seq)

        def fake_open(path, flags, mode=0o777, dir_fd=None):
            nxt = next(open_iter)
            if isinstance(nxt, BaseException):
                raise nxt
            return nxt

        def fake_fstat(fd):
            mapping = {
                tmp_fd: tmp_info,
                dir_fd: dir_info,
                lock_fd: lock_info,
                old_fd: old_info,
                new_fd: new_info,
                current_fd: new_info,
            }
            return mapping[fd]

        stat_calls = {"cleanup_dir_seen": 0, "cleanup_file_seen": 0}

        def fake_stat(name, dir_fd=None, follow_symlinks=True):
            if name.startswith("codex-storage-probe-"):
                stat_calls["cleanup_dir_seen"] += 1
                if cleanup_dir_changed and stat_calls["cleanup_dir_seen"] >= 2:
                    return dir_info_changed
                return dir_info
            if name == "writer.lock":
                if cleanup_file_changed and stat_calls["cleanup_dir_seen"] >= 2:
                    return file_changed
                return lock_info
            if name == "record.json":
                return new_info if replaced_flag[0] else old_info
            if name == "record.tmp":
                return new_info
            raise AssertionError(f"unexpected stat {name}")

        created_files_seen = set()
        replaced_flag = [False]
        events = []

        def tracked_open(path, flags, mode=0o777, dir_fd=None):
            res = fake_open(path, flags, mode, dir_fd=dir_fd)
            if path in ("writer.lock", "record.json", "record.tmp"):
                created_files_seen.add(path)
            return res

        def tracked_replace(src, dst, src_dir_fd=None, dst_dir_fd=None):
            if replace_side_effect is not None:
                raise replace_side_effect
            replaced_flag[0] = True
            events.append(("replace", src, dst))

        def tracked_unlink(key, dir_fd=None):
            if unlink_side_effect is not None:
                raise unlink_side_effect
            events.append(("unlink", key))

        def tracked_rmdir(name, dir_fd=None):
            if rmdir_side_effect is not None:
                raise rmdir_side_effect
            events.append(("rmdir", name))

        def tracked_close(fd):
            events.append(("close", fd))
            if fd in close_fail_fds:
                raise OSError(errno.EIO, "synthetic-secret")

        with patch.object(subject, "_preflight", return_value=(root_fd, tmp_fd)), \
             patch.object(subject.os, "getuid", return_value=1000), \
             patch.object(subject.secrets, "token_hex", return_value="0123456789abcdef0123456789abcdef"), \
             patch.object(subject.os, "mkdir") as mkdir, \
             patch.object(subject.os, "open", side_effect=tracked_open), \
             patch.object(subject.os, "fstat", side_effect=fake_fstat), \
             patch.object(subject.os, "stat", side_effect=fake_stat), \
             patch.object(subject, "_acl_absent", return_value=True), \
             patch.object(subject.fcntl, "flock") as flock, \
             patch.object(subject, "_child_lock_test", side_effect=list(child_results)) as child_test, \
             patch.object(subject.os, "write", side_effect=list(write_lengths)), \
             patch.object(subject.os, "fsync", side_effect=lambda fd: events.append(("fsync", fd))), \
             patch.object(subject.os, "replace", side_effect=tracked_replace), \
             patch.object(subject.os, "read", side_effect=list(read_payloads)), \
             patch.object(subject.os, "lseek"), \
             patch.object(subject.os, "unlink", side_effect=tracked_unlink), \
             patch.object(subject.os, "rmdir", side_effect=tracked_rmdir), \
             patch.object(subject.os, "close", side_effect=tracked_close):
            result = subject.run_probe()
            return result, events, mkdir, flock, child_test

    def test_run_probe_happy_path_and_strict_cleanup_order(self):
        result, events, mkdir, flock, child_test = self._run_probe_harness()
        self.assertEqual(
            result,
            {
                "probe_outcome": "passed",
                "probe_reason": None,
                "cleanup_outcome": "complete",
                "cleanup_reason": None,
                "artifact": None,
            },
        )
        mkdir.assert_called_once_with("codex-storage-probe-0123456789abcdef0123456789abcdef", 0o700, dir_fd=11)
        self.assertEqual(child_test.call_count, 2)
        # 驗證清理與關檔順序：檔案 fd 先關閉 -> unlink -> rmdir -> directory_fd -> tmp_fd -> root_fd
        unlink_idx = min(i for i, e in enumerate(events) if e[0] == "unlink")
        rmdir_idx = next(i for i, e in enumerate(events) if e[0] == "rmdir")
        close_dir_idx = events.index(("close", 12))
        close_tmp_idx = events.index(("close", 11))
        close_root_idx = events.index(("close", 10))
        self.assertLess(unlink_idx, rmdir_idx)
        self.assertLess(rmdir_idx, close_dir_idx)
        self.assertLess(close_dir_idx, close_tmp_idx)
        self.assertLess(close_tmp_idx, close_root_idx)
        # 每個 fd 僅關閉一次
        for fd in (23, 22, 21, 20, 12, 11, 10):
            self.assertEqual(events.count(("close", fd)), 1)

    def test_child_lock_test_fast_exit_race_and_unconfirmed_reap(self):
        import cleanup_experiment

        sup_unconfirmed = Mock(state="unconfirmed", returncode=0)
        sup_unconfirmed.start.return_value = False
        sup_unconfirmed.reap.return_value = False

        with patch.object(cleanup_experiment, "DirectChildSupervisor", return_value=sup_unconfirmed):
            ok, confirmed = subject._child_lock_test(12, Mock(st_dev=8, st_ino=201), "blocked")
        self.assertFalse(ok)
        self.assertFalse(confirmed)
        sup_unconfirmed.reap.assert_called_once_with(timeout=5)
        call_kwargs = sup_unconfirmed.start.call_args.kwargs
        self.assertEqual(call_kwargs["cwd"], "/")
        self.assertEqual(call_kwargs["pass_fds"], (12,))
        self.assertTrue(call_kwargs["close_fds"])
        self.assertEqual(call_kwargs["env"], {"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"})
        self.assertEqual(call_kwargs["stdin"], subprocess.DEVNULL)

        # 快速退出競態：start() 回 False，但經過 reap(5) 後 state == "closed"
        sup_closed = Mock(state="unconfirmed", returncode=0)
        sup_closed.start.return_value = False

        def mark_closed(*, timeout):
            sup_closed.state = "closed"
            return True

        sup_closed.reap.side_effect = mark_closed
        with patch.object(cleanup_experiment, "DirectChildSupervisor", return_value=sup_closed):
            ok, confirmed = subject._child_lock_test(12, Mock(st_dev=8, st_ino=201), "blocked")
        self.assertFalse(ok)
        self.assertTrue(confirmed)

        # started=True 但 reap(5) 逾時失敗
        sup_timeout = Mock(state="running", returncode=None)
        sup_timeout.start.return_value = True
        sup_timeout.reap.return_value = False
        with patch.object(cleanup_experiment, "DirectChildSupervisor", return_value=sup_timeout):
            ok, confirmed = subject._child_lock_test(12, Mock(st_dev=8, st_ino=201), "blocked")
        self.assertFalse(ok)
        self.assertFalse(confirmed)

    def test_run_probe_failure_paths_cleanup_separation_and_no_retry(self):
        # 1. probe_ok=True 但單一檔案 fd close 失敗 -> 不重試、不刪檔、probe_outcome="passed", cleanup_outcome="unknown"
        result, events, *_ = self._run_probe_harness(close_fail_fds=(22,))
        self.assertEqual(result["probe_outcome"], "passed")
        self.assertEqual(result["cleanup_outcome"], "unknown")
        self.assertEqual(result["cleanup_reason"], "fd_close_failed")
        self.assertEqual(result["artifact"], "/tmp/codex-storage-probe-0123456789abcdef0123456789abcdef")
        self.assertEqual(events.count(("close", 22)), 1)
        self.assertFalse(any(e[0] in ("unlink", "rmdir") for e in events))

        # 2. 子程序未確認回收 -> 禁刪、保留 artifact
        result, events, *_ = self._run_probe_harness(child_results=((False, False),))
        self.assertEqual(result["probe_outcome"], "unknown")
        self.assertEqual(result["probe_reason"], "lock_conflict_unconfirmed")
        self.assertEqual(result["cleanup_outcome"], "unknown")
        self.assertEqual(result["cleanup_reason"], "child_unconfirmed")
        self.assertIsNotNone(result["artifact"])
        self.assertFalse(any(e[0] in ("unlink", "rmdir") for e in events))

        # 3. 子程序已確認回收但失敗（例如快速退出競態後 child_confirmed=True）-> 應安全清理已建立之自有檔
        result, events, *_ = self._run_probe_harness(child_results=((False, True),))
        self.assertEqual(result["probe_outcome"], "unknown")
        self.assertEqual(result["probe_reason"], "lock_conflict_unconfirmed")
        self.assertEqual(result["cleanup_outcome"], "complete")
        self.assertIsNone(result["cleanup_reason"])
        self.assertIsNone(result["artifact"])
        self.assertIn(("unlink", "writer.lock"), events)
        self.assertNotIn(("unlink", "record.json"), events)
        self.assertTrue(any(e[0] == "rmdir" for e in events))

        # 4. record.tmp 寫入失敗（short_write），應清理 writer.lock, record.json, record.tmp 三個檔案
        result, events, *_ = self._run_probe_harness(write_lengths=(len(b"synthetic A"), 2))
        self.assertEqual(result["probe_outcome"], "unknown")
        self.assertEqual(result["probe_reason"], "short_write")
        self.assertEqual(result["cleanup_outcome"], "complete")
        self.assertIn(("unlink", "writer.lock"), events)
        self.assertIn(("unlink", "record.json"), events)
        self.assertIn(("unlink", "record.tmp"), events)

        # 5. 身分疑慮（重複建鎖意外成功）-> 禁刪、保留 artifact
        result, events, *_ = self._run_probe_harness(dup_open_succeeds=True)
        self.assertEqual(result["probe_outcome"], "unknown")
        self.assertEqual(result["probe_reason"], "exclusive_creation_failed")
        self.assertEqual(result["cleanup_outcome"], "unknown")
        self.assertEqual(result["cleanup_reason"], "identity_suspect")
        self.assertIsNotNone(result["artifact"])
        self.assertFalse(any(e[0] in ("unlink", "rmdir") for e in events))

        # 6. 清理前目錄身分變化 -> 禁刪、保留 artifact
        result, events, *_ = self._run_probe_harness(cleanup_dir_changed=True)
        self.assertEqual(result["probe_outcome"], "passed")
        self.assertEqual(result["cleanup_outcome"], "unknown")
        self.assertEqual(result["cleanup_reason"], "identity_suspect")
        self.assertFalse(any(e[0] in ("unlink", "rmdir") for e in events))

        # 7. 底層例外含 synthetic-secret 時，不外洩於回傳結果
        result, events, *_ = self._run_probe_harness(
            replace_side_effect=OSError(errno.EIO, "synthetic-secret")
        )
        self.assertEqual(result["probe_outcome"], "unknown")
        self.assertEqual(result["probe_reason"], "probe_operation_failed")
        self.assertNotIn("synthetic-secret", str(result))

    def test_main_execute_handles_preflight_error_and_exit_codes(self):
        buf = io.StringIO()
        with patch.object(subject, "run_probe", side_effect=subject.ProbeError("preflight rejected")), \
             patch.object(sys, "stdout", buf):
            rc = subject.main(["--execute"])
        self.assertEqual(rc, 1)
        self.assertIn("preflight_rejected", buf.getvalue())

        with patch.object(subject, "run_probe", return_value={
            "probe_outcome": "passed",
            "probe_reason": None,
            "cleanup_outcome": "complete",
            "cleanup_reason": None,
            "artifact": None,
        }), patch.object(sys, "stdout", io.StringIO()):
            self.assertEqual(subject.main(["--execute"]), 0)


if __name__ == "__main__":
    unittest.main()
