#!/usr/bin/env bash
# 正式 systemd --system 隔離 Embedding 實機驗收腳本（供專案負責人於目標 Linux / WSL2 以 sudo 執行）。
# 本腳本絕不修改 /etc/sudoers，亦不永久開放 passwordless sudo；
# 嚴格執行前置資源與持久 Fence 保全檢查，僅清理本輪原子建立且已確認安全回收的資源。
set -euo pipefail

REQUIRE_ROOT="${REQUIRE_ROOT:-1}"
if [ "$REQUIRE_ROOT" = "1" ] && [ "${EUID:-$(id -u)}" -ne 0 ]; then
  echo "ERROR: 請以 sudo 執行本驗收腳本：sudo bash $0" >&2
  exit 2
fi

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
MODEL_DIR="${MODEL_DIR:-/tmp/eaia-models/bge-m3-5617a9f6}"
MODEL_MANIFEST="${MODEL_MANIFEST:-/tmp/eaia-models/bge-m3-5617a9f6.manifest.json}"
DEPLOYMENT_SCRIPT="${DEPLOYMENT_SCRIPT:-$REPO_ROOT/scripts/deployment/vector-embedding-systemd}"

LIBEXEC_DST="${LIBEXEC_DST:-/usr/local/libexec/eaia-vector-embedding-systemd}"
ROOTFS_BASE="${ROOTFS_BASE:-/usr/local/lib/eaia-vector-embedding}"
ROOTFS_DIR="$ROOTFS_BASE/rootfs"
STATE_DIR="${STATE_DIR:-/var/lib/eaia-embedding-worker}"
SYSTEMCTL_BIN="${SYSTEMCTL_BIN:-/usr/bin/systemctl}"
CGROUP_ROOT="${CGROUP_ROOT:-/sys/fs/cgroup}"
PROC1_CGROUP_ROOT="${PROC1_CGROUP_ROOT:-/proc/1/root/sys/fs/cgroup}"
TRANSIENT_UNIT_DIR="${TRANSIENT_UNIT_DIR:-/run/systemd/transient}"
SYSTEM_UNIT_DIR="${SYSTEM_UNIT_DIR:-/etc/systemd/system}"
IMAGE_TAG="${IMAGE_TAG:-eaia-embedding-runner-acceptance:local}"
PREFLIGHT_ONLY="${PREFLIGHT_ONLY:-0}"
SKIP_DOCKER_BUILD="${SKIP_DOCKER_BUILD:-0}"
RUN_ACCEPTANCE_PYTHON="${RUN_ACCEPTANCE_PYTHON:-1}"

CID=""
CREATED_LIBEXEC=0
CREATED_ROOTFS=0
CREATED_STATE_DIR=0
CREATED_LOCK=0
PRESERVE_FENCE_ON_EXIT=0
UNITS_RECORD_FILE="$(mktemp)"
UNCONFIRMED_MARKER_FILE="$(mktemp)"
rm -f "$UNCONFIRMED_MARKER_FILE"

