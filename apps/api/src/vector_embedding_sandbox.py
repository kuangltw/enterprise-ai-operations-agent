"""隔離 Embedding 子程序：離線載入 BGE-M3 ONNX、安裝核心硬截止與 TSYNC seccomp 後，僅單次接收批次並輸出向量。"""

import ctypes
import json
import logging
import os
from pathlib import Path
import re
import struct
import sys

from src.embedding_provider import ModelSpec
from src.vector_embedding_runner import (
    MAX_BATCH_CHUNKS,
    ModelArtifactManifest,
    OnnxBgeM3Provider,
)

logging.disable(logging.CRITICAL)

MAX_REQUEST_BYTES = 1_500_000
MAX_RESPONSE_BYTES = 8_000_000
_DEFAULT_GUARD_SO = "/opt/libindex_parser_guard.so"


def _read_exact(fd: int, size: int) -> bytes:
    buf = bytearray()
    while len(buf) < size:
        chunk = os.read(fd, size - len(buf))
        if not chunk:
            raise EOFError("unexpected EOF on embedding channel")
        buf.extend(chunk)
    return bytes(buf)


def _read_line(fd: int, max_len: int = 128) -> bytes:
    buf = bytearray()
    while len(buf) < max_len:
        ch = os.read(fd, 1)
        if not ch:
            raise EOFError("unexpected EOF reading control line")
        buf.extend(ch)
        if ch == b"\n":
            return bytes(buf)
    raise ValueError("control line exceeded max length")


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    sent = 0
    while sent < len(view):
        n = os.write(fd, view[sent:])
        if n <= 0:
            raise RuntimeError("short write on embedding channel")
        sent += n


def _load_manifest(manifest_path: Path) -> tuple[ModelArtifactManifest, ModelSpec]:
    raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    profile_version = raw.get("profile_version", "dense_v1")
    vocab_size = int(raw["vocab_size"]) if raw.get("vocab_size") is not None else None
    manifest = ModelArtifactManifest(
        model_id=raw["model_id"],
        revision=raw["revision"],
        dimensions=int(raw["dimensions"]),
        files=raw["files"],
        profile_version=profile_version,
        vocab_size=vocab_size,
    )
    spec = ModelSpec(
        provider=raw["provider"],
        model=raw["model_id"],
        revision=raw["revision"],
        dimensions=int(raw["dimensions"]),
        input_policy=raw.get("input_policy", "reject_over_limit"),
        normalization=raw.get("normalization", "l2-float32"),
        profile_version=profile_version,
        vocab_size=vocab_size,
    )
    return manifest, spec


def run_sandbox(model_dir: Path, manifest_path: Path, boot_id: str, clock_inode: str, guard_so: str) -> int:
    """沙箱主進入點：核對時鐘域與 InvocationID、離線載入 BGE-M3 與 warmup、安裝核心硬截止與 TSYNC seccomp 後執行單次批次推論。"""
    invocation = os.environ["INVOCATION_ID"]
    if (
        not re.fullmatch(r"[0-9a-f]{32}", invocation)
        or Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip() != boot_id
        or str(os.stat("/proc/self/ns/time").st_ino) != clock_inode
    ):
        raise ValueError("embedding clock or invocation identity mismatch")

    manifest, spec = _load_manifest(manifest_path)
    provider = OnnxBgeM3Provider(model_dir, manifest, spec)
    # 預載與合成 warmup，確保執行緒池於安裝 TSYNC seccomp 前已建立完成
    if spec.profile_version == "hybrid_v1":
        warm_h = provider.embed_hybrid(["warmup"])
        if len(warm_h) != 1 or len(warm_h[0].dense) != spec.dimensions:
            raise RuntimeError("hybrid warmup output invalid")
    else:
        warm = provider.embed(["warmup"])
        if len(warm) != 1 or len(warm[0]) != spec.dimensions:
            raise RuntimeError("warmup output invalid")

    # 1. 送出 PREPARED（不含任何文字或憑證）
    _write_all(1, f"P{invocation}\n".encode("ascii"))

    # 2. 等待 ARM(deadline_ns, challenge_hex)
    arm_line = _read_line(0, 128).decode("ascii", errors="strict")
    arm_match = re.fullmatch(r"A([0-9]{1,19}):([0-9a-f]{32})\n", arm_line)
    if arm_match is None:
        raise ValueError("invalid ARM frame")
    deadline_ns = int(arm_match.group(1))
    challenge = arm_match.group(2)

    # 3. 安裝 CLOCK_MONOTONIC 核心 SIGKILL 計時器 + TSYNC seccomp + PR_SET_DUMPABLE=0
    guard = ctypes.CDLL(guard_so).index_parser_guard
    guard.argtypes = [ctypes.c_uint64]
    guard.restype = ctypes.c_int
    if guard(deadline_ns) != 0:
        raise RuntimeError("embedding kernel guard unavailable")

    # 4. 送出 READY
    _write_all(1, f"R{invocation}:{challenge}\n".encode("ascii"))

    # 5. 單次接收有界批次並執行推論
    length_prefix = _read_exact(0, 4)
    (payload_len,) = struct.unpack(">I", length_prefix)
    if payload_len == 0 or payload_len > MAX_REQUEST_BYTES:
        raise ValueError("invalid request payload length")
    req_raw = _read_exact(0, payload_len)
    req = json.loads(req_raw.decode("utf-8", errors="strict"))
    if (
        not isinstance(req, dict)
        or req.get("model_spec_hash") != spec.spec_hash
        or not isinstance(req.get("texts"), list)
        or not 1 <= len(req["texts"]) <= MAX_BATCH_CHUNKS
    ):
        raise ValueError("invalid embedding request payload")

    if spec.profile_version == "hybrid_v1":
        hybrid_vecs = provider.embed_hybrid(req["texts"])
        payload_obj = {
            "vectors": [item.dense for item in hybrid_vecs],
            "sparse_vectors": [
                {"indices": list(item.sparse.indices), "values": list(item.sparse.values)}
                for item in hybrid_vecs
            ],
        }
    else:
        vectors = provider.embed(req["texts"])
        payload_obj = {"vectors": vectors}
    resp_bytes = json.dumps(payload_obj, ensure_ascii=True, separators=(",", ":"), allow_nan=False).encode("ascii")
    if len(resp_bytes) > MAX_RESPONSE_BYTES:
        raise ValueError("embedding response exceeded limit")
    _write_all(1, struct.pack(">I", len(resp_bytes)) + resp_bytes)
    return 0


def main() -> int:
    try:
        if len(sys.argv) == 6 and sys.argv[1] == "--systemd":
            return run_sandbox(Path(sys.argv[2]), Path(sys.argv[3]), sys.argv[4], sys.argv[5], _DEFAULT_GUARD_SO)
        if len(sys.argv) == 7 and sys.argv[1] == "--systemd-user":
            return run_sandbox(Path(sys.argv[2]), Path(sys.argv[3]), sys.argv[4], sys.argv[5], sys.argv[6])
        raise ValueError("invalid embedding sandbox arguments")
    except Exception:
        sys.stderr.write("embedding_sandbox_failed\n")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
