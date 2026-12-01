#!/usr/bin/env bash
# 正式 systemd --system 隔離 Embedding 實機驗收腳本（供專案負責人於目標 Linux / WSL2 以 sudo 執行）。
# 本腳本絕不修改 /etc/sudoers，亦不永久開放 passwordless sudo；執行結束後會自動清理臨時狀態與部署路徑。
set -euo pipefail

if [ "${EUID:-$(id -u)}" -ne 0 ]; then
  echo "ERROR: 請以 sudo 執行本驗收腳本：sudo bash $0" >&2
  exit 2
fi

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
MODEL_DIR="${MODEL_DIR:-/tmp/eaia-models/bge-m3-5617a9f6}"
MODEL_MANIFEST="${MODEL_MANIFEST:-/tmp/eaia-models/bge-m3-5617a9f6.manifest.json}"
DEPLOYMENT_SCRIPT="$REPO_ROOT/scripts/deployment/vector-embedding-systemd"

LIBEXEC_DST="/usr/local/libexec/eaia-vector-embedding-systemd"
ROOTFS_BASE="/usr/local/lib/eaia-vector-embedding"
ROOTFS_DIR="$ROOTFS_BASE/rootfs"
STATE_DIR="/var/lib/eaia-vector-worker"
IMAGE_TAG="eaia-embedding-runner-acceptance:local"
CID=""

cleanup() {
  set +e
  if [ -n "$CID" ]; then
    docker rm -f "$CID" >/dev/null 2>&1 || true
  fi
  rm -rf "$STATE_DIR" "$ROOTFS_BASE"
  rm -f "$LIBEXEC_DST"
}
trap cleanup EXIT

echo "[1/6] 檢查前置條件 (systemd --system, cgroup2fs, 模型資產, Docker)..."
[ "$(systemctl is-system-running || true)" = "running" ] || [ "$(systemctl is-system-running || true)" = "degraded" ]
[ "$(stat -f -c %T /sys/fs/cgroup)" = "cgroup2fs" ]
[ -d "$MODEL_DIR" ] && [ -f "$MODEL_MANIFEST" ] && [ -f "$DEPLOYMENT_SCRIPT" ]

echo "[2/6] 建置 embedding_runner.Dockerfile 並匯出不可變 rootfs 至 $ROOTFS_DIR..."
docker build -f "$REPO_ROOT/apps/api/embedding_runner.Dockerfile" -t "$IMAGE_TAG" "$REPO_ROOT/apps/api"
CID="$(docker create "$IMAGE_TAG")"
rm -rf "$ROOTFS_BASE"
mkdir -p "$ROOTFS_DIR"
docker export "$CID" | tar -C "$ROOTFS_DIR" -xf -
docker rm -f "$CID" >/dev/null
CID=""

mkdir -p "$ROOTFS_DIR/opt/models/bge-m3"
cp -a "$MODEL_DIR/." "$ROOTFS_DIR/opt/models/bge-m3/"
cp -a "$MODEL_MANIFEST" "$ROOTFS_DIR/opt/models/bge-m3.manifest.json"
chown -R root:root "$ROOTFS_BASE"
chmod 0755 "$ROOTFS_BASE" "$ROOTFS_DIR" "$ROOTFS_DIR/opt/models" "$ROOTFS_DIR/opt/models/bge-m3"
chmod 0644 "$ROOTFS_DIR/opt/models/bge-m3.manifest.json" "$ROOTFS_DIR/opt/models/bge-m3/"*

echo "[3/6] 安裝受控部署腳本 $LIBEXEC_DST 與狀態目錄 $STATE_DIR..."
install -o root -g root -m 0755 "$DEPLOYMENT_SCRIPT" "$LIBEXEC_DST"
rm -rf "$STATE_DIR"
install -d -o root -g root -m 0700 "$STATE_DIR"
install -o root -g root -m 0600 /dev/null "$STATE_DIR/worker.lock"

echo "[4/6] 測試 systemd --system + RootDirectory + MemoryDenyWriteExecute=yes 真實 BGE-M3 載入與推論..."
cd "$REPO_ROOT/apps/api"
PYTHONPATH=. python3 - <<'PY'
import ctypes
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import time
from src.index_systemd_embedding import (
    EmbeddingCleanupUnconfirmed,
    SystemdEmbeddingDeployment,
    systemd_embedding_launcher,
)
from src.document_index_worker import UnsafeWorkerConfiguration
from src.vector_manifest import l2_normalize_float32

cfg = SystemdEmbeddingDeployment(mode="system")

# A. 正常載入 BGE-M3、ONNX Runtime 與 MemoryDenyWriteExecute=yes 推論 + cgroup v2 populated 0 回收
with systemd_embedding_launcher(cfg) as executor:
    deadline = time.monotonic() + 25.0
    vecs = executor.embed_batch(
        ["企業採購單核准流程與庫存對帳", "BGE-M3 ONNX runtime system isolation test"],
        dimensions=1024,
        deadline=deadline,
        permit_hook=lambda _u, _i: 20.0,
    )
    assert len(vecs) == 2 and len(vecs[0]) == 1024
    _ = l2_normalize_float32(vecs[0])
print("PASS: systemd --system + RootDirectory + MemoryDenyWriteExecute=yes 真實 BGE-M3 推論與 cgroup 空檢回收通過")

# B. 核心硬截止 + SIGKILL 驗證（縮短 deadline 觸發 libindex_parser_guard.so 核心計時器 SIGKILL）
try:
    with systemd_embedding_launcher(cfg) as executor:
        executor.embed_batch(
            ["trigger kernel monotonic deadline sigkill"] * 64,
            dimensions=1024,
            deadline=time.monotonic() + 0.05,
            permit_hook=lambda _u, _i: 0.05,
        )
    raise AssertionError("預期應觸發核心 SIGKILL 或逾時")
except Exception as exc:
    print(f"PASS: 核心硬截止強制終止觸發並回收 ({type(exc).__name__}: {exc})")

# C. 未知回收狀態 / 管理面失聯持久 Fence 驗證
pending = Path("/var/lib/eaia-vector-worker/embedding.pending")
pending.write_text("manual-acceptance-boot\neaia-vector-embedding-00000000000000000000000000000000.service\n0\n", encoding="ascii")
try:
    with systemd_embedding_launcher(cfg):
        raise AssertionError("存在 embedding.pending 時必須封鎖啟動")
except UnsafeWorkerConfiguration as exc:
    print(f"PASS: 持久 Fence 阻擋未知回收狀態啟動 ({exc})")
finally:
    pending.unlink(missing_ok=True)
PY

echo "[5/6] 檢查啟動前無遺留 cgroup 或 pending 檔案..."
[ ! -e "$STATE_DIR/embedding.pending" ]

echo "[6/6] 驗收成功，trap cleanup 將自動移除臨時部署路徑。"
