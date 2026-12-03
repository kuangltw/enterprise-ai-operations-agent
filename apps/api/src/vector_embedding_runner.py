"""本機隔離 Embedding 執行器、離線模型清單驗證與持久清理封鎖儲存。

對齊 docs/development/M2-03-EMBEDDING-RUNNER.md 契約：
1. 模型與 tokenizer 必須固定不可變 revision 與逐檔 SHA-256，嚴禁路徑逸出、未列檔案或自動下載。
2. 輸入強制單批邊界檢查（UTF-8、無 NUL、<= 16 KiB、不靜默截斷），輸出統一經 vector_manifest 正規化為 float32。
3. 持久 fence 採獨占寫入 + fsync，未確認回收前持續封鎖新執行。
"""

from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import struct
import time
from typing import Callable, Mapping, Sequence

from .embedding_provider import (
    EmbeddingProvider,
    HybridEmbedding,
    ModelSpec,
    SparseVector,
    validate_embeddings,
    validate_sparse_vector,
)
from .vector_manifest import encode_sparse_vector, encode_vector


MAX_CHUNK_UTF8_BYTES = 16384
MAX_BATCH_CHUNKS = 64


@dataclass(frozen=True)
class ModelArtifactManifest:
    """不可變本機模型檔案清單（逐檔 SHA-256 與固定 revision）。"""

    model_id: str
    revision: str
    dimensions: int
    files: Mapping[str, str]
    profile_version: str = "dense_v1"
    vocab_size: int | None = None

    def __post_init__(self) -> None:
        if not self.model_id.strip() or not self.revision.strip() or self.revision.lower() == "latest":
            raise ValueError("model_id and immutable revision are required")
        if type(self.dimensions) is not int or not 1 <= self.dimensions <= 65536:
            raise ValueError("invalid dimensions")
        if self.profile_version not in ("dense_v1", "hybrid_v1"):
            raise ValueError("invalid profile_version")
        if self.profile_version == "dense_v1":
            if self.vocab_size is not None:
                raise ValueError("dense_v1 artifact manifest must not set vocab_size")
        elif type(self.vocab_size) is not int or not 1 <= self.vocab_size <= 2_000_000:
            raise ValueError("hybrid_v1 artifact manifest requires valid vocab_size")
        if not self.files:
            raise ValueError("artifact manifest files must not be empty")
        if self.profile_version == "hybrid_v1" and "sparse_linear.npz" not in self.files:
            raise ValueError("hybrid_v1 artifact manifest requires sparse_linear.npz")
        for rel, digest in self.files.items():
            if not rel or rel.startswith("/") or ".." in Path(rel).parts:
                raise ValueError(f"unsafe relative path in manifest: {rel}")
            if not isinstance(digest, str) or len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
                raise ValueError(f"invalid sha256 for {rel}")


def verify_offline_model_dir(model_dir: Path, manifest: ModelArtifactManifest) -> dict[str, Path]:
    """嚴格離線核對本機模型目錄：拒絕符號連結、路徑逸出、缺少檔案、未列檔案與摘要不符。"""
    root = model_dir.resolve(strict=True)
    if not root.is_dir():
        raise ValueError("model_dir must be a directory")

    actual_files: set[str] = set()
    for current_root, dirs, files in os.walk(root, followlinks=False):
        cur_path = Path(current_root)
        for d in dirs:
            if (cur_path / d).is_symlink():
                raise ValueError(f"symlink directory forbidden: {d}")
        for f in files:
            fp = cur_path / f
            if fp.is_symlink() or not fp.is_file():
                raise ValueError(f"symlink or non-regular file forbidden: {fp}")
            rel = fp.relative_to(root).as_posix()
            actual_files.add(rel)

    expected_files = set(manifest.files.keys())
    if actual_files != expected_files:
        missing = sorted(expected_files - actual_files)
        extra = sorted(actual_files - expected_files)
        raise ValueError(f"model directory file mismatch: missing={missing}, extra={extra}")

    verified: dict[str, Path] = {}
    for rel, expected_sha in manifest.files.items():
        target = (root / rel).resolve(strict=True)
        if not target.is_relative_to(root):
            raise ValueError(f"path traversal detected: {rel}")
        h = hashlib.sha256()
        with target.open("rb") as fh:
            for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                h.update(chunk)
        if h.hexdigest() != expected_sha:
            raise ValueError(f"sha256 mismatch for {rel}")
        verified[rel] = target
    return verified


