"""systemd 隔離 Embedding 執行器測試：涵蓋真實 BGE-M3 ONNX、三段交握、撤權零放行、核心 SIGKILL 與持久封鎖。"""

import ctypes
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from src.document_index_worker import UnsafeWorkerConfiguration
from src.index_systemd_embedding import (
    EmbeddingCleanupUnconfirmed,
    SystemdEmbeddingDeployment,
    _cgroup_empty,
    _manager_state,
    systemd_embedding_launcher,
)


_MODEL_DIR = Path("/tmp/eaia-models/bge-m3-5617a9f6")
_MANIFEST = Path("/tmp/eaia-models/bge-m3-5617a9f6.manifest.json")
_GUARD_SO = Path("/tmp/eaia-models/libindex_parser_guard.so")


def _systemd_user_available() -> bool:
    if sys.platform != "linux" or not shutil.which("systemd-run"):
        return False
    res = subprocess.run(
        ["systemctl", "--user", "is-system-running"],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        check=False,
    )
    return res.stdout.strip() in {"running", "degraded"}


def _real_assets_available() -> bool:
    return _MODEL_DIR.is_dir() and _MANIFEST.is_file() and _GUARD_SO.is_file()


def _make_state_dir(base: Path) -> Path:
    state_dir = base / "state"
    state_dir.mkdir(mode=0o700)
    os.chmod(state_dir, 0o700)
    lock_path = state_dir / "worker.lock"
    fd = os.open(lock_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    os.close(fd)
    os.chmod(lock_path, 0o600)
    return state_dir


class IndexSystemdEmbeddingUnitTests(unittest.TestCase):
    """不依賴 systemd daemon 的持久封鎖與回收不明保護單元測試。"""

    def test_pending_marker_blocks_launcher_across_restarts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = _make_state_dir(Path(tmp))
            (state_dir / "embedding.pending").write_text("boot\nunit\njob\n", encoding="ascii")
            cfg = SystemdEmbeddingDeployment(mode="user", allow_user_mode_for_tests=True, state_dir=state_dir)
            with self.assertRaisesRegex(UnsafeWorkerConfiguration, "previous embedding cleanup unconfirmed"):
                with systemd_embedding_launcher(cfg):
                    pass

    def test_existing_pending_not_cleared_by_run_batch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = _make_state_dir(Path(tmp))
            cfg = SystemdEmbeddingDeployment(mode="user", allow_user_mode_for_tests=True, state_dir=state_dir)
            with systemd_embedding_launcher(cfg) as executor:
                (state_dir / "embedding.pending").write_text("boot\nunit\njob\n", encoding="ascii")
                with self.assertRaises(FileExistsError):
                    executor.run_batch(
                        job_id="job-existing",
                        model_spec_hash="a" * 64,
                        dimensions=1024,
                        deadline=time.monotonic() + 10.0,
                        release_texts_hook=lambda: ["hello"],
                    )
            self.assertTrue((state_dir / "embedding.pending").exists())

    def test_reap_timeout_then_kill_confirmed_clears_fence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = _make_state_dir(Path(tmp))
            cfg = SystemdEmbeddingDeployment(mode="user", allow_user_mode_for_tests=True, state_dir=state_dir)
            with systemd_embedding_launcher(cfg) as executor:
                with patch.object(executor, "_start_unit", side_effect=TimeoutError("reap timeout")), \
                     patch.object(executor, "_kill_and_reap", return_value=True):
                    with self.assertRaises(TimeoutError):
                        executor.run_batch(
                            job_id="job-reap-ok",
                            model_spec_hash="a" * 64,
                            dimensions=1024,
                            deadline=time.monotonic() + 10.0,
                            release_texts_hook=lambda: ["hello"],
                        )
            self.assertFalse((state_dir / "embedding.pending").exists())

    def test_cleanup_unconfirmed_preserves_pending_marker(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = _make_state_dir(Path(tmp))
            cfg = SystemdEmbeddingDeployment(mode="user", allow_user_mode_for_tests=True, state_dir=state_dir)
            with systemd_embedding_launcher(cfg) as executor:
                with patch.object(executor, "_start_unit", side_effect=RuntimeError("boom")), \
                     patch.object(executor, "_kill_and_reap", return_value=False):
                    with self.assertRaises(EmbeddingCleanupUnconfirmed) as ctx:
                        executor.run_batch(
                            job_id="job-1",
                            model_spec_hash="a" * 64,
                            dimensions=1024,
                            deadline=time.monotonic() + 10.0,
                            release_texts_hook=lambda: ["hello"],
                        )
            self.assertTrue(ctx.exception.unit_name.startswith("eaia-vector-embedding-"))
            self.assertTrue((state_dir / "embedding.pending").exists())

    def test_system_launcher_script_checks_cgroup2fs_and_controllers(self) -> None:
        script = Path(__file__).resolve().parents[3] / "scripts" / "deployment" / "vector-embedding-systemd"
        text = script.read_text(encoding="utf-8")
        self.assertIn("cgroup2fs", text)
        self.assertIn("/proc/1/root/sys/fs/cgroup/cgroup.controllers", text)
        self.assertNotIn("/proc/1/root/sys/fs/cgroup/cgroup.events", text)
        res = subprocess.run(["sh", "-n", str(script)], capture_output=True, text=True, check=False)
        self.assertEqual(res.returncode, 0, res.stderr)
        bad = subprocess.run(["sh", str(script), "check-empty", "bad"], capture_output=True, text=True, check=False)
        self.assertEqual(bad.returncode, 2)

    def test_system_deployment_rejects_overridden_paths_and_state_dir(self) -> None:
        with self.assertRaises(UnsafeWorkerConfiguration):
            SystemdEmbeddingDeployment(mode="system", state_dir=Path("/tmp/custom-state"))
        with self.assertRaises(UnsafeWorkerConfiguration):
            SystemdEmbeddingDeployment(mode="system", model_dir="/tmp/other-model")
        with self.assertRaises(UnsafeWorkerConfiguration):
            SystemdEmbeddingDeployment(mode="system", rootfs_path="/tmp/other-rootfs")

    def test_reap_manager_state_value_error_fails_closed_to_unconfirmed(self) -> None:
        """模擬注入：管理面輸出解析拋出 ValueError 時，_reap 必須 fail-closed 回傳 False 並保留 Fence。"""
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = _make_state_dir(Path(tmp))
            cfg = SystemdEmbeddingDeployment(mode="user", allow_user_mode_for_tests=True, state_dir=state_dir)
            fake_proc = subprocess.Popen(["/bin/true"])
            fake_proc.wait()
            with systemd_embedding_launcher(cfg) as executor:
                with patch("src.index_systemd_embedding._manager_state", side_effect=ValueError("corrupt property output")):
                    ok = executor._reap(fake_proc, "0" * 32, "eaia-vector-embedding-" + "0" * 32 + ".service", "1" * 32, "/user.slice/x.service", timeout=0.3)
                self.assertFalse(ok)

    def test_kill_and_reap_distinguishes_kernel_sigkill_from_parent_fallback(self) -> None:
        """驗證 _kill_and_reap 能精確區分核心 SIGKILL 先行終止與父程序補救強殺。"""
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = _make_state_dir(Path(tmp))
            cfg = SystemdEmbeddingDeployment(mode="user", allow_user_mode_for_tests=True, state_dir=state_dir)
            unit = "eaia-vector-embedding-" + "a" * 32 + ".service"
            inv = "b" * 32
            cgroup = f"/system.slice/{unit}"
            fake_proc = subprocess.Popen(["/bin/true"])
            fake_proc.wait()

            with systemd_embedding_launcher(cfg) as executor:
                executor.last_run_evidence = {"unit": unit, "invocation": inv, "cgroup": cgroup}
                kernel_killed_state = {
                    "ActiveState": "failed",
                    "InvocationID": inv,
                    "Job": "",
                    "ControlGroup": cgroup,
                    "ActiveEnterTimestampMonotonic": "100",
                    "RuntimeMaxUSec": "20s",
                    "RootDirectory": "/x",
                    "ExecMainCode": "2",
                    "ExecMainStatus": "9",
                    "Result": "signal",
                }
                with patch("src.index_systemd_embedding._manager_state", return_value=kernel_killed_state), \
                     patch.object(executor, "_stop_unit") as mock_stop, \
                     patch.object(executor, "_check_empty", return_value=True):
                    confirmed = executor._kill_and_reap(fake_proc, "a" * 32, unit, inv, cgroup)
                self.assertTrue(confirmed)
                mock_stop.assert_not_called()
                self.assertFalse(executor.last_run_evidence["parent_kill_fallback"])
                self.assertEqual(executor.last_run_evidence["exec_main_code"], "2")
                self.assertEqual(executor.last_run_evidence["exec_main_status"], "9")
                self.assertEqual(executor.last_run_evidence["result"], "signal")

                executor.last_run_evidence = {"unit": unit, "invocation": inv, "cgroup": cgroup}
                active_state = {**kernel_killed_state, "ActiveState": "active", "ExecMainCode": "0", "ExecMainStatus": "0", "Result": "success"}
                stopped_state = {**kernel_killed_state, "ActiveState": "failed"}
                with patch("src.index_systemd_embedding._manager_state", side_effect=[active_state, stopped_state]), \
                     patch.object(executor, "_stop_unit") as mock_stop, \
                     patch.object(executor, "_check_empty", return_value=True):
                    confirmed2 = executor._kill_and_reap(fake_proc, "a" * 32, unit, inv, cgroup)
                self.assertTrue(confirmed2)
                mock_stop.assert_called_once()
                self.assertTrue(executor.last_run_evidence["parent_kill_fallback"])


@unittest.skipUnless(
    _systemd_user_available() and _real_assets_available(),
    "requires Linux systemd --user and real BGE-M3 ONNX + guard assets",
)
class IndexSystemdEmbeddingIntegrationTests(unittest.TestCase):
    """真實 systemd --user + libindex_parser_guard.so + BAAI/bge-m3 ONNX 隔離測試。"""

    def _deployment(self, state_dir: Path) -> SystemdEmbeddingDeployment:
        return SystemdEmbeddingDeployment(
            mode="user",
            allow_user_mode_for_tests=True,
            state_dir=state_dir,
            model_dir=str(_MODEL_DIR),
            manifest_path=str(_MANIFEST),
            guard_so=str(_GUARD_SO),
            startup_timeout_seconds=45.0,
        )

    def _spec_hash(self) -> str:
        from src.embedding_provider import ModelSpec

        raw = json.loads(_MANIFEST.read_text(encoding="utf-8"))
        spec = ModelSpec(
            provider=raw["provider"],
            model=raw["model_id"],
            revision=raw["revision"],
            dimensions=int(raw["dimensions"]),
            input_policy=raw.get("input_policy", "reject_over_limit"),
            normalization=raw.get("normalization", "l2-float32"),
        )
        return spec.spec_hash

    def test_real_bge_m3_handshake_infer_and_reap(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = _make_state_dir(Path(tmp))
            cfg = self._deployment(state_dir)
            events: list[str] = []

            def permit_hook(unit: str, invocation: str) -> None:
                events.append(f"permit:{unit}:{len(invocation)}")

            def release_hook() -> list[str]:
                events.append("release")
                return ["企業採購單核准規範", "安全庫存與補貨門檻"]

            with systemd_embedding_launcher(cfg) as executor:
                vectors = executor.run_batch(
                    job_id="real-embed-1",
                    model_spec_hash=self._spec_hash(),
                    dimensions=1024,
                    deadline=time.monotonic() + 45.0,
                    permit_hook=permit_hook,
                    release_texts_hook=release_hook,
                )

            self.assertEqual(len(vectors), 2)
            self.assertEqual(len(vectors[0]), 1024)
            self.assertEqual(len(events), 2)
            self.assertTrue(events[0].startswith("permit:"))
            self.assertEqual(events[1], "release")
            self.assertFalse((state_dir / "embedding.pending").exists())

    def test_permit_revoked_releases_zero_texts_and_cleans_up(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = _make_state_dir(Path(tmp))
            cfg = self._deployment(state_dir)
            released = False

            def deny_permit(unit: str, invocation: str) -> None:
                raise PermissionError("lease revoked before ARM")

            def release_hook() -> list[str]:
                nonlocal released
                released = True
                return ["should-never-be-read"]

            with systemd_embedding_launcher(cfg) as executor:
                with self.assertRaises(PermissionError):
                    executor.run_batch(
                        job_id="revoked-1",
                        model_spec_hash=self._spec_hash(),
                        dimensions=1024,
                        deadline=time.monotonic() + 45.0,
                        permit_hook=deny_permit,
                        release_texts_hook=release_hook,
                    )

            self.assertFalse(released)
            self.assertFalse((state_dir / "embedding.pending").exists())

    def test_release_hook_revoked_after_ready_releases_zero_texts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = _make_state_dir(Path(tmp))
            cfg = self._deployment(state_dir)

            def fail_release() -> list[str]:
                raise PermissionError("42501 lease revoked at release")

            with systemd_embedding_launcher(cfg) as executor:
                with self.assertRaises(PermissionError):
                    executor.run_batch(
                        job_id="revoked-2",
                        model_spec_hash=self._spec_hash(),
                        dimensions=1024,
                        deadline=time.monotonic() + 45.0,
                        release_texts_hook=fail_release,
                    )

            self.assertFalse((state_dir / "embedding.pending").exists())

    def test_kernel_sigkill_enforced_under_systemd_user(self) -> None:
        unit = f"eaia-embed-kill-{os.getpid()}"
        guard_script = (
            "import ctypes, time\n"
            f"g = ctypes.CDLL({str(_GUARD_SO)!r})\n"
            "g.index_parser_guard.argtypes = [ctypes.c_uint64]\n"
            "g.index_parser_guard.restype = ctypes.c_int\n"
            "assert g.index_parser_guard(time.clock_gettime_ns(time.CLOCK_MONOTONIC) + 500_000_000) == 0\n"
            "time.sleep(10)\n"
        )
        res = subprocess.run(
            [
                "systemd-run",
                "--user",
                "--wait",
                "--pipe",
                "--quiet",
                f"--unit={unit}",
                "--property=KillMode=control-group",
                "--property=KillSignal=SIGKILL",
                sys.executable,
                "-c",
                guard_script,
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=10.0,
            check=False,
        )
        self.assertNotEqual(res.returncode, 0)
        state = _manager_state(unit, 5.0, mode="user")
        self.assertEqual(state.get("ExecMainCode"), "2")
        self.assertEqual(state.get("ExecMainStatus"), "9")

    def test_real_bge_m3_64_chunks_under_seccomp(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = _make_state_dir(Path(tmp))
            cfg = self._deployment(state_dir)
            batch = [f"第 {i} 條：採購金額逾十萬元須經主管核准並留存稽核紀錄。" for i in range(64)]
            with systemd_embedding_launcher(cfg) as executor:
                vectors = executor.run_batch(
                    job_id="real-64",
                    model_spec_hash=self._spec_hash(),
                    dimensions=1024,
                    deadline=time.monotonic() + 60.0,
                    release_texts_hook=lambda: batch,
                )
            self.assertEqual(len(vectors), 64)
            self.assertEqual(len(vectors[0]), 1024)
            self.assertFalse((state_dir / "embedding.pending").exists())

    def test_real_bge_m3_rejects_over_512_tokens_and_nul(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = _make_state_dir(Path(tmp))
            cfg = self._deployment(state_dir)
            too_many_tokens = "採購單 " * 600
            with systemd_embedding_launcher(cfg) as executor:
                with self.assertRaises(Exception):
                    executor.run_batch(
                        job_id="over-512",
                        model_spec_hash=self._spec_hash(),
                        dimensions=1024,
                        deadline=time.monotonic() + 45.0,
                        release_texts_hook=lambda: [too_many_tokens],
                    )
                with self.assertRaises(ValueError):
                    executor.run_batch(
                        job_id="has-nul",
                        model_spec_hash=self._spec_hash(),
                        dimensions=1024,
                        deadline=time.monotonic() + 45.0,
                        release_texts_hook=lambda: ["bad\x00text"],
                    )
            self.assertFalse((state_dir / "embedding.pending").exists())

    def test_real_control_plane_unreachable_via_mount_ns_and_safe_recovery(self) -> None:
        """真實管理面失聯（私有 mount namespace 遮斷 systemd user socket）與實際程序回收確認後才安全復原。"""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            state_dir = _make_state_dir(tmp_path)
            empty_runtime = tmp_path / "empty_runtime"
            empty_runtime.mkdir(mode=0o700)
            unit_record = tmp_path / "unit.txt"
            runtime_dir = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
            self.assertTrue(Path(runtime_dir).is_dir(), f"missing XDG_RUNTIME_DIR: {runtime_dir}")

            child_code = f"""
import os, subprocess, sys, time
from pathlib import Path
from src.index_systemd_embedding import (
    EmbeddingCleanupUnconfirmed,
    SystemdEmbeddingDeployment,
    systemd_embedding_launcher,
)

state_dir = Path({str(state_dir)!r})
cfg = SystemdEmbeddingDeployment(
    mode="user",
    allow_user_mode_for_tests=True,
    state_dir=state_dir,
    model_dir={str(_MODEL_DIR)!r},
    manifest_path={str(_MANIFEST)!r},
    guard_so={str(_GUARD_SO)!r},
)
captured_unit = []
def _permit(unit, inv):
    captured_unit.append(unit)
    from src.index_systemd_embedding import _manager_state
    cg = _manager_state(unit, 2.0, mode="user")["ControlGroup"]
    Path({str(unit_record)!r}).write_text(unit + "\\n" + cg, encoding="ascii")
    return time.monotonic() + 20.0

def _release_and_sever_control_plane():
    subprocess.run(["mount", "--bind", {str(empty_runtime)!r}, {runtime_dir!r}], check=True)
    raise RuntimeError("trigger cleanup under real unreachable control plane")

with systemd_embedding_launcher(cfg) as executor:
    try:
        executor.run_batch(
            job_id="real-cp-loss",
            model_spec_hash={self._spec_hash()!r},
            dimensions=1024,
            deadline=time.monotonic() + 45.0,
            permit_hook=_permit,
            release_texts_hook=_release_and_sever_control_plane,
        )
    except EmbeddingCleanupUnconfirmed as exc:
        assert exc.unit_name == captured_unit[0]
        print("UNCONFIRMED_OK:" + exc.unit_name)
        sys.exit(0)
sys.exit(9)
"""
            env = dict(os.environ)
            env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1])
            proc = subprocess.run(
                ["unshare", "-Ur", "-m", sys.executable, "-c", child_code],
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=45.0,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, f"out={proc.stdout}, err={proc.stderr}")
            self.assertIn("UNCONFIRMED_OK:", proc.stdout)
            lines = unit_record.read_text(encoding="ascii").strip().splitlines()
            unit_name, recorded_cgroup = lines[0], lines[1]
            self.assertTrue((state_dir / "embedding.pending").is_file())

            cfg = self._deployment(state_dir)
            with self.assertRaises(UnsafeWorkerConfiguration) as ctx:
                with systemd_embedding_launcher(cfg):
                    pass
            self.assertIn("previous embedding cleanup unconfirmed", str(ctx.exception))

            try:
                subprocess.run(["systemctl", "--user", "kill", "--signal=SIGKILL", "--kill-whom=all", unit_name], check=False)
                subprocess.run(["systemctl", "--user", "stop", unit_name], check=False)

                deadline = time.monotonic() + 10.0
                reaped = False
                while time.monotonic() < deadline:
                    st = _manager_state(unit_name, 2.0, mode="user")
                    cgroup = st["ControlGroup"] or recorded_cgroup
                    if st["ActiveState"] in {"inactive", "failed"} and not st["Job"] and _cgroup_empty(cgroup):
                        reaped = True
                        break
                    time.sleep(0.05)
                self.assertTrue(reaped, f"trusted control plane could not confirm cgroup empty for {unit_name}")
            finally:
                subprocess.run(["systemctl", "--user", "reset-failed", unit_name], check=False)

            (state_dir / "embedding.pending").unlink()
            with systemd_embedding_launcher(cfg) as executor2:
                self.assertIsNotNone(executor2)

    def test_actual_process_unconfirmed_in_cgroup_preserves_fence(self) -> None:
        """實際程序仍在 cgroup 中運行（非 Mock）時，_cgroup_empty 必回傳 False，直到程序真實終止。"""
        unit = f"eaia-vector-embedding-{os.urandom(16).hex()}" + ".service"
        proc = subprocess.Popen(
            [
                "systemd-run", "--user", "--wait", "--pipe", "--quiet",
                f"--unit={unit}",
                "--property=KillMode=control-group",
                "--property=KillSignal=SIGKILL",
                sys.executable, "-c", "import time; print('UP', flush=True); time.sleep(20)",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
        )
        try:
            line = proc.stdout.readline().strip()
            self.assertEqual(line, "UP")
            st = _manager_state(unit, 5.0, mode="user")
            self.assertEqual(st["ActiveState"], "active")
            cgroup = st["ControlGroup"]
            self.assertFalse(_cgroup_empty(cgroup))

            subprocess.run(["systemctl", "--user", "kill", "--signal=SIGKILL", "--kill-whom=all", unit], check=True)
            subprocess.run(["systemctl", "--user", "stop", unit], check=False)
            proc.wait(timeout=10.0)
            deadline = time.monotonic() + 10.0
            while time.monotonic() < deadline and not _cgroup_empty(cgroup):
                time.sleep(0.05)
            self.assertTrue(_cgroup_empty(cgroup))
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
            subprocess.run(["systemctl", "--user", "reset-failed", unit], check=False)
