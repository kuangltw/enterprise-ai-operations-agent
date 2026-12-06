"""BAAI/bge-m3 官方 FlagEmbedding / PyTorch 與 OnnxBgeM3Provider 數值一致性對照驗證腳本。

執行前提（獨立 CPU venv，不污染正式執行環境）：
  python3 -m venv --without-pip /tmp/eaia-flagembedding-venv
  python3 -m pip --python /tmp/eaia-flagembedding-venv/bin/python install \\
    --extra-index-url https://download.pytorch.org/whl/cpu \\
    onnxruntime==1.32.0 tokenizers==0.23.3 numpy==2.4.4 FlagEmbedding==1.4.2 "torch>=2.5,<2.7"

模型版本與誤差容許標準（事前固定，不得事後放寬）：
  - 模型與固定版本：BAAI/bge-m3 (revision: 5617a9f61b028005a4858fdac845db406aefb181)
  - Pooling / Normalization：CLS pooling + float32 L2 normalization (use_fp16=False)
  - 容許標準依據：float32 ONNX 推論與 PyTorch fp32 參考實作在矩陣乘積／LayerNorm 實作差異之累積誤差上界：
      cosine_similarity >= 0.9999
      l2_diff <= 0.015  (對應 cos >= 0.9999 時之單位向量弦長 sqrt(2*(1-0.9999)) ~= 0.01414)
      max_abs_diff <= 0.005
"""

from __future__ import annotations

import hashlib
import importlib.metadata
import json
import math
from pathlib import Path
import sys

MODEL_ID = "BAAI/bge-m3"
MODEL_REVISION = "5617a9f61b028005a4858fdac845db406aefb181"
ONNX_DIR = Path("/tmp/eaia-models/bge-m3-5617a9f6")
ONNX_MANIFEST = Path("/tmp/eaia-models/bge-m3-5617a9f6.manifest.json")
HYBRID_ONNX_DIR = Path("/tmp/eaia-models/bge-m3-hybrid-5617a9f6")
HYBRID_ONNX_MANIFEST = Path("/tmp/eaia-models/bge-m3-hybrid-5617a9f6.manifest.json")
REF_DIR = Path("/tmp/eaia-models/bge-m3-ref-5617a9f6")

MIN_COSINE_SIMILARITY = 0.9999
MAX_L2_DIFF = 0.015
MAX_ABS_DIFF = 0.005

DETERMINISTIC_TEXTS = [
    "企業採購單核准前須確認即時庫存與倉庫範圍權限。",
    "Tenant membership and RBAC boundaries must never be bypassed by an agent.",
    "Qdrant collection isolation uses tenant ID and model specification hash prefix.",
    "2026-12-01 PO-2026-0001: SKU-A100 qty=25 unit_price=1200.50 TWD.",
    "系統異常終止後必須依持久化完整 Manifest 與 operation_id 進行冪等對帳。",
    "Short text.",
]


def _cosine(a: list[float], b: list[float]) -> float:
    return sum(x * y for x, y in zip(a, b, strict=True))


def _l2_diff(a: list[float], b: list[float]) -> float:
    return math.sqrt(sum((x - y) ** 2 for x, y in zip(a, b, strict=True)))


def _max_abs_diff(a: list[float], b: list[float]) -> float:
    return max(abs(x - y) for x, y in zip(a, b, strict=True))


