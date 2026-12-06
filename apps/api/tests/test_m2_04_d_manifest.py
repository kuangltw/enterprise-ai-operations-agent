"""M2-04-D 最終集凍結核對（設計 §5.1）：最終執行必須有完整 MANIFEST，任何不符都中止。

純單元測試，不需要外部服務。執行器以檔案路徑載入（scripts/testing 不是套件）。
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
from pathlib import Path

import pytest

_RUNNER = Path(__file__).resolve().parents[3] / "scripts" / "testing" / "run_m2_04_d_eval.py"
_spec = importlib.util.spec_from_file_location("run_m2_04_d_eval", _RUNNER)
runner = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(runner)

DIGEST = "6488c96fa5faab64bb65cbd30d4289e20e6130ef535a93ef9a49f42eda893ea7"
BGE_SHA = "10b8fc2bb95d9f8044dd19bb52e2dc5bb0e31dafd2aa53b9d958d76d2ddf25da"
RUNTIME = {
    "bge_manifest_sha256": BGE_SHA,
    "ollama_version": "0.32.14",
    "num_ctx": 16384,
    "max_output_tokens": 512,
    "parser_version": "pypdf-7.1.0",
    "chunker_version": "page-char-v1",
}


def _write(data_dir: Path, manifest: dict | None) -> None:
    (data_dir / "corpus.json").write_text('{"schema_version": 1}', encoding="utf-8")
    (data_dir / "questions_final.json").write_text('{"schema_version": 1}', encoding="utf-8")
    if manifest is not None:
        (data_dir / "MANIFEST.json").write_text(json.dumps(manifest), encoding="utf-8")


def _sha(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def _valid_manifest(data_dir: Path) -> dict:
    _write(data_dir, None)
    return {
        "files": {
            "corpus.json": {"sha256": _sha(data_dir / "corpus.json")},
            "questions_final.json": {"sha256": _sha(data_dir / "questions_final.json")},
        },
        "model_digest": DIGEST,
        "ask_params": dict(runner.ASK_PARAMS),
        "ollama_version": "0.32.14",
        "bge_m3_asset": {"name": "bge-m3-hybrid-5617a9f6", "manifest_sha256": BGE_SHA},
        "parser": {"parser_version": "pypdf-7.1.0", "chunker_version": "page-char-v1"},
    }


@pytest.fixture(autouse=True)
def _digest_env(monkeypatch):
    monkeypatch.setenv("OLLAMA_TEST_DIGEST", DIGEST)


def test_final_run_without_manifest_is_rejected(tmp_path):
    _write(tmp_path, None)
    with pytest.raises(runner.RunnerError):
        runner.check_manifest(tmp_path, required=True, runtime=dict(RUNTIME))


def test_complete_manifest_matching_files_and_env_is_accepted(tmp_path):
    m = _valid_manifest(tmp_path)
    _write(tmp_path, m)
    assert runner.check_manifest(tmp_path, required=True, runtime=dict(RUNTIME))["model_digest"] == DIGEST


def test_modified_corpus_after_freeze_is_rejected(tmp_path):
    m = _valid_manifest(tmp_path)
    _write(tmp_path, m)
    (tmp_path / "corpus.json").write_text('{"schema_version": 1, "x": 1}', encoding="utf-8")
    with pytest.raises(runner.RunnerError):
        runner.check_manifest(tmp_path, required=True, runtime=dict(RUNTIME))


def test_manifest_without_model_digest_is_rejected(tmp_path):
    m = _valid_manifest(tmp_path)
    del m["model_digest"]
    _write(tmp_path, m)
    with pytest.raises(runner.RunnerError):
        runner.check_manifest(tmp_path, required=True, runtime=dict(RUNTIME))


def test_model_digest_must_match_environment_exactly(tmp_path, monkeypatch):
    m = _valid_manifest(tmp_path)
    _write(tmp_path, m)
    monkeypatch.setenv("OLLAMA_TEST_DIGEST", DIGEST[:12] + "0" * 52)
    with pytest.raises(runner.RunnerError):
        runner.check_manifest(tmp_path, required=True, runtime=dict(RUNTIME))


def test_missing_environment_digest_is_rejected(tmp_path, monkeypatch):
    m = _valid_manifest(tmp_path)
    _write(tmp_path, m)
    monkeypatch.delenv("OLLAMA_TEST_DIGEST")
    with pytest.raises(runner.RunnerError):
        runner.check_manifest(tmp_path, required=True, runtime=dict(RUNTIME))


def test_manifest_without_ask_params_is_rejected(tmp_path):
    m = _valid_manifest(tmp_path)
    del m["ask_params"]
    _write(tmp_path, m)
    with pytest.raises(runner.RunnerError):
        runner.check_manifest(tmp_path, required=True, runtime=dict(RUNTIME))


def test_manifest_with_different_ask_params_is_rejected(tmp_path):
    m = _valid_manifest(tmp_path)
    m["ask_params"]["top_k"] = 8
    _write(tmp_path, m)
    with pytest.raises(runner.RunnerError):
        runner.check_manifest(tmp_path, required=True, runtime=dict(RUNTIME))


# ---------------- R07 D05／R08 D10：執行期事實須與凍結值相同 ----------------

def test_final_run_without_runtime_facts_is_rejected(tmp_path):
    _write(tmp_path, _valid_manifest(tmp_path))
    with pytest.raises(runner.RunnerError):
        runner.check_manifest(tmp_path, required=True)


@pytest.mark.parametrize("key,value", [
    ("bge_manifest_sha256", "0" * 64),
    ("ollama_version", "0.32.15"),
    ("num_ctx", 8192),
    ("max_output_tokens", 1024),
    ("parser_version", "pypdf-7.2.0"),
    ("chunker_version", "page-char-v2"),
])
def test_runtime_fact_differing_from_manifest_is_rejected(tmp_path, key, value):
    _write(tmp_path, _valid_manifest(tmp_path))
    rt = dict(RUNTIME, **{key: value})
    with pytest.raises(runner.RunnerError):
        runner.check_manifest(tmp_path, required=True, runtime=rt)


@pytest.mark.parametrize("key", sorted(RUNTIME))
def test_missing_runtime_fact_is_rejected(tmp_path, key):
    _write(tmp_path, _valid_manifest(tmp_path))
    rt = dict(RUNTIME)
    del rt[key]
    with pytest.raises(runner.RunnerError):
        runner.check_manifest(tmp_path, required=True, runtime=rt)


def test_manifest_without_bge_asset_fingerprint_is_rejected(tmp_path):
    m = _valid_manifest(tmp_path)
    del m["bge_m3_asset"]
    _write(tmp_path, m)
    with pytest.raises(runner.RunnerError):
        runner.check_manifest(tmp_path, required=True, runtime=dict(RUNTIME))
