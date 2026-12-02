"""正式驗收腳本 Fence 保全、前置拒絕、未知回收保留與清理邊界負向測試。"""

import os
from pathlib import Path
import stat
import subprocess

import pytest


_REPO_ROOT = Path(__file__).resolve().parents[3]
_ACCEPTANCE_SCRIPT = _REPO_ROOT / "scripts/testing/run_vector_systemd_system_acceptance.sh"


def _make_fake_systemctl(tmp_path: Path, *, behavior: str = "clean") -> Path:
    script = tmp_path / "fake_systemctl.sh"
    if behavior == "clean":
        body = """#!/usr/bin/env bash
set -euo pipefail
shift # --system
cmd="${1:-}"
case "$cmd" in
  is-system-running) echo "running"; exit 0 ;;
  list-units|list-unit-files|list-jobs) exit 0 ;;
  reset-failed) exit 0 ;;
  *) exit 0 ;;
esac
"""
    elif behavior == "has_unit":
        body = """#!/usr/bin/env bash
set -euo pipefail
shift
cmd="${1:-}"
case "$cmd" in
  is-system-running) echo "running"; exit 0 ;;
  list-units) echo "eaia-vector-embedding-00000000000000000000000000000001.service loaded failed failed"; exit 0 ;;
  *) exit 0 ;;
esac
"""
    elif behavior == "has_job":
        body = """#!/usr/bin/env bash
set -euo pipefail
shift
cmd="${1:-}"
case "$cmd" in
  is-system-running) echo "running"; exit 0 ;;
  list-units|list-unit-files) exit 0 ;;
  list-jobs) echo "123 eaia-vector-embedding-00000000000000000000000000000001.service start running"; exit 0 ;;
  *) exit 0 ;;
esac
"""
    elif behavior == "manager_down":
        body = """#!/usr/bin/env bash
set -euo pipefail
shift
cmd="${1:-}"
case "$cmd" in
  is-system-running) echo "running"; exit 0 ;;
  list-units) echo "Failed to connect to bus" >&2; exit 1 ;;
  *) exit 1 ;;
esac
"""
    else:
        raise ValueError(behavior)
    script.write_text(body, encoding="utf-8")
    script.chmod(0o755)
    return script


def _base_env(tmp_path: Path, systemctl_bin: Path) -> dict[str, str]:
    model_dir = tmp_path / "model"
    model_dir.mkdir(parents=True, exist_ok=True)
    manifest = tmp_path / "manifest.json"
    manifest.write_text("{}", encoding="utf-8")
    cg_root = tmp_path / "cgroup"
    (cg_root / "system.slice").mkdir(parents=True, exist_ok=True)
    t_dir = tmp_path / "transient"
    s_dir = tmp_path / "system"
    t_dir.mkdir(exist_ok=True)
    s_dir.mkdir(exist_ok=True)

    env = dict(os.environ)
    env.update(
        {
            "REQUIRE_ROOT": "0",
            "SKIP_DOCKER_BUILD": "1",
            "RUN_ACCEPTANCE_PYTHON": "0",
            "MODEL_DIR": str(model_dir),
            "MODEL_MANIFEST": str(manifest),
            "LIBEXEC_DST": str(tmp_path / "libexec_target"),
            "ROOTFS_BASE": str(tmp_path / "rootfs_base"),
            "STATE_DIR": str(tmp_path / "state_dir"),
            "SYSTEMCTL_BIN": str(systemctl_bin),
            "CGROUP_ROOT": str(cg_root),
            "TRANSIENT_UNIT_DIR": str(t_dir),
            "SYSTEM_UNIT_DIR": str(s_dir),
        }
    )
    return env


def _run_acceptance(env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(_ACCEPTANCE_SCRIPT)],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=False,
    )


def test_preflight_rejects_existing_state_and_preserves_fence(tmp_path: Path) -> None:
    """既有 STATE_DIR 與持久 Fence (embedding.pending) 存在時，必須安全拒絕且完整保留檔案內容。"""
    systemctl = _make_fake_systemctl(tmp_path, behavior="clean")
    env = _base_env(tmp_path, systemctl)

    state_dir = Path(env["STATE_DIR"])
    state_dir.mkdir(mode=0o700)
    pending = state_dir / "embedding.pending"
    sentinel = "existing-boot\neaia-vector-embedding-11111111111111111111111111111111.service\n99\n"
    pending.write_text(sentinel, encoding="ascii")
    lock = state_dir / "worker.lock"
    lock.write_text("locked-meta", encoding="ascii")

    if Path("/sys/fs/cgroup/cgroup.controllers").is_file():
        env["CGROUP_ROOT"] = "/sys/fs/cgroup"

    res = _run_acceptance(env)
    assert res.returncode == 3
    assert "PREFLIGHT_REJECT" in res.stderr
    assert state_dir.is_dir()
    assert pending.read_text(encoding="ascii") == sentinel
    assert lock.read_text(encoding="ascii") == "locked-meta"