cleanup() {
  local exit_code=$?
  set +e

  if [ -n "$CID" ]; then
    docker rm -f "$CID" >/dev/null 2>&1 || true
  fi

  # 若發生未確認回收、或 STATE_DIR 中存在持久 Fence (embedding.pending / symlink)，
  # 嚴禁刪除 STATE_DIR、ROOTFS_BASE 與 LIBEXEC_DST，必須保留封鎖狀態。
  if [ "$PRESERVE_FENCE_ON_EXIT" -eq 1 ] || [ -e "$UNCONFIRMED_MARKER_FILE" ] || [ -e "$STATE_DIR/embedding.pending" ] || [ -L "$STATE_DIR/embedding.pending" ]; then
    echo "WARNING: 偵測到未確認回收或既有持久 Fence，保留 $STATE_DIR 與相關受控路徑以維持封鎖狀態。" >&2
    rm -f "$UNITS_RECORD_FILE" "$UNCONFIRMED_MARKER_FILE" "$UNCONFIRMED_MARKER_FILE"
    if [ "$exit_code" -eq 0 ]; then
      exit 4
    fi
    exit "$exit_code"
  fi

  # 僅針對本輪建立之 unit 執行確認空檢與精確 reset-failed
  if [ -s "$UNITS_RECORD_FILE" ]; then
    while IFS= read -r unit_name; do
      [ -n "$unit_name" ] || continue
      if [[ "$unit_name" =~ ^eaia-vector-embedding-([0-9a-f]{32})\.service$ ]]; then
        local inst="${BASH_REMATCH[1]}"
        if [ -x "$LIBEXEC_DST" ]; then
          if ! "$LIBEXEC_DST" check-empty "$inst"; then
            echo "WARNING: 本輪 unit $unit_name 尚未確認回收，保留封鎖狀態。" >&2
            rm -f "$UNITS_RECORD_FILE" "$UNCONFIRMED_MARKER_FILE"
            exit 4
          fi
        fi
        timeout 5s "$SYSTEMCTL_BIN" --system reset-failed "$unit_name" >/dev/null 2>&1 || true
      fi
    done < "$UNITS_RECORD_FILE"
  fi
  rm -f "$UNITS_RECORD_FILE" "$UNCONFIRMED_MARKER_FILE"

  # 再次確認無殘留 unit 或 cgroup 目錄
  if [ "$CREATED_STATE_DIR" -eq 1 ]; then
    local remaining_units=""
    if ! remaining_units="$(timeout 5s "$SYSTEMCTL_BIN" --system list-units --all --full --no-legend --plain 'eaia-vector-embedding-*.service' 2>/dev/null)"; then
      echo "WARNING: 清理前管理面查核失敗，保留 $STATE_DIR 以維持安全狀態。" >&2
      exit 4
    fi
    if [ -n "$remaining_units" ]; then
      echo "WARNING: 清理前仍有殘留 unit，保留 $STATE_DIR。" >&2
      exit 4
    fi
    shopt -s nullglob
    local cg_left=("$CGROUP_ROOT/system.slice"/eaia-vector-embedding-*.service)
    if [ "$REQUIRE_ROOT" = "1" ]; then
      cg_left+=("$PROC1_CGROUP_ROOT/system.slice"/eaia-vector-embedding-*.service)
    fi
    shopt -u nullglob
    if [ "${#cg_left[@]}" -gt 0 ]; then
      echo "WARNING: 清理前仍有殘留 cgroup (${cg_left[*]})，保留 $STATE_DIR。" >&2
      exit 4
    fi

    # 若 worker.lock 存在且為本輪建立，須取得非阻塞 flock 後才移除
    if [ "$CREATED_LOCK" -eq 1 ] && [ -f "$STATE_DIR/worker.lock" ] && [ ! -L "$STATE_DIR/worker.lock" ]; then
      if ! python3 - "$STATE_DIR/worker.lock" <<'PY'
import fcntl, os, sys
fd = os.open(sys.argv[1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
try:
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
finally:
    os.close(fd)
PY
      then
        echo "WARNING: 無法取得 worker.lock 獨占鎖，保留 $STATE_DIR。" >&2
        exit 4
      fi
      rm -f "$STATE_DIR/worker.lock"
    fi
    rmdir "$STATE_DIR" 2>/dev/null || true
  fi

  if [ "$CREATED_ROOTFS" -eq 1 ]; then
    rm -rf "$ROOTFS_BASE"
  fi
  if [ "$CREATED_LIBEXEC" -eq 1 ]; then
    rm -f "$LIBEXEC_DST"
  fi
  exit "$exit_code"
}
trap cleanup EXIT

fail_preflight() {
  echo "PREFLIGHT_REJECT: $1" >&2
  exit 3
}

echo "[1/6] 前置安全檢查（先於任何建立或寫入操作）..."
sys_state=""
if ! sys_state="$(timeout 5s "$SYSTEMCTL_BIN" --system is-system-running 2>/dev/null)"; then
  # systemctl is-system-running 在 degraded 時會回傳非 0，但輸出為 "degraded"
  if [ "$sys_state" != "degraded" ]; then
    fail_preflight "systemd --system 狀態異常或管理面不可達 (state=${sys_state:-unknown})"
  fi
fi
if [ "$sys_state" != "running" ] && [ "$sys_state" != "degraded" ]; then
  fail_preflight "systemd --system 未處於 running/degraded 狀態 (state=$sys_state)"
fi

[ "$(stat -f -c %T "$CGROUP_ROOT" 2>/dev/null || true)" = "cgroup2fs" ] || fail_preflight "$CGROUP_ROOT 非 cgroup2fs"
if [ "$REQUIRE_ROOT" = "1" ]; then
  [ "$(stat -f -c %T "$PROC1_CGROUP_ROOT" 2>/dev/null || true)" = "cgroup2fs" ] || fail_preflight "$PROC1_CGROUP_ROOT 非 cgroup2fs"
fi
[ -d "$MODEL_DIR" ] && [ -f "$MODEL_MANIFEST" ] && [ -f "$DEPLOYMENT_SCRIPT" ] || fail_preflight "缺少模型資產或部署腳本"

# 檢查既有部署路徑、狀態目錄、鎖檔、Fence 與 unit 檔（含懸空 symlink）
for existing_path in \
  "$LIBEXEC_DST" \
  "$ROOTFS_BASE" \
  "$STATE_DIR" \
  "$STATE_DIR/worker.lock" \
  "$STATE_DIR/embedding.pending"
do
  if [ -e "$existing_path" ] || [ -L "$existing_path" ]; then
    fail_preflight "偵測到既有受控路徑或持久 Fence，拒絕覆寫或清理: $existing_path"
  fi
done

shopt -s nullglob
existing_unit_files=(
  "$TRANSIENT_UNIT_DIR"/eaia-vector-embedding-*.service
  "$SYSTEM_UNIT_DIR"/eaia-vector-embedding-*.service
)
existing_cgroups=("$CGROUP_ROOT/system.slice"/eaia-vector-embedding-*.service)
if [ "$REQUIRE_ROOT" = "1" ]; then
  existing_cgroups+=("$PROC1_CGROUP_ROOT/system.slice"/eaia-vector-embedding-*.service)
fi
shopt -u nullglob

if [ "${#existing_unit_files[@]}" -gt 0 ]; then
  fail_preflight "偵測到既有 unit 定義檔: ${existing_unit_files[*]}"
fi
if [ "${#existing_cgroups[@]}" -gt 0 ]; then
  fail_preflight "偵測到既有 embedding cgroup: ${existing_cgroups[*]}"
fi

# 嚴禁以 || true 遮蔽管理面查核失敗
active_units=""
if ! active_units="$(timeout 5s "$SYSTEMCTL_BIN" --system list-units --all --full --no-legend --plain 'eaia-vector-embedding-*.service')"; then
  fail_preflight "systemctl list-units 查核失敗（管理面狀態不明）"
fi
if [ -n "$active_units" ]; then
  fail_preflight "偵測到既有 eaia-vector-embedding unit: $active_units"
fi

all_unit_files=""
if ! all_unit_files="$(timeout 5s "$SYSTEMCTL_BIN" --system list-unit-files --full --no-legend)"; then
  fail_preflight "systemctl list-unit-files 查核失敗（管理面狀態不明）"
fi
unit_files="$(printf '%s\n' "$all_unit_files" | grep -E '^eaia-vector-embedding-.*\.service([[:space:]]|$)' || true)"
if [ -n "$unit_files" ]; then
  fail_preflight "偵測到既有 eaia-vector-embedding unit-file: $unit_files"
fi

active_jobs=""
if ! active_jobs="$(timeout 5s "$SYSTEMCTL_BIN" --system list-jobs --full --no-legend 'eaia-vector-embedding-*.service')"; then
  fail_preflight "systemctl list-jobs 查核失敗（管理面狀態不明）"
fi
if [ -n "$active_jobs" ]; then
  fail_preflight "偵測到執行中 eaia-vector-embedding job: $active_jobs"
fi

if [ "$PREFLIGHT_ONLY" = "1" ]; then
  echo "PREFLIGHT_OK: 所有前置檢查通過（PREFLIGHT_ONLY=1）。"
  exit 0
fi

echo "[2/6] 原子建立受控目錄並建置不可變 rootfs 至 $ROOTFS_DIR..."
mkdir -m 0755 "$ROOTFS_BASE"
CREATED_ROOTFS=1

if [ "$SKIP_DOCKER_BUILD" != "1" ]; then
  docker build -f "$REPO_ROOT/apps/api/embedding_runner.Dockerfile" -t "$IMAGE_TAG" "$REPO_ROOT/apps/api"
  CID="$(docker create "$IMAGE_TAG")"
  mkdir -m 0755 "$ROOTFS_DIR"
  docker export "$CID" | tar -C "$ROOTFS_DIR" -xf -
  docker rm -f "$CID" >/dev/null
  CID=""

  mkdir -p "$ROOTFS_DIR/opt/models/bge-m3"
  cp -a "$MODEL_DIR/." "$ROOTFS_DIR/opt/models/bge-m3/"
  cp -a "$MODEL_MANIFEST" "$ROOTFS_DIR/opt/models/bge-m3.manifest.json"
  chown -R root:root "$ROOTFS_BASE"
  chmod 0755 "$ROOTFS_BASE" "$ROOTFS_DIR" "$ROOTFS_DIR/opt/models" "$ROOTFS_DIR/opt/models/bge-m3"
  chmod 0644 "$ROOTFS_DIR/opt/models/bge-m3.manifest.json" "$ROOTFS_DIR/opt/models/bge-m3/"*
fi

echo "[3/6] 原子安裝受控部署腳本 $LIBEXEC_DST 與狀態目錄 $STATE_DIR..."
python3 - "$DEPLOYMENT_SCRIPT" "$LIBEXEC_DST" <<'PY'
import os, sys
src, dst = sys.argv[1], sys.argv[2]
with open(src, "rb") as f:
    data = f.read()
fd = os.open(dst, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o755)
try:
    os.write(fd, data)
    os.fsync(fd)
finally:
    os.close(fd)
PY
CREATED_LIBEXEC=1

mkdir -m 0700 "$STATE_DIR"
CREATED_STATE_DIR=1

python3 - "$STATE_DIR/worker.lock" <<'PY'
import os, sys
fd = os.open(sys.argv[1], os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
os.close(fd)
PY
CREATED_LOCK=1

if [ "$RUN_ACCEPTANCE_PYTHON" != "1" ]; then
  echo "SKIP_PYTHON_ACCEPTANCE: RUN_ACCEPTANCE_PYTHON=$RUN_ACCEPTANCE_PYTHON"
  exit 0
fi

echo "[4/6] 測試 systemd --system + RootDirectory + MemoryDenyWriteExecute=yes 真實 BGE-M3 載入、硬截止與持久 Fence..."
cd "$REPO_ROOT/apps/api"
if ! PYTHONPATH=. UNITS_RECORD_FILE="$UNITS_RECORD_FILE" UNCONFIRMED_MARKER_FILE="$UNCONFIRMED_MARKER_FILE" STATE_DIR="$STATE_DIR" LIBEXEC_DST="$LIBEXEC_DST" ROOTFS_DIR="$ROOTFS_DIR" PROC1_CGROUP_ROOT="$PROC1_CGROUP_ROOT" python3 - <<'PY'
import os
from pathlib import Path
import time
from uuid import uuid4

from src.document_index_worker import UnsafeWorkerConfiguration
from src.embedding_provider import ModelSpec
from src.index_systemd_embedding import (
    EmbeddingCleanupUnconfirmed,
    SystemdEmbeddingDeployment,
    systemd_embedding_launcher,
)
from src.vector_manifest import encode_vector

state_dir = Path(os.environ["STATE_DIR"])
units_file = Path(os.environ["UNITS_RECORD_FILE"])
proc1_cg_root = Path(os.environ["PROC1_CGROUP_ROOT"])
cfg = SystemdEmbeddingDeployment(
    mode="system",
    state_dir=state_dir,
    launcher_path=os.environ["LIBEXEC_DST"],
    rootfs_path=os.environ["ROOTFS_DIR"],
)
spec = ModelSpec(
    provider="onnx-local",
    model="BAAI/bge-m3",
    revision="5617a9f61b028005a4858fdac845db406aefb181",
    dimensions=1024,
    input_policy="reject_over_limit",
    normalization="l2-float32",
)

def _record_unit(unit: str) -> None:
    with units_file.open("a", encoding="ascii") as f:
        f.write(unit + "\n")

def _verify_direct_cgroup_empty(cgroup: str) -> None:
    assert cgroup.startswith("/system.slice/eaia-vector-embedding-"), f"unexpected cgroup: {cgroup}"
    rel = cgroup.lstrip("/")
    for root in (proc1_cg_root, Path("/sys/fs/cgroup")):
        if not (root / "cgroup.controllers").is_file():
            continue
        cg_dir = root / rel
        if not cg_dir.exists():
            continue
        events = (cg_dir / "cgroup.events").read_text(encoding="ascii")
        assert "populated 0\n" in events, f"cgroup still populated in {cg_dir}: {events!r}"
        procs = (cg_dir / "cgroup.procs").read_text(encoding="ascii").strip()
        assert procs == "", f"cgroup still has procs in {cg_dir}: {procs!r}"

# A. 正常載入 BGE-M3、ONNX Runtime 與 MemoryDenyWriteExecute=yes 推論 + cgroup v2 populated 0 回收
with systemd_embedding_launcher(cfg) as executor:
    deadline = time.monotonic() + 25.0
    vecs = executor.run_batch(
        job_id=uuid4(),
        model_spec_hash=spec.spec_hash,
        dimensions=1024,
        deadline=deadline,
        permit_hook=lambda u, _i: (_record_unit(u), time.monotonic() + 20.0)[1],
        release_texts_hook=lambda: ["企業採購單核准流程與庫存對帳", "BGE-M3 ONNX runtime system isolation test"],
    )
    assert len(vecs) == 2 and len(vecs[0]) == 1024
    assert len(encode_vector(vecs[0])) == 4096
    ev_a = executor.last_run_evidence
    assert ev_a is not None and ev_a["cgroup"]
    _verify_direct_cgroup_empty(ev_a["cgroup"])
    assert not (state_dir / "embedding.pending").exists()
print("PASS: systemd --system + RootDirectory + MemoryDenyWriteExecute=yes 真實 BGE-M3 推論與直接 cgroup 空檢回收通過")

# B. 核心硬截止 + SIGKILL 驗證（嚴格禁止 except Exception 吞噬 AssertionError / EmbeddingCleanupUnconfirmed / 無關例外）
captured = {}
def _permit_b(unit: str, invocation: str) -> float:
    _record_unit(unit)
    captured["unit"] = unit
    captured["invocation"] = invocation
    return time.monotonic() + 0.8

hard_deadline_exc: BaseException | None = None
with systemd_embedding_launcher(cfg) as executor:
    try:
        executor.run_batch(
            job_id=uuid4(),
            model_spec_hash=spec.spec_hash,
            dimensions=1024,
            deadline=time.monotonic() + 20.0,
            permit_hook=_permit_b,
            release_texts_hook=lambda: ["trigger kernel monotonic deadline sigkill with long payload " * 10] * 64,
        )
    except EmbeddingCleanupUnconfirmed:
        Path(os.environ["UNCONFIRMED_MARKER_FILE"]).write_text("1\n", encoding="ascii")
        raise
    except (EOFError, TimeoutError) as exc:
        hard_deadline_exc = exc

if hard_deadline_exc is None:
    raise AssertionError("預期應觸發核心 SIGKILL 或逾時，但 run_batch 異常正常返回")

ev_b = executor.last_run_evidence
assert ev_b is not None, "缺少核心硬截止執行證據"
assert ev_b["unit"] == captured["unit"], f"unit mismatch: {ev_b}"
assert ev_b["invocation"] == captured["invocation"], f"invocation mismatch: {ev_b}"
assert ev_b["armed_deadline_ns"] is not None, "尚未將截止時間交予核心計時器"
assert ev_b["runtime_usec"] is not None and ev_b["runtime_usec"] >= 5_000_000, f"RuntimeMaxUSec 太短: {ev_b}"
assert ev_b["parent_kill_fallback"] is False, (
    f"必須由核心計時器 SIGKILL 先行終止，而非父程序逾時後補救強殺: {ev_b}"
)
assert ev_b["exec_main_code"] == "2" and ev_b["exec_main_status"] == "9", (
    f"未觀察到核心 SIGKILL (ExecMainCode=2, ExecMainStatus=9): {ev_b}"
)
assert ev_b["result"] == "signal", f"systemd Result 非 signal: {ev_b}"
_verify_direct_cgroup_empty(ev_b["cgroup"])
assert not (state_dir / "embedding.pending").exists(), "確認回收後 embedding.pending 應已清除"
print(
    f"PASS: 核心硬截止強制終止觸發並直接驗證 cgroup 回收 "
    f"(unit={ev_b['unit']}, inv={ev_b['invocation']}, exc={type(hard_deadline_exc).__name__}, "
    f"ExecMainCode={ev_b['exec_main_code']}, ExecMainStatus={ev_b['exec_main_status']}, Result={ev_b['result']})"
)

# C. 未知回收狀態 / 管理面失聯持久 Fence 驗證（僅於 A、B 皆通過且無既有 pending 時執行）
pending = state_dir / "embedding.pending"
assert not pending.exists() and not pending.is_symlink(), "案例 C 前不應存在既有 embedding.pending"
sentinel = "manual-acceptance-boot\neaia-vector-embedding-00000000000000000000000000000000.service\n0\n"
pending.write_text(sentinel, encoding="ascii")
try:
    with systemd_embedding_launcher(cfg):
        raise AssertionError("存在 embedding.pending 時必須封鎖啟動")
except UnsafeWorkerConfiguration as exc:
    assert "previous embedding cleanup unconfirmed" in str(exc)
    print(f"PASS: 持久 Fence 阻擋未知回收狀態啟動 ({exc})")
finally:
    if pending.is_file() and not pending.is_symlink() and pending.read_text(encoding="ascii") == sentinel:
        pending.unlink()
PY
then
  exit 1
fi

echo "[5/6] 檢查結束前無遺留 cgroup 或 pending 檔案..."
if [ -e "$STATE_DIR/embedding.pending" ] || [ -L "$STATE_DIR/embedding.pending" ]; then
  PRESERVE_FENCE_ON_EXIT=1
  exit 4
fi

echo "[6/6] 驗收成功，trap cleanup 將安全清理本輪建立的臨時部署路徑。"
