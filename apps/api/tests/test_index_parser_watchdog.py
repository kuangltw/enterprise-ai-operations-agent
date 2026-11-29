"""Parser watchdog 時鐘識別與絕對截止的封閉組件測試。"""

import math
import os
import sys
import time
import unittest
from unittest.mock import patch

from src.index_parser_watchdog import ClockIdentity, DeadlineTimer, read_clock_identity


@unittest.skipUnless(sys.platform == "linux", "Linux timerfd required")
class DeadlineTimerTests(unittest.TestCase):
    def test_actual_timer_expires_at_original_monotonic_deadline(self):
        deadline = time.monotonic() + 0.12
        with DeadlineTimer(deadline, read_clock_identity()) as timer:
            self.assertFalse(timer.expired(0.01))
            self.assertTrue(timer.expired(1.0))
            self.assertTrue(timer.expired(0))  # 逾期為不可逆狀態。
            self.assertGreaterEqual(time.monotonic(), deadline - 0.001)

    def test_clock_mismatch_rejects_before_timer_creation(self):
        actual = read_clock_identity()
        other = ClockIdentity(actual.boot_id, actual.namespace_device, actual.namespace_inode + 1)
        with patch("src.index_parser_watchdog._timerfd_create") as create:
            with self.assertRaisesRegex(ValueError, "clock identity mismatch"):
                DeadlineTimer(time.monotonic() + 10, other)
            create.assert_not_called()

    def test_expired_and_nonfinite_deadlines_are_rejected(self):
        identity = read_clock_identity()
        for deadline in (time.monotonic() - 1, math.inf, math.nan, True):
            with self.subTest(deadline=deadline):
                with self.assertRaises(ValueError):
                    DeadlineTimer(deadline, identity)

    def test_failed_timer_setting_closes_descriptor(self):
        read_fd, write_fd = os.pipe()
        os.close(write_fd)
        with patch("src.index_parser_watchdog._timerfd_create", return_value=read_fd), \
             patch("src.index_parser_watchdog._timerfd_settime", side_effect=OSError("synthetic")):
            with self.assertRaises(OSError):
                DeadlineTimer(time.monotonic() + 10, read_clock_identity())
        with self.assertRaises(OSError):
            os.fstat(read_fd)

    def test_closed_timer_cannot_be_used(self):
        timer = DeadlineTimer(time.monotonic() + 10, read_clock_identity())
        timer.close()
        with self.assertRaises(RuntimeError):
            timer.expired(0)

    def test_invalid_wait_does_not_reset_or_extend_timer(self):
        with DeadlineTimer(time.monotonic() + 0.08, read_clock_identity()) as timer:
            for value in (math.nan, math.inf, -1, True):
                with self.subTest(value=value):
                    with self.assertRaises(ValueError):
                        timer.expired(value)
            self.assertTrue(timer.expired(1))


if __name__ == "__main__":
    unittest.main()
