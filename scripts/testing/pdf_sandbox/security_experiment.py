"""合成的 seccomp 負向探針；不接入 Worker，也不表示部署隔離通過。"""

import argparse
from pathlib import Path
import tempfile
import unittest

import launcher

WHEEL = None
ROOT = Path(__file__).resolve().parent
SOURCE = (ROOT / "bootstrap.py").read_text(encoding="utf-8")
READY = '    os.write(1, b"R")  # 只有成功套用 allowlist 才能要求輸入。'


def probe(code, *, filtered, marker=False, preload=""):
    """在獨立臨時 bootstrap 中插入合成探針；正式 bootstrap 保持不變。"""
    if SOURCE.count(READY) != 1 or SOURCE.count("    install_filter()") != 1:
        raise RuntimeError("bootstrap shape changed")
    response = '''
    result = json.dumps(result).encode("ascii")
    write_all(b"S" + len(result).to_bytes(4, "big") + result)
    os._exit(0)
'''
    injected = READY + "\n" + "\n".join("    " + line for line in code.splitlines()) + response
    text = SOURCE.replace(READY, injected)
    if preload:
        text = text.replace("    install_filter()", "\n".join("    " + line for line in preload.splitlines()) + "\n    install_filter()")
    if not filtered:
        text = text.replace("    install_filter()", "    pass  # 僅合成反事實對照，絕不處理文件")
    text = text.replace("import logging\n", "import logging\nimport mmap\n")
    with tempfile.TemporaryDirectory(prefix="pdf-security-probe-") as temp:
        path = Path(temp) / "bootstrap.py"
        path.write_text(text, encoding="utf-8")
        previous = launcher.BOOTSTRAP
        try:
            launcher.BOOTSTRAP = path
            return launcher.parse_synthetic(b"%PDF-synthetic", WHEEL, timeout=10,
                                            _expect_probe_marker=marker)
        finally:
            launcher.BOOTSTRAP = previous


def syscall_probe(number, args, *, fork=False):
    arg_text = ", ".join(str(x) for x in args)
    code = f'''libc = ctypes.CDLL(None, use_errno=True)
call = libc.syscall
call.restype = ctypes.c_long
os.write(1, b"P")
value = call({number}, {arg_text})
error = ctypes.get_errno()
'''
    if fork:
        code += '''if value == 0:
    os._exit(0)
if value > 0:
    os.waitpid(value, 0)
'''
    code += '''result = {"parser_version": "pypdf-7.1.0", "value": value, "errno": error}'''
    return code


