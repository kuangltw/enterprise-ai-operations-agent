"""驗證正式 Parser 的 Linux 核心截止及不可撤銷性。"""

import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import unittest


@unittest.skipUnless(sys.platform == "linux", "requires Linux POSIX timers and seccomp")
class ParserGuardTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        compiler = shutil.which("cc")
        includes = Path(os.environ.get("INDEX_PARSER_SECCOMP_HEADERS", "/usr/include"))
        if compiler is None or not (includes / "seccomp.h").is_file():
            raise unittest.SkipTest("requires cc and libseccomp development headers")
        build_dir = cls.enterClassContext(tempfile.TemporaryDirectory())
        cls.guard = Path(build_dir) / "libindex_parser_guard.so"
        source = Path(__file__).resolve().parents[1] / "src/index_parser_guard.c"
        subprocess.run(
            [compiler, "-std=c11", "-Wall", "-Wextra", "-Werror", "-shared", "-fPIC",
             "-I", str(includes), str(source), "-o", str(cls.guard), "-l:libseccomp.so.2"],
            check=True, capture_output=True, timeout=15,
        )

    def launch(self, deadline_offset_ns, after_ready):
        program = f"""
import ctypes
import os
import time
lib = ctypes.CDLL({str(self.guard)!r})
lib.index_parser_guard.argtypes = [ctypes.c_uint64]
if lib.index_parser_guard(time.monotonic_ns() + {deadline_offset_ns}) != 0:
    raise SystemExit(42)
os.write(1, b'R')
{after_ready}
"""
        return subprocess.run(
            [sys.executable, "-I", "-c", program],
            capture_output=True, timeout=5, check=False,
        )

    def test_kernel_kills_ready_parser_without_a_manager(self):
        result = self.launch(500_000_000, "time.sleep(30)")
        self.assertEqual(result.stdout, b"R")
        self.assertEqual(result.returncode, -signal.SIGKILL)

    def test_expired_deadline_rejects_before_ready(self):
        result = self.launch(-1_000_000, "raise SystemExit(0)")
        self.assertEqual(result.stdout, b"")
        self.assertEqual(result.returncode, 42)

    def test_guarded_parser_cannot_change_process_or_timer_sandbox(self):
        for operation in (
            "os.fork(); os._exit(98)",
            "os.execv('/bin/true', ['/bin/true'])",
            "ctypes.CDLL(None).timer_delete(None)",
            "ctypes.CDLL(None).timer_settime(None, 0, None, None)",
            "ctypes.CDLL(None).timer_create(1, None, None)",
            "ctypes.CDLL(None).prctl(4, 1, 0, 0, 0)",
        ):
            with self.subTest(operation=operation):
                result = self.launch(2_000_000_000, operation)
                self.assertEqual(result.stdout, b"R")
                self.assertEqual(result.returncode, -signal.SIGSYS)