def validate_embedding_inputs(texts: Sequence[str], *, max_bytes: int = MAX_CHUNK_UTF8_BYTES) -> list[str]:
    """驗證推論輸入：不可為空批、不可含 NUL、不可超過 UTF-8 位元組上限（不截斷）。"""
    if not texts or len(texts) > MAX_BATCH_CHUNKS:
        raise ValueError("invalid batch size")
    validated: list[str] = []
    for item in texts:
        if not isinstance(item, str) or not item.strip():
            raise ValueError("empty or non-string chunk text")
        if "\x00" in item:
            raise ValueError("NUL byte forbidden in chunk text")
        raw = item.encode("utf-8", errors="strict")
        if len(raw) > max_bytes:
            raise ValueError("chunk exceeds UTF-8 byte limit")
        validated.append(item)
    return validated


def encode_normalized_vectors(vectors: Sequence[Sequence[float]], *, expected_count: int, dimensions: int) -> list[list[float]]:
    """驗證維度與有限值後，以 L2 float32 正規化回傳可重現浮點序列。"""
    validate_embeddings(vectors, expected_count=expected_count, dimensions=dimensions)
    normalized: list[list[float]] = []
    for vec in vectors:
        raw_bytes = encode_vector(vec)
        normalized.append([struct.unpack("<f", raw_bytes[i * 4 : (i + 1) * 4])[0] for i in range(dimensions)])
    return normalized