class SecurityExperiment(unittest.TestCase):
    def assert_target_killed(self, code, *, preload=""):
        with self.assertRaises(launcher.SandboxFailure) as caught:
            probe(code, filtered=True, marker=True, preload=preload)
        self.assertEqual(caught.exception.exit_code, 159)
        self.assertTrue(caught.exception.ready)
        self.assertTrue(caught.exception.target_marker)

    def test_ready_process_has_nnp_seccomp_one_task_and_bounded_fds(self):
        code = '''with open("/proc/self/status", encoding="ascii") as f:
    status = dict(line.split(":", 1) for line in f if ":" in line)
fds = {}
for entry in os.listdir("/proc/self/fd"):
    try:
        fds[entry] = os.readlink("/proc/self/fd/" + entry)
    except FileNotFoundError:
        pass
result = {"parser_version": "pypdf-7.1.0", "nnp": status["NoNewPrivs"].strip(),
          "seccomp": status["Seccomp"].strip(), "threads": status["Threads"].strip(), "fds": fds}'''
        result = probe(code, filtered=True)
        self.assertEqual((result["nnp"], result["seccomp"], result["threads"]), ("1", "2", "1"))
        self.assertEqual(set(result["fds"]), {"0", "1", "2"})
        self.assertTrue(result["fds"]["0"].startswith("pipe:"))
        self.assertTrue(result["fds"]["1"].startswith("pipe:"))
        self.assertEqual(result["fds"]["2"], "/dev/null")

    def test_blocked_syscalls_die_even_when_naturally_rejected(self):
        # x86-64 syscall numbers；無 filter 的錯誤參數對照不得執行實際操作。
        cases = {
            "execve": (59, (0, 0, 0, 0, 0, 0)),
            "execveat": (322, (-1, 0, 0, 0, 0, 0)),
            "io_uring_setup": (425, (0, 0, 0, 0, 0, 0)),
            "io_uring_enter": (426, (-1, 0, 0, 0, 0, 0)),
            "io_uring_register": (427, (-1, 0, 0, 0, 0, 0)),
            "ptrace": (101, (-1, 0, 0, 0, 0, 0)),
            "process_vm_readv": (310, (-1, 0, 0, 0, 0, 0)),
            "process_vm_writev": (311, (-1, 0, 0, 0, 0, 0)),
            "clone": (56, (65536, 0, 0, 0, 0, 0)),
            "clone3": (435, (0, 0, 0, 0, 0, 0)),
            "socket": (41, (-1, 0, 0, 0, 0, 0)),
            "socketpair": (53, (-1, 0, 0, 0, 0, 0)),
            "unshare": (272, (-1, 0, 0, 0, 0, 0)),
            "setns": (308, (-1, 0, 0, 0, 0, 0)),
            "mount": (165, (0, 0, 0, 0, 0, 0)),
        }
        for name, (number, args) in cases.items():
            with self.subTest(name=name):
                code = syscall_probe(number, args)
                baseline = probe(code, filtered=False, marker=True)
                # process_vm 的零筆 iovec 可合法回傳 0，仍不讀寫資料。
                self.assertIn(baseline["value"], (-1, 0), f"{name} 對照不可產生副作用")
                # 相同 ctypes 及參數準備，改以允許的 getpid 作 filter 正對照。
                allowed = probe(syscall_probe(39, args), filtered=True, marker=True)
                self.assertGreater(allowed["value"], 0)
                self.assert_target_killed(code)

    def test_fork_child_is_reaped_in_control_but_filter_kills(self):
        code = syscall_probe(57, (0, 0, 0, 0, 0, 0), fork=True)
        result = probe(code, filtered=False, marker=True)
        self.assertGreater(result["value"], 0)
        self.assertGreater(probe(syscall_probe(39, (0, 0, 0, 0, 0, 0)),
                                 filtered=True, marker=True)["value"], 0)
        self.assert_target_killed(code)

    def test_alternate_x32_abi_is_killed(self):
        code = syscall_probe(0x40000027, (0, 0, 0, 0, 0, 0))
        baseline = probe(code, filtered=False, marker=True)
        # WSL 可能支援 x32，getpid 不論成功或 ENOSYS 都無副作用。
        self.assertIsInstance(baseline["value"], int)
        self.assertGreater(probe(syscall_probe(39, (0, 0, 0, 0, 0, 0)),
                                 filtered=True, marker=True)["value"], 0)
        self.assert_target_killed(code)

    def test_i386_int80_alternate_abi_is_killed(self):
        preload = '''raw = bytes.fromhex("b814000000cd80c3")
memory = mmap.mmap(-1, 4096, prot=mmap.PROT_READ | mmap.PROT_WRITE | mmap.PROT_EXEC)
memory.write(raw)
address = ctypes.addressof(ctypes.c_char.from_buffer(memory))'''
        code = '''os.write(1, b"P")
value = ctypes.CFUNCTYPE(ctypes.c_long)(address)()
result = {"parser_version": "pypdf-7.1.0", "value": value}'''
        baseline = probe(code, filtered=False, marker=True, preload=preload)
        self.assertIsInstance(baseline["value"], int)
        control = preload.replace("b814000000cd80c3", "b8270000000f05c3")
        self.assertGreater(probe(code, filtered=True, marker=True, preload=control)["value"], 0)
        self.assert_target_killed(code, preload=preload)

    def test_vfork_is_killed_and_control_child_exits_in_native_code(self):
        # vfork 子程序不返回 Python：原生碼立即 exit，父程序再 waitpid。
        preload = '''raw = bytes.fromhex("b83a0000000f054885c0750ab83c0000004831ff0f05c3")
memory = mmap.mmap(-1, 4096, prot=mmap.PROT_READ | mmap.PROT_WRITE | mmap.PROT_EXEC)
memory.write(raw)
address = ctypes.addressof(ctypes.c_char.from_buffer(memory))'''
        code = '''os.write(1, b"P")
value = ctypes.CFUNCTYPE(ctypes.c_long)(address)()
if value > 0:
    os.waitpid(value, 0)
result = {"parser_version": "pypdf-7.1.0", "value": value}'''
        baseline = probe(code, filtered=False, marker=True, preload=preload)
        self.assertGreater(baseline["value"], 0)
        control = preload.replace("b83a0000000f054885c0750ab83c0000004831ff0f05c3", "b8270000000f05c3")
        control_code = code.replace("if value > 0:\n    os.waitpid(value, 0)\n", "")
        self.assertGreater(probe(control_code, filtered=True, marker=True, preload=control)["value"], 0)
        self.assert_target_killed(code, preload=preload)

    def test_executable_memory_changes_are_killed(self):
        # mmap(addr=NULL, len=4096, prot, MAP_PRIVATE|MAP_ANONYMOUS, fd=-1, off=0)
        executable = syscall_probe(9, (0, 4096, 7, 34, -1, 0))
        non_executable = syscall_probe(9, (0, 4096, 3, 34, -1, 0))
        self.assertNotEqual(probe(executable, filtered=False, marker=True)["value"], -1)
        self.assertNotEqual(probe(non_executable, filtered=True, marker=True)["value"], -1)
        self.assert_target_killed(executable)

        preload = '''memory = mmap.mmap(-1, 4096, prot=mmap.PROT_READ | mmap.PROT_WRITE)
address = ctypes.addressof(ctypes.c_char.from_buffer(memory))'''
        def protect(prot):
            return f'''libc = ctypes.CDLL(None, use_errno=True)
call = libc.syscall
call.restype = ctypes.c_long
os.write(1, b"P")
value = call(10, ctypes.c_void_p(address), 4096, {prot}, 0, 0, 0)
result = {{"parser_version": "pypdf-7.1.0", "value": value}}'''
        self.assertEqual(probe(protect(7), filtered=False, marker=True, preload=preload)["value"], 0)
        self.assertEqual(probe(protect(3), filtered=True, marker=True, preload=preload)["value"], 0)
        self.assert_target_killed(protect(7), preload=preload)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("wheel", type=Path)
    args, rest = parser.parse_known_args()
    WHEEL = args.wheel
    unittest.main(argv=[__file__, *rest])
