"""Linux 合成 HTTP gate 實驗；不連接 MinIO 或正式服務。"""

import array
import importlib.util
import json
import os
from pathlib import Path
import signal
import socket
import socketserver
import subprocess
import sys
import threading
import time
import unittest


HELPER = Path(__file__).with_name("synthetic_http_gate_child.py")
INTENT = "a" * 32
CHALLENGE = "b" * 32


class _CountingServer(socketserver.TCPServer):
    allow_reuse_address = False

    def __init__(self):
        self.lock = threading.Lock()
        self.connections = 0
        self.bytes_received = 0
        self.gets = 0
        self.requests = []
        self.completed = threading.Event()
        self.barrier_completed = threading.Event()
        self.barriers = 0
        super().__init__(("127.0.0.1", 0), _CountingHandler)

    def get_request(self):
        request, address = super().get_request()
        with self.lock:
            self.connections += 1
        return request, address

    def get_counts(self):
        with self.lock:
            return self.connections - self.barriers, self.bytes_received, self.gets


class _CountingHandler(socketserver.BaseRequestHandler):
    def handle(self):
        deadline = time.monotonic() + 1.0
        data = bytearray()
        try:
            while b"\r\n\r\n" not in data and len(data) < 8192:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self.request.settimeout(remaining)
                part = self.request.recv(1024)
                if not part:
                    break
                data.extend(part)
            self.request.sendall(b"HTTP/1.1 204 No Content\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
        except (OSError, TimeoutError):
            pass
        finally:
            barrier = data == b"BARRIER /sync\r\n\r\n"
            with self.server.lock:
                if barrier:
                    self.server.barriers += 1
                else:
                    self.server.bytes_received += len(data)
                    self.server.requests.append(bytes(data))
                    if data.startswith(b"GET /synthetic-object HTTP/"):
                        self.server.gets += 1
            (self.server.barrier_completed if barrier else self.server.completed).set()


@unittest.skipUnless(sys.platform.startswith("linux"), "此實驗只支援 Linux／WSL")
class SyntheticHttpGateTest(unittest.TestCase):
    def setUp(self):
        if not HELPER.is_file():
            self.fail("合成 gate helper 尚未實作")
        try:
            self.gate, child_gate = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        except OSError as exc:
            self.skipTest(f"Unix SOCK_SEQPACKET 無法使用：{type(exc).__name__}")
        self.addCleanup(self.gate.close)
        self.child_gate = child_gate
        self.addCleanup(child_gate.close)
        self.server = _CountingServer()
        self.server_thread = threading.Thread(target=self.server.serve_forever,
                                              kwargs={"poll_interval": 0.02}, daemon=True)
        self.server_thread.start()
        self.addCleanup(self._stop_server)
        self.child = None
        self.addCleanup(self._stop_child)

    def _stop_server(self):
        self.server.shutdown()
        self.server.server_close()
        self.server_thread.join(timeout=2.0)
        self.assertFalse(self.server_thread.is_alive(), "合成 HTTP server 未停止")

    def _stop_child(self):
        if self.child is not None:
            if self.child.poll() is None:
                self.child.kill()  # 只操作本測試尚未回收的直接子程序。
            self.child.wait(timeout=3.0)
            if self.child.stdout is not None:
                self.child.stdout.close()
            if self.child.stderr is not None:
                self.child.stderr.close()

    def _start(self, deadline, *, wait_ready=True):
        fd = self.child_gate.fileno()
        self.child = subprocess.Popen(
            [sys.executable, "-I", "-S", "-B", str(HELPER), "--fd", str(fd),
             "--intent", INTENT, "--challenge", CHALLENGE, "--deadline", str(deadline)],
            pass_fds=(fd,), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, env={"PATH": os.defpath}, close_fds=True,
        )
        self.child_gate.close()
        if wait_ready:
            self.gate.settimeout(max(0.01, min(2.0, deadline - time.monotonic())))
            self.assertEqual(self.gate.recv(128), b"SYNTHETIC_READY_V1")
            self.gate.settimeout(None)

    def _wait(self):
        self.child.wait(timeout=4.0)
        self.assertIsNotNone(self.child.returncode)
        # 透過獨立屏障要求 server 已接受較早排入的連線，避免子程序退出後才被計數。
        self.server.barrier_completed.clear()
        with socket.create_connection(self.server.server_address, timeout=1.0) as barrier:
            barrier.sendall(b"BARRIER /sync\r\n\r\n")
        self.assertTrue(self.server.barrier_completed.wait(1.0), "合成 server 屏障未完成")

    def _frame(self, op="activate", **changes):
        data = {"version": 1, "op": op, "intent": INTENT, "challenge": CHALLENGE}
        if op == "activate":
            data["port"] = self.server.server_address[1]
        data.update(changes)
        return json.dumps(data, separators=(",", ":")).encode("ascii")

    def test_closed_gate_expires_without_connection(self):
        self._start(time.monotonic() + 0.5)
        self._wait()
        self.assertEqual(self.server.get_counts(), (0, 0, 0))

    def test_eof_without_activation_has_no_connection(self):
        self._start(time.monotonic() + 2.0)
        self.gate.close()
        self._wait()
        self.assertEqual(self.server.get_counts(), (0, 0, 0))

    def test_wrong_identity_and_unknown_fields_have_no_connection(self):
        for changes in ({"intent": "c" * 32}, {"challenge": "d" * 32},
                        {"version": True}, {"extra": 1}):
            with self.subTest(fields=tuple(changes)):
                # 每個封包一個直接子程序與一個專屬 socket，避免重播跨個案污染。
                self._start(time.monotonic() + 1.0)
                self.gate.send(self._frame(**changes))
                self._wait()
                self.assertEqual(self.server.get_counts(), (0, 0, 0))
                self._stop_child()
                self.gate.close()
                self.gate, self.child_gate = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
                self.addCleanup(self.gate.close)
                self.addCleanup(self.child_gate.close)

    def test_cancel_before_activation_has_no_connection(self):
        self._start(time.monotonic() + 2.0)
        self.gate.send(self._frame("cancel"))
        try:
            self.gate.send(self._frame())
        except (BrokenPipeError, ConnectionResetError):
            pass
        self._wait()
        self.assertEqual(self.server.get_counts(), (0, 0, 0))

    def test_expired_before_start_has_no_connection(self):
        self._start(time.monotonic() - 0.01, wait_ready=False)
        try:
            self.gate.send(self._frame())
        except (BrokenPipeError, ConnectionResetError):
            pass
        self._wait()
        self.assertEqual(self.server.get_counts(), (0, 0, 0))

    def test_delayed_direct_child_cannot_activate_after_deadline(self):
        deadline = time.monotonic() + 0.5
        self._start(deadline)
        self.child.send_signal(signal.SIGSTOP)  # 身分由尚未 wait 的直接 Popen 持有。
        try:
            while time.monotonic() < deadline:
                threading.Event().wait(max(0.0, min(0.05, deadline - time.monotonic())))
            try:
                self.gate.send(self._frame())
            except (BrokenPipeError, ConnectionResetError):
                pass
        finally:
            self.child.send_signal(signal.SIGCONT)
        self._wait()
        self.assertEqual(self.server.get_counts(), (0, 0, 0))

    def test_valid_activation_sends_only_one_fixed_get(self):
        self._start(time.monotonic() + 3.0)
        frame = self._frame()
        self.gate.send(frame)
        try:
            self.gate.send(frame)
        except (BrokenPipeError, ConnectionResetError):
            pass
        self._wait()
        self.assertTrue(self.server.completed.wait(1.0), "合成 server 未觀察到完成請求")
        connections, received, gets = self.server.get_counts()
        self.assertEqual((connections, gets), (1, 1))
        expected = b"GET /synthetic-object HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n"
        self.assertEqual(received, len(expected))
        self.assertEqual(self.server.requests, [expected])

    def test_queued_activation_then_sender_eof_does_not_imply_revocation(self):
        self._start(time.monotonic() + 3.0)
        self.gate.send(self._frame())
        self.gate.close()
        self._wait()
        self.assertTrue(self.server.completed.wait(1.0))
        self.assertEqual(self.server.get_counts()[::2], (1, 1))

    def test_received_scm_rights_fds_are_closed_before_rejection(self):
        spec = importlib.util.spec_from_file_location("synthetic_gate_fd_probe", HELPER)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        sender, receiver = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        read_fd, write_fd = os.pipe()
        try:
            sender.sendmsg([self._frame()], [(socket.SOL_SOCKET, socket.SCM_RIGHTS,
                                               array.array("i", [read_fd]))])
            before = set(os.listdir("/proc/self/fd"))
            with self.assertRaises(ValueError):
                module._receive_activation(receiver, INTENT, CHALLENGE, time.monotonic() + 1.0)
            after = set(os.listdir("/proc/self/fd"))
            self.assertEqual(after, before, "拒絕 SCM_RIGHTS 後不得保留新 FD")
        finally:
            sender.close()
            receiver.close()
            os.close(read_fd)
            os.close(write_fd)

    def test_empty_oversized_or_ancillary_packet_has_no_connection(self):
        for kind in ("empty", "oversized", "ancillary", "ancillary_truncated"):
            with self.subTest(kind=kind):
                self._start(time.monotonic() + 1.0)
                if kind == "empty":
                    self.gate.send(b"")
                elif kind == "oversized":
                    frame = self._frame()
                    self.gate.send(frame + b" " * (1025 - len(frame)))
                else:
                    read_fd, write_fd = os.pipe()
                    try:
                        descriptors = [read_fd] * (32 if kind == "ancillary_truncated" else 1)
                        self.gate.sendmsg([self._frame()], [(socket.SOL_SOCKET, socket.SCM_RIGHTS,
                                                             array.array("i", descriptors))])
                    finally:
                        os.close(read_fd)
                        os.close(write_fd)
                self._wait()
                self.assertEqual(self.server.get_counts(), (0, 0, 0))
                self._stop_child()
                self.gate.close()
                self.gate, self.child_gate = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
                self.addCleanup(self.gate.close)
                self.addCleanup(self.child_gate.close)


if __name__ == "__main__":
    unittest.main()