class OnnxBgeM3Provider:
    """離線單執行緒 CPU ONNX BGE-M3 embedding provider（無網路、無自動下載）。"""

    def __init__(self, model_dir: Path, manifest: ModelArtifactManifest, spec: ModelSpec, *, max_tokens: int = 512) -> None:
        if (
            spec.model != manifest.model_id
            or spec.revision != manifest.revision
            or spec.dimensions != manifest.dimensions
            or spec.normalization != "l2-float32"
            or spec.profile_version != manifest.profile_version
            or spec.vocab_size != manifest.vocab_size
        ):
            raise ValueError("spec does not match artifact manifest")
        self.spec = spec
        self.max_tokens = max_tokens
        self._verified_files = verify_offline_model_dir(model_dir, manifest)

        os.environ["HF_HUB_OFFLINE"] = "1"
        os.environ["TRANSFORMERS_OFFLINE"] = "1"
        os.environ["TOKENIZERS_PARALLELISM"] = "false"
        os.environ["OMP_NUM_THREADS"] = "1"
        os.environ["OPENBLAS_NUM_THREADS"] = "1"
        os.environ["MKL_NUM_THREADS"] = "1"
        try:
            import numpy as np
            import onnxruntime as ort
            from tokenizers import Tokenizer
        except ImportError as exc:
            raise RuntimeError("onnxruntime and tokenizers are required for OnnxBgeM3Provider") from exc

        opts = ort.SessionOptions()
        opts.intra_op_num_threads = 1
        opts.inter_op_num_threads = 1
        opts.add_session_config_entry("session.intra_op.allow_spinning", "0")
        opts.add_session_config_entry("session.inter_op.allow_spinning", "0")
        self._session = ort.InferenceSession(
            str(self._verified_files["model.onnx"]),
            sess_options=opts,
            providers=["CPUExecutionProvider"],
        )
        output_names = [o.name for o in self._session.get_outputs()]
        self._token_emb_name = "token_embeddings" if "token_embeddings" in output_names else output_names[0]
        self._sent_emb_name = "sentence_embedding" if "sentence_embedding" in output_names else output_names[-1]
        self._tokenizer = Tokenizer.from_file(str(self._verified_files["tokenizer.json"]))
        self._tokenizer.no_truncation()
        self._tokenizer.no_padding()

        self._sparse_weight = None
        self._sparse_bias = None
        self._unused_token_ids: set[int] = set()
        if spec.profile_version == "hybrid_v1":
            if "token_embeddings" not in output_names or "sentence_embedding" not in output_names:
                raise ValueError("ONNX model must expose named token_embeddings and sentence_embedding outputs")
            if spec.vocab_size is None or self._tokenizer.get_vocab_size() != spec.vocab_size:
                raise ValueError("tokenizer vocab_size does not match ModelSpec")
            with np.load(str(self._verified_files["sparse_linear.npz"]), allow_pickle=False) as npz:
                if "weight" not in npz or "bias" not in npz:
                    raise ValueError("sparse_linear.npz missing weight or bias")
                weight = np.asarray(npz["weight"])
                bias = np.asarray(npz["bias"])
                if (
                    weight.dtype != np.float32
                    or bias.dtype != np.float32
                    or weight.shape != (spec.dimensions,)
                    or bias.shape != (1,)
                    or not np.all(np.isfinite(weight))
                    or not np.all(np.isfinite(bias))
                ):
                    raise ValueError("invalid sparse_linear.npz tensor shape or dtype")
                self._sparse_weight = weight.copy()
                self._sparse_bias = float(bias[0])
            special_map_path = self._verified_files.get("special_tokens_map.json")
            if special_map_path is not None:
                special_map = json.loads(special_map_path.read_text(encoding="utf-8"))
                for key in ("cls_token", "eos_token", "pad_token", "unk_token"):
                    tok_val = special_map.get(key)
                    tok_str = tok_val.get("content") if isinstance(tok_val, dict) else tok_val
                    if isinstance(tok_str, str):
                        tid = self._tokenizer.token_to_id(tok_str)
                        if tid is not None:
                            self._unused_token_ids.add(int(tid))
            if not self._unused_token_ids:
                self._unused_token_ids = {0, 1, 2, 3}

    def _run_onnx(self, texts: Sequence[str]):
        import numpy as np

        clean = validate_embedding_inputs(texts)
        encodings = [self._tokenizer.encode(t) for t in clean]
        for enc in encodings:
            if len(enc.ids) > self.max_tokens:
                raise ValueError("chunk exceeds max_tokens without truncation")
        max_len = max(len(enc.ids) for enc in encodings)
        pad_id = self._tokenizer.token_to_id("<pad>")
        if pad_id is None:
            pad_id = 1
        input_ids = np.full((len(encodings), max_len), pad_id, dtype=np.int64)
        attention_mask = np.zeros((len(encodings), max_len), dtype=np.int64)
        for i, enc in enumerate(encodings):
            n = len(enc.ids)
            input_ids[i, :n] = enc.ids
            attention_mask[i, :n] = enc.attention_mask
        token_emb, sent_emb = self._session.run(
            [self._token_emb_name, self._sent_emb_name],
            {"input_ids": input_ids, "attention_mask": attention_mask},
        )
        return clean, encodings, token_emb, sent_emb

    def count_tokens(self, text: str) -> int:
        """回傳不截斷的 token 數，供 API 輸入上限檢查使用。"""
        if not isinstance(text, str) or "\x00" in text:
            raise ValueError("invalid text for tokenization")
        return len(self._tokenizer.encode(text).ids)

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        """離線執行 BGE-M3 dense embedding 推論；拒絕超限輸入與非有限輸出並回傳 L2 float32 向量。"""
        clean, _, _, sent_emb = self._run_onnx(texts)
        return encode_normalized_vectors(sent_emb.tolist(), expected_count=len(clean), dimensions=self.spec.dimensions)

    def embed_hybrid(self, texts: Sequence[str]) -> list[HybridEmbedding]:
        """單次離線執行 BGE-M3 Dense + Sparse 雙向量推論。"""
        import numpy as np

        if self.spec.profile_version != "hybrid_v1" or self._sparse_weight is None or self._sparse_bias is None:
            raise ValueError("embed_hybrid requires hybrid_v1 OnnxBgeM3Provider")
        assert self.spec.vocab_size is not None
        clean, encodings, token_emb, sent_emb = self._run_onnx(texts)
        if not np.all(np.isfinite(token_emb)):
            raise ValueError("non-finite token_embeddings from ONNX")
        dense_vectors = encode_normalized_vectors(
            sent_emb.tolist(), expected_count=len(clean), dimensions=self.spec.dimensions
        )
        results: list[HybridEmbedding] = []
        for idx, (enc, dense) in enumerate(zip(encodings, dense_vectors)):
            n = len(enc.ids)
            raw_weights = np.maximum(
                np.float32(0.0),
                (token_emb[idx, :n, :].astype(np.float32) @ self._sparse_weight + np.float32(self._sparse_bias)).astype(
                    np.float32
                ),
            )
            agg: dict[int, float] = {}
            for tok_id, w in zip(enc.ids, raw_weights.tolist()):
                if tok_id not in self._unused_token_ids and w > 0.0:
                    if w > agg.get(tok_id, 0.0):
                        agg[tok_id] = float(w)
            sorted_pairs = sorted(agg.items())
            sp_idx, sp_bytes = encode_sparse_vector(
                [k for k, _ in sorted_pairs],
                [v for _, v in sorted_pairs],
                vocab_size=self.spec.vocab_size,
            )
            sp_vals = tuple(struct.unpack(f"<{len(sp_idx)}f", sp_bytes)) if sp_idx else ()
            sparse = SparseVector(indices=sp_idx, values=sp_vals)
            validate_sparse_vector(sparse, vocab_size=self.spec.vocab_size)
            results.append(HybridEmbedding(dense=dense, sparse=sparse))
        return results


