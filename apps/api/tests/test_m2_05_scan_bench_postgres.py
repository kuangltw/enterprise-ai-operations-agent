"""W5／W5-0025：候選查詢在 completed 存量增加時的空掃描成本（效能量測，不是功能測試）。

設計理由：
- Registrar 每一輪都從游標 (None, None) 開始（``vector_job_registrar.run_once``），系統穩定後幾乎所有
  completed 工作都已有向量授權。0024 的查詢要走過全部歷史列才能確認「沒有候選」，成本為 O(N)；
  W5-0025（Migration 0025）改由待登錄佇列驅動，已登錄的工作已出列，空掃描不應再隨存量成長。
  這個空掃描每個輪詢間隔（預設 2 秒）就發生一次，是 W5 要量的最壞情況。
- 資料全程走正式契約：``upload_recovery.claim``／``finish`` 建立工作，由真正的 ``VectorJobRegistrar``
  登錄向量授權。不以 ``session_replication_role`` 或直接 INSERT 複製列：授權表的保護觸發器是 ENABLE ALWAYS，
  而且 ``(tenant_id, document_version_id)`` 唯一，複製列會牽動 6 張表，也會讓資料失真。
- 以線性回歸呈現每千筆的掃描成本與固定成本；0024 的歷史數字見 TEST_EVIDENCE 2026-12-08 W5。
  W5-0025 的驗收（使用者 2026-12-08）：completed 50 萬與 100 萬筆，每次輪詢耗時不得隨存量明顯增加。
  量測時 shared buffers 是熱的；冷快取（重啟後、資料大於記憶體）只會更慢，結果應視為下限。

以 ``RUN_M2_05_BENCH=1`` 啟用（另需 ``RUN_M2_05_POSTGRES_TESTS=1`` 與隔離的 head 資料庫），
執行方式：``python scripts/testing/run_m2_05_postgres_isolated.py`` 之外另跑，見 TEST_EVIDENCE。
結果以一行 ``W5_BENCH {json}`` 輸出到 stdout（需 ``-s``），並寫入 ``/tmp/w5_bench.json``。
"""

import json
import os
import statistics
import time

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.pool import NullPool

from src.vector_job_registrar import RegistrarConfig, VectorJobRegistrar, build_registrar_engine
from test_m2_05_candidates_postgres import HYBRID_HASH, _new_tenant, admin, logins  # noqa: F401

pytestmark = pytest.mark.skipif(
    os.getenv("RUN_M2_05_POSTGRES_TESTS") != "1" or os.getenv("RUN_M2_05_BENCH") != "1",
    reason="W5 效能量測：需要 RUN_M2_05_POSTGRES_TESTS=1、RUN_M2_05_BENCH=1 與隔離的 head 資料庫",
)

CHECKPOINTS = [int(x) for x in os.getenv("W5_BENCH_CHECKPOINTS", "10000,50000,100000").split(",")]
REPEATS = 5
TIMEOUT_MS = 5000  # 與 Registrar 掃描交易的 statement_timeout 一致

# 以 runtime 登入在資料庫內迴圈呼叫正式的 upload 契約；每批一個交易，避免單一交易過大。
_CREATE_BATCH = """
DO $$
DECLARE r record; req uuid;
BEGIN
  FOR i IN 1..%(n)s LOOP
    req := gen_random_uuid();
    SELECT * INTO r FROM upload_recovery.claim(
      '%(t)s'::uuid, '%(u)s'::uuid, '%(s)s'::uuid, req, 'synthetic', repeat('a', 64), 12, NULL);
    PERFORM upload_recovery.finish('%(t)s'::uuid, '%(u)s'::uuid, '%(s)s'::uuid, req,
      r.version_id, r.generation, r.attempt_id, true);
  END LOOP;
END $$;
"""

# 與測試夾具 _UPDATE_BY_STATE['completed'] 相同的推進方式（解析 Worker 的完成結果由超級使用者模擬）。
_COMPLETE_PENDING = """
UPDATE public.document_index_jobs
SET status = 'completed', lease_token = gen_random_uuid(), lease_generation = gen_random_uuid(),
    lease_binding_id = :b, lease_expires_at = clock_timestamp() + interval '1 hour', completion_hash = repeat('a', 64)
WHERE tenant_id = :t AND status = 'pending'
"""


def _completed(admin, tenant):
    with admin.connect() as db:
        return db.scalar(text("SELECT count(*) FROM public.document_index_jobs WHERE tenant_id = :t "
                              "AND status = 'completed'"), {"t": tenant})


def _grow_to(admin, ctx, target, batch=1000):
    have = _completed(admin, ctx.tenant)
    while have < target:
        n = min(batch, target - have)
        with ctx.runtime.begin() as db:
            db.exec_driver_sql(_CREATE_BATCH % {"n": n, "t": ctx.tenant, "u": ctx.user, "s": ctx.session})
        with admin.begin() as db:
            db.execute(text(_COMPLETE_PENDING), {"b": ctx.binding, "t": ctx.tenant})
        have += n


def _register_all(registrar):
    """以產品 run_once 登錄到收斂；回傳登錄筆數。"""
    total = 0
    while True:
        report = registrar.run_once()
        assert not report.early_backoff_triggered, report
        total += report.accepted + report.replayed
        if report.candidates_fetched == 0:
            return total


