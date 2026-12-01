"""本機 Embedding 執行器、離線清單驗證與持久清理封鎖單元測試。"""
import hashlib
import math
from pathlib import Path

import pytest

from src.embedding_provider import FakeEmbeddingProvider, ModelSpec
from src.vector_embedding_runner import (
    FencedEmbeddingRunner,
    ModelArtifactManifest,
    PersistentEmbeddingFenceStore,
    encode_normalized_vectors,
    validate_embedding_inputs,
    verify_offline_model_dir,
)


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def test_verify_offline_model_dir_rejects_tamper_extra_and_symlink(tmp_path: Path):
    model_bytes = b"fake-onnx-graph"
    tok_bytes = b'{"version":"1.0"}'
    (tmp_path / "model.onnx").write_bytes(model_bytes)
    (tmp_path / "tokenizer.json").write_bytes(tok_bytes)
    manifest = ModelArtifactManifest(
        model_id="BAAI/bge-m3",
        revision="5617a9f61b028005a485e1ac84504713972b2838",
        dimensions=4,
        files={
            "model.onnx": _sha256(model_bytes),
            "tokenizer.json": _sha256(tok_bytes),
        },
    )
    verified = verify_offline_model_dir(tmp_path, manifest)
    assert set(verified.keys()) == {"model.onnx", "tokenizer.json"}

    # 未列檔案
    (tmp_path / "unexpected.bin").write_bytes(b"x")
    with pytest.raises(ValueError, match="extra="):
        verify_offline_model_dir(tmp_path, manifest)
    (tmp_path / "unexpected.bin").unlink()

    # 摘要篡改
    (tmp_path / "model.onnx").write_bytes(b"tampered")
    with pytest.raises(ValueError, match="sha256 mismatch"):
        verify_offline_model_dir(tmp_path, manifest)
    (tmp_path / "model.onnx").write_bytes(model_bytes)

    # 符號連結
    (tmp_path / "model.onnx").unlink()
    (tmp_path / "model.onnx").symlink_to(tmp_path / "tokenizer.json")
    with pytest.raises(ValueError, match="symlink"):
        verify_offline_model_dir(tmp_path, manifest)


def test_validate_embedding_inputs_and_normalization():
    with pytest.raises(ValueError, match="NUL"):
        validate_embedding_inputs(["hello\x00world"])
    with pytest.raises(ValueError, match="UTF-8"):
        validate_embedding_inputs(["a" * 16385])
    assert validate_embedding_inputs(["繁體中文測試"]) == ["繁體中文測試"]

    normed = encode_normalized_vectors([[3.0, 4.0, 0.0, 0.0]], expected_count=1, dimensions=4)
    assert math.isclose(normed[0][0], 0.6, rel_tol=1e-6)
    assert math.isclose(normed[0][1], 0.8, rel_tol=1e-6)


def test_fenced_embedding_runner_persists_block_on_failure_and_clears_on_success(tmp_path: Path):
    spec = ModelSpec(provider="fake", model="bge-m3-fake", revision="rev-1", dimensions=8)
    provider = FakeEmbeddingProvider(spec)
    fence = PersistentEmbeddingFenceStore(tmp_path / "fence")
    now = [100.0]
    runner = FencedEmbeddingRunner(provider, fence, clock=lambda: now[0], min_remaining_seconds=1.0)

    # 撤權時保留持久封鎖，阻擋後續所有執行
    with pytest.raises(PermissionError):
        runner.run_batch(
            job_id="j1",
            build_id="b1",
            batch_start=0,
            batch_end=0,
            unit_name="u1",
            texts=["測試文件段落"],
            hard_deadline_monotonic=110.0,
            reverify_before_release=lambda: False,
        )
    assert fence.is_blocked() is True
    with pytest.raises(RuntimeError, match="unreconciled fence"):
        runner.run_batch(
            job_id="j2",
            build_id="b2",
            batch_start=0,
            batch_end=0,
            unit_name="u2",
            texts=["測試文件段落"],
            hard_deadline_monotonic=110.0,
            reverify_before_release=lambda: True,
        )

    # 人工／管理面確認清除後恢復執行
    fence.clear_pending()
    vecs = runner.run_batch(
        job_id="j2",
        build_id="b2",
        batch_start=0,
        batch_end=0,
        unit_name="u2",
        texts=["測試文件段落"],
        hard_deadline_monotonic=110.0,
        reverify_before_release=lambda: True,
    )
    assert len(vecs) == 1 and len(vecs[0]) == 8
    assert fence.is_blocked() is False
