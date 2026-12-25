"""W5／W5-0025：候選查詢在 completed 存量增加時的空掃描成本（效能量測，不是功能測試）。

設計理由：
- Registrar 每一輪都從游標 (None, None) 開始（``vector_job_registrar.run_once``），系統穩定後幾乎所有
  completed 工作都已有向量授權。0024 的查詢要走過全部歷史列才能確認「沒有候選」，成本為 O(N)；
  W5-0025（Migration 0025）改由待登錄佇列驅動，已登錄的工作已出列，空掃描不應再隨存量成長。
  這個空掃描每個輪詢間隔（預設 2 秒）就發生一次，是 W5 要量的最壞情況。
- 資料走正式契約：``upload_recovery.claim``／``finish`` 建立工作，由真正的 ``VectorJobRegistrar``
  登錄向量授權；只有「解析完成」這一步由管理員直接 UPDATE（會觸發 0025 的入列觸發器）。不以 ``session_replication_role`` 或直接 INSERT 複製列：授權表的保護觸發器是 ENABLE ALWAYS，
  而且 ``(tenant_id, document_version_id)`` 唯一，複製列會牽動 6 張表，也會讓資料失真。
- 以線性回歸呈現每千筆的掃描成本與固定成本；0024 的歷史數字見 TEST_EVIDENCE 2026-12-08 W5。
  W5-0025 的驗收（使用者 2026-12-08）：completed 50 萬與 100 萬筆，每次輪詢耗時不得隨存量明顯增加。
  量測時 shared buffers 是熱的；冷快取（重啟後、資料大於記憶體）只會更慢，結果應視為下限。

以 ``RUN_M2_05_BENCH=1`` 啟用（另需 ``RUN_M2_05_POSTGRES_TESTS=1`` 與隔離的 head 資料庫），
執行方式：``python scripts/testing/run_m2_05_postgres_isolated.py`` 之外另跑，見 TEST_EVIDENCE。
結果以一行 ``W5_BENCH {json}`` 輸出到 stdout（需 ``-s``），並寫入 ``/tmp/w5_bench.json``。

兩種量測分開執行（各自一個拋棄式資料庫）：
- 空掃描：``W5_BENCH_CHECKPOINTS=100000,500000,1000000 … -k w5_empty -s``。
- 回填：``W5_BACKFILL_ROWS=1000000 … -k w5_backfill -s``。資料在 0024 階段建立，隔離腳本計時
  ``alembic upgrade 0025``（``W5_MIGRATION_0025_MS``，含 alembic 啟動時間），本檔再檢查佇列筆數與第一頁耗時。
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
# 回填量測：在 0024 階段建立這麼多筆「completed 但未登錄」的工作，讓 0025 的回填全部入列（最壞情況）。
BACKFILL_ROWS = int(os.getenv("W5_BACKFILL_ROWS", "0"))
BACKFILL_SEED_FILE = "/tmp/w5_backfill_seed.json"
REGISTER_CHUNK = int(os.getenv("W5_BENCH_REGISTER_CHUNK", "20000"))
BACKLOG_PROBE = int(os.getenv("W5_BENCH_BACKLOG_PROBE", "1000"))
QUEUE = "vector_index.initial_candidate_queue"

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


def _bench_tenant(admin):
    """建立量測用租戶，並把工作階段效期延長到 7 天。

    夾具預設 1 小時；百萬筆的建資料超過 1 小時後，upload_recovery 會依契約以 P1201 拒絕
    （2026-12-26 實際發生）。候選查詢不看工作階段，延長效期不影響量測對象。
    """
    ctx = _new_tenant(admin)
    with admin.begin() as db:
        db.execute(text("UPDATE public.sessions SET expires_at = clock_timestamp() + interval '7 days' "
                        "WHERE id = :s"), {"s": ctx.session})
    return ctx


def _completed(admin, tenant):
    with admin.connect() as db:
        return db.scalar(text("SELECT count(*) FROM public.document_index_jobs WHERE tenant_id = :t "
                              "AND status = 'completed'"), {"t": tenant})


def _grow_to(admin, ctx, target, batch=int(os.getenv("W5_BENCH_SEED_BATCH", "1000"))):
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
    stalled = 0
    while True:
        report = registrar.run_once()
        assert not report.early_backoff_triggered, report
        progressed = report.accepted + report.replayed
        total += progressed
        if report.candidates_fetched == 0:
            return total
        # 取得候選卻連續沒有登錄任何一筆（例如全部在冷卻中）時直接失敗，避免空轉到容器逾時。
        stalled = 0 if progressed else stalled + 1
        assert stalled < 5, report


def _time_scan(engine, expected_rows=0):
    """在 Registrar 登入下呼叫正式函式；關掉 statement_timeout 才能量到超過 5 秒的實際耗時。

    函式本體會 ``SET LOCAL statement_timeout = '5000ms'``，對當次呼叫不生效，但會限制同交易之後的語句
    （2026-12-26 實測：第二次呼叫在 5 秒被取消）。所以每次呼叫各用一個交易，並在呼叫前重新關掉逾時。
    """
    samples = []
    with engine.connect() as db:
        for _ in range(REPEATS):
            db.exec_driver_sql("SET LOCAL statement_timeout = 0")
            started = time.perf_counter()
            rows = db.execute(text("SELECT count(*) FROM vector_index.list_initial_candidates(:h, 50)"),
                              {"h": HYBRID_HASH}).scalar()
            samples.append((time.perf_counter() - started) * 1000)
            db.rollback()
            assert rows == expected_rows
    return samples


def _first_page_sql():
    """取出 head 函式（0025）全租戶、無游標分支的查詢本體，LIMIT 固定為 50。"""
    sql = open(os.path.join(os.path.dirname(__file__), "..", "migrations", "versions",
                            "0025_vector_candidate_queue.sql"), encoding="utf-8").read()
    start = sql.index("RETURN QUERY", sql.index("IF p_tenant_id IS NULL AND p_after_created_at IS NULL"))
    return sql[start + len("RETURN QUERY"): sql.index("LIMIT p_limit;", start)] + "LIMIT 50"


def _print_planned(admin, label):
    """只做規劃、不執行（計畫很差時執行會花很久）：印出規劃器此刻選的計畫與估計列數，診斷用。"""
    if os.getenv("W5_BENCH_PRINT_PLAN") != "1":
        return
    with admin.connect() as db:
        plan = db.execute(text("EXPLAIN (FORMAT JSON) " + _first_page_sql())).scalar()
        db.rollback()

    def outline(node):
        target = node.get("Index Name") or node.get("Relation Name")
        return {"node": node["Node Type"] + (f" on {target}" if target else ""), "est_rows": node.get("Plan Rows"),
                "children": [outline(child) for child in node.get("Plans", [])]}

    print(f"W5_PLANNED {label} " + json.dumps(outline(plan[0]["Plan"])), flush=True)


def _refresh_stats(admin):
    """更新統計資訊。W5_BENCH_STATS=all（預設）更新整個資料庫，queue 只更新佇列表，none 不更新。"""
    mode = os.getenv("W5_BENCH_STATS", "all")
    if mode == "none":
        return
    with admin.begin() as db:
        db.exec_driver_sql("ANALYZE" if mode == "all" else f"ANALYZE {QUEUE}")


def _explain(admin):
    """對 0025 定義的函式（之後的版本沒有重新定義）全租戶、無游標分支的查詢做 EXPLAIN (ANALYZE, BUFFERS)，取總時間、buffer 數與
    驅動節點，證明查詢由佇列索引的有序掃描驅動。"""
    with admin.connect() as db:
        plan = db.execute(text("EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + _first_page_sql())).scalar()
        db.rollback()
    top = plan[0]
    node = top["Plan"]
    if os.getenv("W5_BENCH_PRINT_PLAN") == "1":
        print("W5_PLAN " + json.dumps(_outline(node)), flush=True)
    return {"execution_ms": round(top["Execution Time"], 1),
            "shared_hit": node.get("Shared Hit Blocks"), "shared_read": node.get("Shared Read Blocks"),
            "queue_scans": sorted(_scans_on(node, "initial_candidate_queue")),
            "queue_inner": _is_inner(node, "initial_candidate_queue"), "sort_nodes": _count(node, "Sort")}


def _is_inner(node, relation, inner=False):
    """指定表的掃描是否落在某個巢狀迴圈的內側。是的話，查詢其實由別的表驅動，佇列只是被逐筆查找
    （2026-12-26 實測：佇列量與歷史量相當時，規劃器改由授權快照表循序掃描驅動）。
    不用 Actual Loops 判斷：平行查詢下每個工作行程各算一次，驅動端的迴圈數也會大於 1。"""
    if node.get("Relation Name") == relation:
        return inner
    children = node.get("Plans", [])
    nested = node["Node Type"] == "Nested Loop"
    return any(_is_inner(child, relation, inner or (nested and i > 0)) for i, child in enumerate(children))


def _count(node, node_type):
    return (node["Node Type"] == node_type) + sum(_count(child, node_type) for child in node.get("Plans", []))


def _buffers(explain):
    """查詢讀取的共享緩衝頁數（命中加讀取）。與計畫形狀無關，是判斷成本是否隨資料量成長最直接的依據。"""
    return (explain["shared_hit"] or 0) + (explain["shared_read"] or 0)


def _outline(node):
    """把計畫樹縮成節點型別、對象、實際列數與迴圈數，用來判讀 LIMIT 是否提早停止（診斷用）。"""
    label = node["Node Type"]
    target = node.get("Index Name") or node.get("Relation Name")
    if target:
        label += f" on {target}"
    if node.get("Join Type"):
        label += f" [{node['Join Type']}]"
    return {"node": label, "rows": node.get("Actual Rows"), "loops": node.get("Actual Loops"),
            "removed": node.get("Rows Removed by Filter"), "sort_key": node.get("Sort Key"),
            "children": [_outline(child) for child in node.get("Plans", [])]}


def _scans_on(node, relation):
    """列出計畫中掃描指定表的節點型別與索引名稱（例如 Index Scan on idx_initial_candidate_queue_created）。"""
    found = set()
    if node.get("Relation Name") == relation:
        found.add(f"{node['Node Type']}:{node.get('Index Name', '-')}")
    for child in node.get("Plans", []):
        found |= _scans_on(child, relation)
    return found


def _registrar_login(admin, logins):  # noqa: F811
    """建立 Registrar 登入，回傳 (產品 Registrar, 產品 engine, 不帶 statement_timeout 的量測 engine)。"""
    name, password = logins.role("GRANT agent_runtime TO {r} WITH INHERIT TRUE, SET FALSE, ADMIN FALSE")
    url = admin.url.set(username=name, password=password).render_as_string(hide_password=False)
    config = RegistrarConfig(database_url=url, model_spec_hash=HYBRID_HASH, batch_size=200)
    reg_engine = build_registrar_engine(config)
    registrar = VectorJobRegistrar(reg_engine, config)
    registrar.verify_ready()
    return registrar, reg_engine, create_engine(url, poolclass=NullPool)


def _regression(xs, ys):
    """回傳 (斜率, 截距, 相關係數)。點數不足或數值完全持平時統計函式會拋 StatisticsError
    （持平正是 0025 預期的結果），此時以 0 斜率與 None 相關係數表示，不得讓驗收斷言因此跳過。"""
    if len(xs) < 2:
        return 0.0, ys[0], None
    slope, intercept = statistics.linear_regression(xs, ys)
    try:
        correlation = round(statistics.correlation(xs, ys), 4) if len(xs) > 2 else None
    except statistics.StatisticsError:
        correlation = None
    return slope, intercept, correlation


def test_w5_empty_scan_cost_does_not_grow_with_completed_backlog(admin, logins):  # noqa: F811
    ctx = _bench_tenant(admin)
    registrar, reg_engine, raw_engine = _registrar_login(admin, logins)
    points = []
    try:
        for target in CHECKPOINTS:
            t0 = time.perf_counter()
            registered = 0
            # 分段建立、分段登錄：一次堆出數十萬筆待登錄時，取第一頁的成本會隨待登錄量成長
            # （見回填量測），登錄過程可能碰到 Registrar 的 statement_timeout。
            # 每段建完先更新統計資訊再登錄：統計過時時，2 萬筆待登錄就可能讓 Registrar 的掃描
            # 超過 5 秒被取消（2026-12-26 第二輪實際發生兩次，sqlstate 57014；只更新佇列表不夠）。
            # 這是為了能建出百萬筆資料的量測手段，不是產品行為；該現象另記於 TEST_EVIDENCE。
            while (have := _completed(admin, ctx.tenant)) < target:
                _grow_to(admin, ctx, min(target, have + REGISTER_CHUNK))
                _refresh_stats(admin)
                _print_planned(admin, f"before_register completed={min(target, have + REGISTER_CHUNK)}")
                registered += _register_all(registrar)
            seed_s = time.perf_counter() - t0
            # 佇列表也更新統計：正式環境的 autovacuum 會在大量入列、出列後把它視為空表，
            # 量測要涵蓋這個狀態下的計畫（空表若改走循序掃描，會讀到尚未回收的頁面）。
            with admin.begin() as db:
                for tbl in ("public.document_index_jobs", "index_auth_grant.accepted", "vector_index.grants", QUEUE):
                    db.exec_driver_sql(f"ANALYZE {tbl}")
            samples = _time_scan(raw_engine)
            points.append({"completed": _completed(admin, ctx.tenant), "registered_this_step": registered,
                           "seed_seconds": round(seed_s, 1), "scan_ms": [round(s, 1) for s in samples],
                           "scan_ms_median": round(statistics.median(samples), 1), "explain": _explain(admin)})
            if BACKLOG_PROBE:
                # 少量待登錄（平常運作的狀態）：大量歷史之上新增一小批，量取第一頁的耗時與計畫。
                _grow_to(admin, ctx, points[-1]["completed"] + BACKLOG_PROBE)
                with admin.begin() as db:
                    db.exec_driver_sql(f"ANALYZE {QUEUE}")
                probe = _time_scan(raw_engine, expected_rows=min(50, BACKLOG_PROBE))
                points[-1]["backlog_probe"] = {
                    "queued": BACKLOG_PROBE, "scan_ms": [round(s, 1) for s in probe],
                    "scan_ms_median": round(statistics.median(probe), 1), "explain": _explain(admin)}
                _register_all(registrar)
            print("W5_POINT " + json.dumps(points[-1]), flush=True)
    finally:
        reg_engine.dispose()
        raw_engine.dispose()

    # 函式每次呼叫都先做角色閉包安全檢查（0025 沿用 0024 的檢查），是與資料量無關的固定成本；
    # 掃描成本以 EXPLAIN 的執行時間做線性回歸，固定成本取「總耗時 − 掃描時間」的中位數。
    xs = [p["completed"] for p in points]
    ys = [p["explain"]["execution_ms"] for p in points]
    overhead = statistics.median(p["scan_ms_median"] - p["explain"]["execution_ms"] for p in points)
    slope, intercept, correlation = _regression(xs, ys)
    threshold = int((TIMEOUT_MS - overhead - intercept) / slope) if slope > 0 else None
    result = {"points": points, "scan_ms_per_1k_rows": round(slope * 1000, 3), "scan_intercept_ms": round(intercept, 2),
              "fixed_overhead_ms": round(overhead, 1), "estimated_rows_at_5s_timeout": threshold,
              "correlation": correlation}
    print("W5_BENCH " + json.dumps(result), flush=True)
    with open("/tmp/w5_bench.json", "w", encoding="utf-8") as fh:
        json.dump(result, fh)
    # W5-0025 驗收：空掃描不得隨 completed 存量明顯增加。分兩層檢查：
    # 1) 掃描本身（EXPLAIN 執行時間，不含固定成本）：最大量級不得超過最小量級的 1.5 倍加 5 ms。
    #    0024 在 10 倍存量時掃描成長約 14 倍（TEST_EVIDENCE 2026-12-08 W5），這個門檻足以分辨。
    # 2) 函式總耗時（含固定的閉包檢查）：1.5 倍加 50 ms，容許快取與量測抖動。
    # 成長判定是「最後一個量級對第一個量級」，只有一個檢查點時下列比較恆為真，所以直接失敗。
    assert len(points) >= 2, "W5_BENCH_CHECKPOINTS 至少要兩個量級才能判定成本是否隨存量成長"
    first, last = points[0], points[-1]
    assert last["explain"]["execution_ms"] <= first["explain"]["execution_ms"] * 1.5 + 5, (first, last)
    assert last["scan_ms_median"] <= first["scan_ms_median"] * 1.5 + 50, (first, last)
    # 3) 讀取的緩衝頁數不得隨存量成長：這項與計畫形狀、快取、機器負載都無關。計畫中出現佇列表並不足以證明
    #    成本與存量無關（佇列可能只是巢狀迴圈的內側，或被循序掃描），所以用頁數判定；
    #    queue_scans／queue_inner／sort_nodes 只記錄供判讀。
    assert _buffers(last["explain"]) <= _buffers(first["explain"]) * 1.5 + 200, (first, last)
    assert all(p["explain"]["queue_scans"] for p in points), [p["explain"] for p in points]
    # 少量待登錄（平常運作）：成本只能隨待登錄量、不得隨歷史量成長，且在 Registrar 的 statement_timeout 之內。
    probes = [p["backlog_probe"] for p in points if "backlog_probe" in p]
    for probe in probes:
        assert probe["scan_ms_median"] < TIMEOUT_MS, probe
        assert _buffers(probe["explain"]) <= _buffers(probes[0]["explain"]) * 1.5 + 2000, (probes[0], probe)
        assert probe["explain"]["execution_ms"] <= probes[0]["explain"]["execution_ms"] * 1.5 + 20, (probes[0], probe)


def test_w5_seed_at_0024_unregistered_backlog(admin):
    """僅在 M2_05_PHASE=seed0024 且設定 W5_BACKFILL_ROWS 時執行：建立 0025 回填要處理的存量。

    全部是「completed 但未登錄」的工作，回填會把每一筆都寫入佇列，是回填耗時的最壞情況
    （正式環境升級時多數工作已登錄，回填只需掃過、不需寫入）。
    """
    if os.getenv("M2_05_PHASE") != "seed0024" or not BACKFILL_ROWS:
        pytest.skip("僅由隔離腳本在 0024 階段、設定 W5_BACKFILL_ROWS 時執行")
    with admin.connect() as db:
        assert db.scalar(text("SELECT version_num FROM alembic_version")) == "0024_vector_initial_candidates"
    ctx = _bench_tenant(admin)
    try:
        t0 = time.perf_counter()
        _grow_to(admin, ctx, BACKFILL_ROWS)
        seed_s = time.perf_counter() - t0
        assert _completed(admin, ctx.tenant) == BACKFILL_ROWS
        # 大量寫入後 autovacuum 會持有各表的 ShareUpdateExclusive 鎖，0025 的 LOCK TABLE … NOWAIT 會因此失敗
        # （2026-12-26 試跑實際發生）。這裡先完成整庫 VACUUM ANALYZE：它會等待進行中的 autovacuum，
        # 做完後 autovacuum 短時間內沒有理由再啟動，統計資訊也與正式環境升級前的狀態相近。
        with admin.connect().execution_options(isolation_level="AUTOCOMMIT") as db:
            db.exec_driver_sql("VACUUM ANALYZE")
    finally:
        # Migration 0025 的 Preflight 要求沒有其他連線，離開前必須釋放 runtime 連線。
        ctx.runtime.dispose()
    with open(BACKFILL_SEED_FILE, "w", encoding="utf-8") as fh:
        json.dump({"tenant": str(ctx.tenant), "rows": BACKFILL_ROWS, "seed_seconds": round(seed_s, 1)}, fh)


def test_w5_backfill_queues_every_seeded_job_and_first_page_stays_fast(admin, logins):  # noqa: F811
    """0025 回填後：0024 階段建立的每一筆都在佇列中，而且大量待登錄時取第一頁的成本仍然很小。

    回填耗時由隔離腳本在 ``alembic upgrade 0025`` 前後計時，輸出 ``W5_MIGRATION_0025_MS``。
    """
    if not BACKFILL_ROWS:
        pytest.skip("需要 W5_BACKFILL_ROWS")
    # 有要求回填量測卻沒有種子，代表 0024 階段沒有建立資料；略過會讓整體顯示通過，所以直接失敗。
    assert os.path.exists(BACKFILL_SEED_FILE), "找不到 0024 階段的回填種子，回填量測沒有資料可量"
    with open(BACKFILL_SEED_FILE, encoding="utf-8") as fh:
        seed = json.load(fh)
    with admin.connect() as db:
        queued = db.scalar(text(f"SELECT count(*) FROM {QUEUE} WHERE tenant_id = :t"), {"t": seed["tenant"]})
        size = db.scalar(text(f"SELECT pg_total_relation_size('{QUEUE}')"))
    assert queued == seed["rows"]
    _, reg_engine, raw_engine = _registrar_login(admin, logins)
    expected = min(50, seed["rows"])

    def measure():
        samples = _time_scan(raw_engine, expected_rows=expected)
        return {"first_page_ms": [round(s, 1) for s in samples],
                "first_page_ms_median": round(statistics.median(samples), 1), "explain": _explain(admin)}

    try:
        # 0025 回填後沒有對佇列做 ANALYZE，升級剛完成時規劃器沒有佇列的統計資訊；autovacuum 之後才會補上。
        # 兩種狀態分開量：前者是升級後第一段時間的實際狀況，後者是穩定後的狀況。
        with admin.connect() as db:
            analyzed_before = db.scalar(text(
                "SELECT (last_analyze IS NOT NULL OR last_autoanalyze IS NOT NULL) FROM pg_stat_user_tables "
                "WHERE schemaname = 'vector_index' AND relname = 'initial_candidate_queue'"))
        before = measure()
        with admin.begin() as db:
            db.exec_driver_sql(f"ANALYZE {QUEUE}")
        after = measure()
    finally:
        reg_engine.dispose()
        raw_engine.dispose()
    result = {"queued": queued, "queue_total_bytes": size, "seed_seconds": seed["seed_seconds"],
              "queue_analyzed_before_first_measure": analyzed_before,
              "before_analyze": before, "after_analyze": after}
    print("W5_BACKFILL " + json.dumps(result), flush=True)
    # 斷言只針對 ANALYZE 之後（穩定狀態）：取 50 筆的成本必須與佇列總量無關（LIMIT 提早停止），
    # 以讀取頁數判定：每筆候選約 20～30 頁，50 筆不應超過 1 萬頁；並須在 Registrar 掃描交易的
    # statement_timeout 之內，否則回填後的存量永遠排不掉。
    # ANALYZE 之前的數字只記錄、不斷言，由 TEST_EVIDENCE 判讀是否需要在升級程序補 ANALYZE。
    # Registrar 每一次掃描超過逾時都會被取消，所以每個樣本都必須在逾時之內；中位數只留作紀錄。
    assert max(after["first_page_ms"]) < TIMEOUT_MS, after
    assert _buffers(after["explain"]) <= 10000, after