def _time_empty_scan(engine):
    """在 Registrar 登入下呼叫正式函式；關掉 statement_timeout 才能量到超過 5 秒的實際耗時。"""
    samples = []
    with engine.connect() as db:
        db.exec_driver_sql("SET statement_timeout = 0")
        for _ in range(REPEATS):
            started = time.perf_counter()
            rows = db.execute(text("SELECT count(*) FROM vector_index.list_initial_candidates(:h, 50)"),
                              {"h": HYBRID_HASH}).scalar()
            samples.append((time.perf_counter() - started) * 1000)
            assert rows == 0
        db.rollback()
    return samples


def _explain(admin):
    """對 head 函式（0025）全租戶、無游標分支的查詢做 EXPLAIN (ANALYZE, BUFFERS)，取總時間、buffer 數與
    驅動節點，證明查詢由佇列索引的有序掃描驅動。"""
    sql = open(os.path.join(os.path.dirname(__file__), "..", "migrations", "versions",
                            "0025_vector_candidate_queue.sql"), encoding="utf-8").read()
    start = sql.index("RETURN QUERY", sql.index("IF p_tenant_id IS NULL AND p_after_created_at IS NULL"))
    body = sql[start + len("RETURN QUERY"): sql.index("LIMIT p_limit;", start)] + "LIMIT 50"
    with admin.connect() as db:
        plan = db.execute(text("EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + body)).scalar()
        db.rollback()
    top = plan[0]
    node = top["Plan"]
    return {"execution_ms": round(top["Execution Time"], 1),
            "shared_hit": node.get("Shared Hit Blocks"), "shared_read": node.get("Shared Read Blocks"),
            "queue_scans": sorted(_scans_on(node, "initial_candidate_queue"))}


def _scans_on(node, relation):
    """列出計畫中掃描指定表的節點型別與索引名稱（例如 Index Scan on idx_initial_candidate_queue_created）。"""
    found = set()
    if node.get("Relation Name") == relation:
        found.add(f"{node['Node Type']}:{node.get('Index Name', '-')}")
    for child in node.get("Plans", []):
        found |= _scans_on(child, relation)
    return found


def test_w5_empty_scan_cost_grows_linearly_and_estimate_timeout_threshold(admin, logins):  # noqa: F811
    ctx = _new_tenant(admin)
    name, password = logins.role("GRANT agent_runtime TO {r} WITH INHERIT TRUE, SET FALSE, ADMIN FALSE")
    url = admin.url.set(username=name, password=password).render_as_string(hide_password=False)
    config = RegistrarConfig(database_url=url, model_spec_hash=HYBRID_HASH, batch_size=200)
    reg_engine = build_registrar_engine(config)
    raw_engine = create_engine(url, poolclass=NullPool)
    registrar = VectorJobRegistrar(reg_engine, config)
    registrar.verify_ready()
    points = []
    try:
        for target in CHECKPOINTS:
            t0 = time.perf_counter()
            _grow_to(admin, ctx, target)
            registered = _register_all(registrar)
            seed_s = time.perf_counter() - t0
            with admin.begin() as db:
                for tbl in ("public.document_index_jobs", "index_auth_grant.accepted", "vector_index.grants"):
                    db.exec_driver_sql(f"ANALYZE {tbl}")
            samples = _time_empty_scan(raw_engine)
            points.append({"completed": _completed(admin, ctx.tenant), "registered_this_step": registered,
                           "seed_seconds": round(seed_s, 1), "scan_ms": [round(s, 1) for s in samples],
                           "scan_ms_median": round(statistics.median(samples), 1), "explain": _explain(admin)})
            print("W5_POINT " + json.dumps(points[-1]), flush=True)
    finally:
        reg_engine.dispose()
        raw_engine.dispose()

    # 函式每次呼叫都先做角色閉包安全檢查（0025 沿用 0024 的檢查），是與資料量無關的固定成本；
    # 掃描成本以 EXPLAIN 的執行時間做線性回歸，固定成本取「總耗時 − 掃描時間」的中位數。
    xs = [p["completed"] for p in points]
    ys = [p["explain"]["execution_ms"] for p in points]
    overhead = statistics.median(p["scan_ms_median"] - p["explain"]["execution_ms"] for p in points)
    slope, intercept = statistics.linear_regression(xs, ys)
    threshold = int((TIMEOUT_MS - overhead - intercept) / slope) if slope > 0 else None
    result = {"points": points, "scan_ms_per_1k_rows": round(slope * 1000, 3), "scan_intercept_ms": round(intercept, 2),
              "fixed_overhead_ms": round(overhead, 1), "estimated_rows_at_5s_timeout": threshold,
              "correlation": round(statistics.correlation(xs, ys), 4) if len(xs) > 2 else None}
    print("W5_BENCH " + json.dumps(result), flush=True)
    with open("/tmp/w5_bench.json", "w", encoding="utf-8") as fh:
        json.dump(result, fh)
    # W5-0025 驗收：空掃描不得隨 completed 存量明顯增加。門檻取「最小量級的中位數 1.5 倍再加 50 ms」，
    # 容許快取與量測抖動；0024 在 10 倍存量時掃描成長約 14 倍（TEST_EVIDENCE 2026-12-08 W5）。
    first, last = points[0]["scan_ms_median"], points[-1]["scan_ms_median"]
    assert last <= first * 1.5 + 50, (first, last)
    # 查詢必須由佇列驅動（佇列表出現在計畫中），否則量到的不是 0025 的查詢。
    assert all(p["explain"]["queue_scans"] for p in points), [p["explain"] for p in points]
