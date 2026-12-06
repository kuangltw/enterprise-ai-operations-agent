"""M2-04-D 執行器的 MANIFEST 執行期核對接線測試（R09 N1／m2-04-d-D11，純單元，無外部服務）。

``test_m2_04_d_manifest`` 直接把 runtime dict 傳給 ``check_manifest``，``test_m2_04_d_runner_score`` 只走調參集；
兩者都抓不到以下退化，所以由本檔補上：
- ``runtime_facts`` 改回常數，不再讀產品設定與環境的實際值（日後以環境變數覆寫 num_ctx 時凍結核對會靜默失效）。
- 最終集 ``score`` 不再讀取並核對 ``runtime_final_<run_id>.json``。
- ``perf`` 不再以執行期設定核對 MANIFEST。
執行器以檔案路徑載入（scripts/testing 不是套件）；``main`` 會切換工作目錄到 apps/api，夾具先切到同處並在結束時還原。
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
RUN_ID = "R"


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    # src 在匯入時讀取設定（需要 DATABASE_URL），給不可連線的假值。m2_04_d_pipeline 匯入時以相對路徑讀
    # migrations，必須在 apps/api 下；main 也會 chdir 到同一處，monkeypatch.chdir 讓測試結束時還原
    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://u:p@127.0.0.1:1/x")
    monkeypatch.setenv("OLLAMA_TEST_DIGEST", DIGEST)
    monkeypatch.chdir(Path(__file__).resolve().parents[1])


def _sha(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def _frozen_data(tmp_path: Path) -> Path:
    """寫出與 RUNTIME 相符的最小凍結資料（空題庫），回傳資料目錄。"""
    data = tmp_path / "data"
    data.mkdir()
    (data / "corpus.json").write_text('{"schema_version": 1, "documents": []}', encoding="utf-8")
    (data / "questions_final.json").write_text('{"schema_version": 1, "questions": []}', encoding="utf-8")
    manifest = {
        "files": {name: {"sha256": _sha(data / name)} for name in ("corpus.json", "questions_final.json")},
        "model_digest": DIGEST,
        "ask_params": dict(runner.ASK_PARAMS),
        "ollama_version": RUNTIME["ollama_version"],
        "bge_m3_asset": {"manifest_sha256": BGE_SHA},
        "parser": {"parser_version": RUNTIME["parser_version"], "chunker_version": RUNTIME["chunker_version"]},
    }
    (data / "MANIFEST.json").write_text(json.dumps(manifest), encoding="utf-8")
    return data


def _out_dir(tmp_path: Path) -> Path:
    out = tmp_path / "out"
    out.mkdir()
    (out / "LATEST_final").write_text(RUN_ID, encoding="utf-8")
    return out


def test_runtime_facts_reflect_overridden_product_settings_and_env(monkeypatch):
    from src.settings import settings as app_settings

    monkeypatch.setattr(app_settings, "ollama_num_ctx", 8192)
    monkeypatch.setattr(app_settings, "ollama_max_output_tokens", 256)
    monkeypatch.setenv("OLLAMA_TEST_VERSION", "9.9.9")
    facts = runner.runtime_facts()
    assert (facts["num_ctx"], facts["max_output_tokens"], facts["ollama_version"]) == (8192, 256, "9.9.9")


def test_runtime_facts_with_overridden_num_ctx_are_rejected_by_manifest_check(monkeypatch, tmp_path):
    from src.settings import settings as app_settings

    data = _frozen_data(tmp_path)
    monkeypatch.setattr(app_settings, "ollama_num_ctx", 8192)
    # 只讓 num_ctx 取實際值，其他項目固定為凍結值，確認拒絕的原因正是 num_ctx
    rt = dict(RUNTIME, num_ctx=runner.runtime_facts()["num_ctx"])
    with pytest.raises(runner.RunnerError, match="num_ctx"):
        runner.check_manifest(data, required=True, runtime=rt)


def test_final_score_without_runtime_record_stops_with_execution_error(tmp_path, capsys):
    data, out = _frozen_data(tmp_path), _out_dir(tmp_path)
    rc = runner.main(["--out", str(out), "--data-dir", str(data), "score", "--split", "final"])
    assert rc == runner.EXIT_ERROR
    assert f"runtime_final_{RUN_ID}.json" in capsys.readouterr().err


def test_final_score_with_runtime_record_not_matching_manifest_stops_with_execution_error(tmp_path, capsys):
    data, out = _frozen_data(tmp_path), _out_dir(tmp_path)
    (out / f"runtime_final_{RUN_ID}.json").write_text(json.dumps(dict(RUNTIME, num_ctx=8192)), encoding="utf-8")
    rc = runner.main(["--out", str(out), "--data-dir", str(data), "score", "--split", "final"])
    assert rc == runner.EXIT_ERROR
    assert "num_ctx" in capsys.readouterr().err


def test_perf_checks_manifest_against_runtime_facts_before_anything_else(monkeypatch, tmp_path, capsys):
    data, out = _frozen_data(tmp_path), _out_dir(tmp_path)
    monkeypatch.setattr(runner, "runtime_facts", lambda: dict(RUNTIME, max_output_tokens=256))
    rc = runner.main(["--out", str(out), "--data-dir", str(data), "perf", "--ollama-restart-cmd", "true"])
    assert rc == runner.EXIT_ERROR
    # 必須是 MANIFEST 核對失敗，而不是之後缺 state.json 的錯誤
    assert "max_output_tokens" in capsys.readouterr().err