def test_preflight_rejects_dangling_symlink_fence_without_deleting(tmp_path: Path) -> None:
    """懸空 symlink 作為既有路徑或 Fence 時，前置檢查仍須偵測拒絕且不刪除既有資源。"""
    systemctl = _make_fake_systemctl(tmp_path, behavior="clean")
    env = _base_env(tmp_path, systemctl)
    # 使用真實 /sys/fs/cgroup 若為 cgroup2fs，確保能通過 cgroup2fs 檢查而進入路徑與 systemd 檢查
    if Path("/sys/fs/cgroup/cgroup.controllers").is_file():
        env["CGROUP_ROOT"] = "/sys/fs/cgroup"

    libexec = Path(env["LIBEXEC_DST"])
    libexec.symlink_to(tmp_path / "nonexistent_target")
    assert libexec.is_symlink()

    res = _run_acceptance(env)
    assert res.returncode == 3
    assert libexec.is_symlink()


@pytest.mark.skipif(
    not Path("/sys/fs/cgroup/cgroup.controllers").is_file(),
    reason="需要 cgroup2fs 掛載點以通過 cgroup2fs 前置檢查",
)
@pytest.mark.parametrize("behavior", ["has_unit", "has_job", "manager_down"])
def test_preflight_rejects_existing_unit_job_or_manager_failure(tmp_path: Path, behavior: str) -> None:
    """既有 unit、執行中 job 或管理面查核失敗時，必須拒絕執行且不建立或刪除任何受控路徑。"""
    systemctl = _make_fake_systemctl(tmp_path, behavior=behavior)
    env = _base_env(tmp_path, systemctl)
    env["CGROUP_ROOT"] = "/sys/fs/cgroup"

    res = _run_acceptance(env)
    assert res.returncode == 3
    assert "PREFLIGHT_REJECT" in res.stderr
    assert not Path(env["STATE_DIR"]).exists()
    assert not Path(env["ROOTFS_BASE"]).exists()
    assert not Path(env["LIBEXEC_DST"]).exists()


@pytest.mark.skipif(
    not Path("/sys/fs/cgroup/cgroup.controllers").is_file(),
    reason="需要 cgroup2fs 掛載點以通過 cgroup2fs 前置檢查",
)
def test_clean_run_only_cleans_self_created_and_preserves_when_pending_left(tmp_path: Path) -> None:
    """本輪新建資源在無 pending 時安全清理；若殘留 embedding.pending（未知回收）則保留封鎖狀態並回傳非零。"""
    systemctl = _make_fake_systemctl(tmp_path, behavior="clean")
    env = _base_env(tmp_path, systemctl)
    env["CGROUP_ROOT"] = "/sys/fs/cgroup"

    # 1. 正常空跑（無既有資源）：建立後應安全清理
    res_ok = _run_acceptance(env)
    assert res_ok.returncode == 0, f"stderr={res_ok.stderr}"
    assert not Path(env["STATE_DIR"]).exists()
    assert not Path(env["ROOTFS_BASE"]).exists()
    assert not Path(env["LIBEXEC_DST"]).exists()

    # 2. 失敗時無 pending -> 安全清理本輪新建資源
    env2 = _base_env(tmp_path / "case2", systemctl)
    env2["CGROUP_ROOT"] = "/sys/fs/cgroup"
    env2["RUN_ACCEPTANCE_PYTHON"] = "1"
    fake_bin2 = tmp_path / "case2_bin"
    fake_bin2.mkdir()
    fake_py2 = fake_bin2 / "python3"
    fake_py2.write_text(
        """#!/usr/bin/python3
import os, sys
if "STATE_DIR" in os.environ and "UNITS_RECORD_FILE" in os.environ:
    sys.exit(1)
os.execv("/usr/bin/python3", ["/usr/bin/python3", *sys.argv[1:]])
""",
        encoding="utf-8",
    )
    fake_py2.chmod(0o755)
    env2["PATH"] = f"{fake_bin2}:{env2['PATH']}"
    res_fail_no_pending = _run_acceptance(env2)
    assert res_fail_no_pending.returncode != 0
    assert not Path(env2["STATE_DIR"]).exists()

    # 3. 模擬執行期間遺留 embedding.pending（未知回收狀態）：cleanup 必須保留 STATE_DIR、Fence、ROOTFS 與 LIBEXEC
    env3 = _base_env(tmp_path / "case3", systemctl)
    env3["CGROUP_ROOT"] = "/sys/fs/cgroup"
    env3["RUN_ACCEPTANCE_PYTHON"] = "1"
    fake_bin = tmp_path / "case3_bin"
    fake_bin.mkdir()
    fake_py = fake_bin / "python3"
    fake_py.write_text(
        """#!/usr/bin/python3
import os, sys
from pathlib import Path
# 若為 [4/6] 驗收呼叫（有 STATE_DIR 環境變數），寫入 embedding.pending 並以非零結束模擬未知回收
if "STATE_DIR" in os.environ and "UNITS_RECORD_FILE" in os.environ:
    (Path(os.environ["STATE_DIR"]) / "embedding.pending").write_text("boot\\nunit\\n0\\n", encoding="ascii")
    sys.exit(1)
# 其餘呼叫轉發至真實 python3
os.execv("/usr/bin/python3", ["/usr/bin/python3", *sys.argv[1:]])
""",
        encoding="utf-8",
    )
    fake_py.chmod(0o755)
    env3["PATH"] = f"{fake_bin}:{env3['PATH']}"
    res_pending = _run_acceptance(env3)
    assert res_pending.returncode != 0
    assert (Path(env3["STATE_DIR"]) / "embedding.pending").is_file()
    assert (Path(env3["STATE_DIR"]) / "worker.lock").is_file()
    assert Path(env3["ROOTFS_BASE"]).is_dir()
    assert Path(env3["LIBEXEC_DST"]).is_file()