def main() -> int:
    repo_root = Path(__file__).resolve().parents[2]
    sys.path.insert(0, str(repo_root / "apps" / "api"))

    try:
        from FlagEmbedding import BGEM3FlagModel  # type: ignore[import-not-found]
        import torch  # type: ignore[import-not-found]
    except ImportError as exc:
        print(f"BLOCKED: 缺少官方對照套件 ({exc})。請先於獨立測試 venv 安裝固定版本後再執行。", file=sys.stderr)
        return 2

    from src.embedding_provider import ModelSpec
    from src.vector_embedding_runner import ModelArtifactManifest, OnnxBgeM3Provider

    spec = ModelSpec(
        provider="onnx-local",
        model=MODEL_ID,
        revision=MODEL_REVISION,
        dimensions=1024,
        input_policy="reject_over_limit",
        normalization="l2-float32",
    )
    raw_manifest = json.loads(ONNX_MANIFEST.read_text(encoding="utf-8"))
    manifest = ModelArtifactManifest(
        model_id=raw_manifest["model_id"],
        revision=raw_manifest["revision"],
        dimensions=raw_manifest["dimensions"],
        files=raw_manifest["files"],
    )
    onnx_provider = OnnxBgeM3Provider(
        model_dir=ONNX_DIR,
        manifest=manifest,
        spec=spec,
    )
    onnx_vecs = onnx_provider.embed(DETERMINISTIC_TEXTS)

    # 單筆推論以避免不同長度批次 padding 影響 CLS 數值，並固定 use_fp16=False 與 fp32 參考基準對齊
    ref_source = str(REF_DIR) if REF_DIR.is_dir() else MODEL_ID
    if not REF_DIR.is_dir():
        print(f"BLOCKED: 缺少固定 revision 官方模型目錄 ({REF_DIR})。", file=sys.stderr)
        return 2

    ref_weights = REF_DIR / "pytorch_model.bin"
    ref_weights_sha256 = hashlib.sha256(ref_weights.read_bytes()).hexdigest() if ref_weights.is_file() else None
    ref_model = BGEM3FlagModel(ref_source, use_fp16=False, device="cpu")
    report = {
        "versions": {
            "FlagEmbedding": importlib.metadata.version("FlagEmbedding"),
            "torch": torch.__version__,
            "transformers": importlib.metadata.version("transformers"),
            "onnxruntime": importlib.metadata.version("onnxruntime"),
            "tokenizers": importlib.metadata.version("tokenizers"),
            "numpy": importlib.metadata.version("numpy"),
        },
        "model_id": MODEL_ID,
        "revision": MODEL_REVISION,
        "dimensions": 1024,
        "ref_pytorch_model_sha256": ref_weights_sha256,
        "thresholds": {
            "min_cosine_similarity": MIN_COSINE_SIMILARITY,
            "max_l2_diff": MAX_L2_DIFF,
            "max_abs_diff": MAX_ABS_DIFF,
        },
        "cases": [],
    }

    for idx, text in enumerate(DETERMINISTIC_TEXTS):
        out = ref_model.encode([text], batch_size=1, max_length=512)["dense_vecs"][0]
        ref_vec = [float(x) for x in out.tolist()]
        onnx_vec = onnx_vecs[idx]
        cos = _cosine(onnx_vec, ref_vec)
        l2 = _l2_diff(onnx_vec, ref_vec)
        mad = _max_abs_diff(onnx_vec, ref_vec)
        report["cases"].append({"index": idx, "cosine": cos, "l2_diff": l2, "max_abs_diff": mad})
        if cos < MIN_COSINE_SIMILARITY or l2 > MAX_L2_DIFF or mad > MAX_ABS_DIFF:
            print(json.dumps(report, ensure_ascii=False, indent=2), file=sys.stderr)
            raise AssertionError(f"數值一致性超標 (case={idx}): cos={cos}, l2={l2}, max_abs={mad}")

    if HYBRID_ONNX_DIR.is_dir() and HYBRID_ONNX_MANIFEST.is_file():
        raw_h = json.loads(HYBRID_ONNX_MANIFEST.read_text(encoding="utf-8"))
        h_spec = ModelSpec(
            provider=raw_h["provider"],
            model=MODEL_ID,
            revision=MODEL_REVISION,
            dimensions=int(raw_h["dimensions"]),
            input_policy="reject_over_limit",
            normalization="l2-float32",
            profile_version=raw_h["profile_version"],
            vocab_size=int(raw_h["vocab_size"]),
        )
        h_manifest = ModelArtifactManifest(
            model_id=raw_h["model_id"],
            revision=raw_h["revision"],
            dimensions=int(raw_h["dimensions"]),
            files=raw_h["files"],
            profile_version=raw_h["profile_version"],
            vocab_size=int(raw_h["vocab_size"]),
        )
        h_provider = OnnxBgeM3Provider(model_dir=HYBRID_ONNX_DIR, manifest=h_manifest, spec=h_spec)
        h_vecs = h_provider.embed_hybrid(DETERMINISTIC_TEXTS)
        report["hybrid_sparse_cases"] = []
        for idx, text in enumerate(DETERMINISTIC_TEXTS):
            ref_out = ref_model.encode([text], batch_size=1, max_length=512, return_dense=True, return_sparse=True)
            ref_sp = {int(k): float(v) for k, v in ref_out["lexical_weights"][0].items()}
            onnx_sp = dict(zip(h_vecs[idx].sparse.indices, h_vecs[idx].sparse.values, strict=True))
            if set(onnx_sp.keys()) != set(ref_sp.keys()):
                raise AssertionError(f"Sparse token 集合不一致 (case={idx})")
            sp_mad = max((abs(onnx_sp[k] - ref_sp[k]) for k in ref_sp), default=0.0)
            if sp_mad > MAX_ABS_DIFF:
                raise AssertionError(f"Sparse 權重誤差超標 (case={idx}): max_abs_diff={sp_mad}")
            report["hybrid_sparse_cases"].append(
                {"index": idx, "token_count": len(ref_sp), "keys_match": True, "max_abs_diff": sp_mad}
            )

    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