class PersistentEmbeddingFenceStore:
    """模型程序啟動／回收持久封鎖檔案儲存；寫入 pending 並 fsync 後才允許啟動，未清除前阻擋後續執行。"""

    def __init__(self, fence_dir: Path) -> None:
        self.fence_dir = fence_dir
        self.fence_dir.mkdir(parents=True, exist_ok=True)
        self.pending_path = self.fence_dir / "embedding_runner.pending.json"

    def is_blocked(self) -> bool:
        """檢查持久封鎖標記是否存在（包含懸空符號連結），未清除前阻擋後續執行。"""
        return os.path.lexists(self.pending_path)

    def write_pending(self, *, job_id: str, build_id: str, batch_start: int, batch_end: int, unit_name: str) -> None:
        """以 O_CREAT|O_EXCL|O_NOFOLLOW 獨占落盤 pending 紀錄並 fsync 目錄，防止崩潰後狀態遺失。"""
        if os.path.lexists(self.pending_path):
            raise RuntimeError("persistent embedding fence is already active")
        payload = {
            "job_id": job_id,
            "build_id": build_id,
            "batch_start": batch_start,
            "batch_end": batch_end,
            "unit_name": unit_name,
            "created_at": time.time(),
        }
        fd = os.open(
            self.pending_path,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
            0o600,
        )
        try:
            os.write(fd, json.dumps(payload, sort_keys=True).encode("utf-8"))
            os.fsync(fd)
        finally:
            os.close(fd)
        dir_fd = os.open(self.fence_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)

    def clear_pending(self) -> None:
        """僅於確認執行與回收完成後移除 pending 標記並 fsync 目錄。"""
        if os.path.lexists(self.pending_path):
            os.unlink(self.pending_path)
            dir_fd = os.open(self.fence_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)


class FencedEmbeddingRunner:
    """以持久 fence、期限檢查與不可變規格保護 Embedding 批次執行；回收不明時保留封鎖。"""

    def __init__(
        self,
        provider: EmbeddingProvider,
        fence_store: PersistentEmbeddingFenceStore,
        *,
        clock: Callable[[], float] = time.monotonic,
        min_remaining_seconds: float = 1.0,
    ) -> None:
        self.provider = provider
        self.fence_store = fence_store
        self.clock = clock
        self.min_remaining_seconds = min_remaining_seconds

    def run_batch(
        self,
        *,
        job_id: str,
        build_id: str,
        batch_start: int,
        batch_end: int,
        unit_name: str,
        texts: Sequence[str],
        hard_deadline_monotonic: float,
        reverify_before_release: Callable[[], bool],
    ) -> list[list[float]]:
        """於持久 fence 與期限檢查保護下執行單批 Embedding 並正規化輸出向量；異常時保留封鎖。"""
        if self.fence_store.is_blocked():
            raise RuntimeError("embedding runner blocked by unreconciled fence")
        clean = validate_embedding_inputs(texts)
        if self.clock() + self.min_remaining_seconds >= hard_deadline_monotonic:
            raise TimeoutError("insufficient remaining time before hard deadline")
        self.fence_store.write_pending(
            job_id=job_id,
            build_id=build_id,
            batch_start=batch_start,
            batch_end=batch_end,
            unit_name=unit_name,
        )
        confirmed_cleanup = False
        try:
            if not reverify_before_release() or self.clock() >= hard_deadline_monotonic:
                raise PermissionError("authorization revoked or deadline exceeded before text release")
            raw_vectors = self.provider.embed(clean)
            if self.clock() >= hard_deadline_monotonic:
                raise TimeoutError("embedding exceeded hard deadline")
            result = encode_normalized_vectors(
                raw_vectors,
                expected_count=len(clean),
                dimensions=self.provider.spec.dimensions,
            )
            confirmed_cleanup = True
            return result
        finally:
            if confirmed_cleanup:
                self.fence_store.clear_pending()
