"""合成 systemd 實驗的程序識別與失敗封閉檢查。"""

import importlib.util
from pathlib import Path
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location("systemd_runtime_probe", Path(__file__).with_name("systemd_runtime_probe.py"))
probe = importlib.util.module_from_spec(spec)
spec.loader.exec_module(probe)


class ProcessIdentityTests(unittest.TestCase):
    def test_missing_or_reused_process_is_not_treated_as_live_original(self):
        for identity in (None, ("S", 101), ("Z", 100)):
            with self.subTest(identity=identity), patch.object(probe, "_proc_identity", return_value=identity):
                self.assertFalse(probe._same_live_process(123, 100))

    def test_matching_live_process_is_retained(self):
        with patch.object(probe, "_proc_identity", return_value=("S", 100)):
            self.assertTrue(probe._same_live_process(123, 100))

    def test_non_linux_rejected_before_manager_call(self):
        with patch.object(probe.sys, "platform", "win32"), patch.object(probe, "_command") as command:
            with self.assertRaises(RuntimeError):
                probe.run_probe()
        command.assert_not_called()


if __name__ == "__main__":
    unittest.main()
