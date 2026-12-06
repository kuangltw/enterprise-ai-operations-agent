"""M2-04-D 執行器 perf 報告彙整的單元測試（R11 N2／m2-04-d-D14，純單元，無外部服務）。

設計 §7：P95≤10 秒是非阻斷目標，冷啟與暖機分開報告；未達時列為「待定」。
舊版 ``target_status`` 只看暖機 P95，冷啟 P95 超過 10 秒仍寫「達成」，而且冷啟統計默默排除非 200 樣本。
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

_RUNNER = Path(__file__).resolve().parents[3] / "scripts" / "testing" / "run_m2_04_d_eval.py"
_spec = importlib.util.spec_from_file_location("run_m2_04_d_eval", _RUNNER)
runner = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(runner)


def _rec(ms: int, status: int = 200) -> dict:
    return {"ask": {"ms": ms, "status": status}, "search": {"ms": 10, "status": 200}, "trace": None}


def _cold(*ms_status: tuple[int, int]) -> list[dict]:
    return [{"i": i + 1, "status": s, "ms": ms, "trace": None} for i, (ms, s) in enumerate(ms_status)]


def test_cold_start_p95_over_target_is_reported_pending_even_when_warm_meets_target():
    rep = runner.perf_summary("R", _cold((10193, 200), (5102, 200), (3656, 200), (4645, 200), (3686, 200)),
                              [_rec(1000)] * 20)
    assert rep["target_status"]["warm_ask"].startswith("達成")
    assert rep["target_status"]["cold_start"].startswith("未達")
    assert "待定" in rep["target_status"]["cold_start"]


def test_cold_start_non_200_samples_are_counted_as_dependency_errors():
    rep = runner.perf_summary("R", _cold((4000, 200), (100, 503), (4100, 200)), [_rec(1000)])
    assert rep["cold_start"]["dependency_errors"] == 1
    assert rep["cold_start"]["n"] == 2


def test_cold_start_with_no_successful_sample_is_not_reported_as_met():
    rep = runner.perf_summary("R", _cold((100, 503)), [_rec(1000)])
    assert not rep["target_status"]["cold_start"].startswith("達成")


def test_both_within_target_are_reported_met():
    rep = runner.perf_summary("R", _cold((3000, 200), (4000, 200)), [_rec(900), _rec(1200)])
    assert rep["target_status"]["warm_ask"].startswith("達成")
    assert rep["target_status"]["cold_start"].startswith("達成")


def test_warm_non_200_samples_are_excluded_from_latency_but_counted_as_errors():
    # R13 N1／m2-04-d-D16：快速失敗（例如 503）不得拉低暖機 P95，與冷啟同規則
    rep = runner.perf_summary("R", _cold((3000, 200)), [_rec(9000), _rec(9500), _rec(5, 503)])
    assert rep["warm_ask"]["n"] == 2
    assert rep["warm_ask"]["dependency_errors"] == 1
    assert rep["warm_ask"]["p50"] == 9000



def test_stage_and_search_latencies_exclude_failed_samples_and_count_errors():
    # R15 N7：各階段與 Search 與暖機 Ask 使用同一口徑：只統計成功樣本，失敗另計依賴錯誤
    ok = {"ask": {"ms": 900, "status": 200}, "search": {"ms": 100, "status": 200}, "trace": {"stages_ms": {"model": 800}}}
    bad = {"ask": {"ms": 5, "status": 503}, "search": {"ms": 3, "status": 503}, "trace": {"stages_ms": {"model": 1}}}
    rep = runner.perf_summary("R", _cold((3000, 200)), [ok, bad])
    assert rep["warm_stages_ms"]["model"]["n"] == 1
    assert rep["search"]["n"] == 1
    assert rep["search"]["dependency_errors"] == 1
