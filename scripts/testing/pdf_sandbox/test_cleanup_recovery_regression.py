"""身分固定與 wait ownership 失敗的合成回歸；不建立或操作真實程序。"""

import unittest
from unittest.mock import Mock, patch

import cleanup_experiment as subject


class RecoveryRegressionTest(unittest.TestCase):
    def setUp(self):
        self.process = Mock(pid=55, returncode=None, stdin=None, stdout=None, stderr=None)
        self.supervisor = subject.DirectChildSupervisor()
        owned = patch.dict(subject._OWNED_CHILDREN, {}, clear=True)
        owned.start()
        self.addCleanup(owned.stop)

    def assert_unresolved(self):
        self.assertNotEqual(self.supervisor.state, "closed")
        self.assertIn(id(self.process), subject._OWNED_CHILDREN)

    def test_pin_validation_and_fd_close_failure_never_claims_complete(self):
        exited = Mock(si_pid=55, si_code=subject.os.CLD_EXITED, si_status=0)
        with patch.object(subject, "_check_reaper_state"), \
             patch.object(subject.subprocess, "Popen", return_value=self.process) as popen, \
             patch.object(subject.os, "pidfd_open", return_value=101), \
             patch.object(subject, "_verify_direct_child", side_effect=AssertionError("invalid")), \
             patch.object(subject.os, "close", side_effect=OSError("close failed")) as close, \
             patch.object(subject, "_waitid_pid_nonreaping", return_value=exited) as numeric_wait, \
             patch.object(subject.os, "waitpid", return_value=(55, 0)) as waitpid, \
             patch.object(subject.signal, "pidfd_send_signal", create=True) as signal:
            self.assertFalse(self.supervisor.start(["synthetic"], pin_failure_wait=0))
            self.assertEqual(self.supervisor.state, "cleanup_unconfirmed")
            self.assert_unresolved()
            self.assertFalse(self.supervisor.reap(timeout=0))
            self.assertEqual(self.supervisor.state, "cleanup_unconfirmed")
            self.assert_unresolved()
            self.assertFalse(self.supervisor.request_stop())
            with self.assertRaises(RuntimeError):
                self.supervisor.start(["synthetic"], pin_failure_wait=0)
            popen.assert_called_once()
            numeric_wait.assert_not_called()
            waitpid.assert_not_called()
            close.assert_called_once_with(101)
            signal.assert_not_called()

    def test_open_verification_echild_blocks_numeric_wait_permanently(self):
        with patch.object(subject, "_check_reaper_state"), \
             patch.object(subject.subprocess, "Popen", return_value=self.process), \
             patch.object(subject.os, "pidfd_open", return_value=101), \
             patch.object(subject, "_pidfd_pid", return_value=55), \
             patch.object(subject, "_pidfd_alive", return_value=True), \
             patch.object(subject, "_waitid_nonreaping", side_effect=ChildProcessError), \
             patch.object(subject.os, "close"), \
             patch.object(subject, "_waitid_pid_nonreaping") as numeric_wait, \
             patch.object(subject.os, "waitpid") as waitpid, \
             patch.object(subject.signal, "pidfd_send_signal", create=True) as signal:
            self.assertFalse(self.supervisor.start(["synthetic"], pin_failure_wait=0))
            self.assertFalse(self.supervisor.reap(timeout=0))
            self.assert_unresolved()
            self.assertFalse(self.supervisor.request_stop())
            numeric_wait.assert_not_called()
            waitpid.assert_not_called()
            signal.assert_not_called()

    def test_numeric_wait_echild_never_reaps_reused_pid(self):
        exited = Mock(si_pid=55, si_code=subject.os.CLD_EXITED, si_status=0)
        with patch.object(subject, "_check_reaper_state"), \
             patch.object(subject.subprocess, "Popen", return_value=self.process), \
             patch.object(subject, "_open_direct_child", side_effect=OSError("pin failed")), \
             patch.object(subject, "_waitid_pid_nonreaping", side_effect=[ChildProcessError(), exited]) as numeric_wait, \
             patch.object(subject.os, "waitpid", return_value=(55, 0)) as waitpid, \
             patch.object(subject.signal, "pidfd_send_signal", create=True) as signal:
            self.assertFalse(self.supervisor.start(["synthetic"], pin_failure_wait=0))
            self.assertFalse(self.supervisor.reap(timeout=0))
            self.assert_unresolved()
            self.assertFalse(self.supervisor.request_stop())
            numeric_wait.assert_called_once_with(55)
            waitpid.assert_not_called()
            signal.assert_not_called()

    def test_waitpid_echild_after_pidfd_wait_never_reaps_reused_pid(self):
        handle = subject.DirectChildHandle(self.process, 101, 10)
        exited = Mock(si_pid=55, si_code=subject.os.CLD_EXITED, si_status=0)
        with patch.object(subject, "_check_reaper_state"), \
             patch.object(subject.subprocess, "Popen", return_value=self.process), \
             patch.object(subject, "_open_direct_child", return_value=handle), \
             patch.object(subject, "_waitid_nonreaping", return_value=exited), \
             patch.object(subject, "_waitid_pid_nonreaping") as numeric_wait, \
             patch.object(subject.os, "waitpid", side_effect=[ChildProcessError(), (55, 0)]) as waitpid, \
             patch.object(subject.signal, "pidfd_send_signal", create=True) as signal:
            self.assertTrue(self.supervisor.start(["synthetic"]))
            self.assertFalse(self.supervisor.reap(timeout=0))
            self.assertFalse(self.supervisor.reap(timeout=0))
            self.assert_unresolved()
            self.assertFalse(self.supervisor.request_stop())
            numeric_wait.assert_not_called()
            waitpid.assert_called_once_with(55, subject.os.WNOHANG)
            signal.assert_not_called()

    def test_pinned_waitid_echild_never_waits_or_signals_again(self):
        handle = subject.DirectChildHandle(self.process, 101, 10)
        exited = Mock(si_pid=55, si_code=subject.os.CLD_EXITED, si_status=0)
        with patch.object(subject, "_check_reaper_state"), \
             patch.object(subject.subprocess, "Popen", return_value=self.process), \
             patch.object(subject, "_open_direct_child", return_value=handle), \
             patch.object(subject, "_waitid_nonreaping", side_effect=[ChildProcessError(), exited]) as pinned_wait, \
             patch.object(subject, "_waitid_pid_nonreaping") as numeric_wait, \
             patch.object(subject.os, "waitpid") as waitpid, \
             patch.object(subject.signal, "pidfd_send_signal", create=True) as signal:
            self.assertTrue(self.supervisor.start(["synthetic"]))
            self.assertFalse(self.supervisor.reap(timeout=0))
            self.assertFalse(self.supervisor.reap(timeout=0))
            self.assert_unresolved()
            self.assertFalse(self.supervisor.request_stop())
            pinned_wait.assert_called_once_with(101)
            numeric_wait.assert_not_called()
            waitpid.assert_not_called()
            signal.assert_not_called()

    def test_pinned_natural_exit_reaps_and_closes_exactly_once(self):
        handle = subject.DirectChildHandle(self.process, 101, 10)
        exited = Mock(si_pid=55, si_code=subject.os.CLD_EXITED, si_status=0)
        with patch.object(subject, "_check_reaper_state"), \
             patch.object(subject.subprocess, "Popen", return_value=self.process), \
             patch.object(subject, "_open_direct_child", return_value=handle), \
             patch.object(subject, "_waitid_nonreaping", return_value=exited) as pinned_wait, \
             patch.object(subject.os, "waitpid", return_value=(55, 0)) as waitpid, \
             patch.object(subject.os, "close") as close, \
             patch.object(subject.signal, "pidfd_send_signal", create=True) as signal:
            self.assertTrue(self.supervisor.start(["synthetic"]))
            self.assertTrue(self.supervisor.reap(timeout=0))
            self.assertTrue(self.supervisor.reap(timeout=0))
            self.assertEqual(self.supervisor.state, "closed")
            self.assertNotIn(id(self.process), subject._OWNED_CHILDREN)
            pinned_wait.assert_called_once_with(101)
            waitpid.assert_called_once_with(55, subject.os.WNOHANG)
            close.assert_called_once_with(101)
            signal.assert_not_called()

    def test_unpinned_live_child_may_be_reaped_after_natural_exit(self):
        exited = Mock(si_pid=55, si_code=subject.os.CLD_EXITED, si_status=0)
        with patch.object(subject, "_check_reaper_state"), \
             patch.object(subject.subprocess, "Popen", return_value=self.process), \
             patch.object(subject, "_open_direct_child", side_effect=OSError("pin failed")), \
             patch.object(subject, "_waitid_pid_nonreaping", side_effect=[None, exited]) as numeric_wait, \
             patch.object(subject.os, "waitpid", return_value=(55, 0)) as waitpid, \
             patch.object(subject.signal, "pidfd_send_signal", create=True) as signal:
            self.assertFalse(self.supervisor.start(["synthetic"], pin_failure_wait=0))
            self.assert_unresolved()
            self.assertTrue(self.supervisor.reap(timeout=0))
            self.assertEqual(self.supervisor.state, "closed")
            self.assertNotIn(id(self.process), subject._OWNED_CHILDREN)
            self.assertEqual(numeric_wait.call_count, 2)
            waitpid.assert_called_once_with(55, subject.os.WNOHANG)
            signal.assert_not_called()


if __name__ == "__main__":
    unittest.main()
