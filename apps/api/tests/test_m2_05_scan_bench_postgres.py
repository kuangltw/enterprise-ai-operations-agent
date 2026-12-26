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
REPEATS = 10  # 同一連線連續呼叫：Registrar 是長連線，plpgsql 的語句第 6 次執行起可能改用通用計畫
TIMEOUT_MS = 5000  # 與 Registrar 掃描交易的 statement_timeout 一致
# 回填量測：在 0024 階段建立這麼多筆「completed 但未登錄」的工作，讓 0025 的回填全部入列（最壞情況）。
BACKFILL_ROWS = int(os.getenv("W5_BACKFILL_ROWS", "0"))
BACKFILL_SEED_FILE = "/tmp/w5_backfill_seed.json"
REGISTER_CHUNK = int(os.getenv("W5_BENCH_REGISTER_CHUNK", "20000"))
BACKLOG_PROBE = int(os.getenv("W5_BENCH_BACKLOG_PROBE", "1000"))
# 回填量測在消化這麼多筆之後再量一次第一頁（0 表示不做）。
BACKFILL_DRAIN = int(os.getenv("W5_BACKFILL_DRAIN", "20000"))
# 失效列量測的各個量級；未設定時該測試略過。
REVOKED_ROWS = [int(x) for x in os.getenv("W5_REVOKED_ROWS", "").split(",") if x]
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


_CALL = ("SELECT * FROM vector_index.list_initial_candidates(CAST(:h AS text), 50, CAST(:t AS uuid), "
         "CAST(:a AS timestamptz), CAST(:j AS uuid))")


def _call_params(tenant=None, after=None):
    """after 為上一頁最後一列的 (parse_created_at, source_parse_job_id)；None 表示第一頁。"""
    return {"h": HYBRID_HASH, "t": tenant, "a": after[0] if after else None, "j": after[1] if after else None}


def _time_scan(engine, expected_rows=0, tenant=None, after=None, repeats=REPEATS):
    """在 Registrar 登入下、同一連線連續呼叫正式函式；關掉 statement_timeout 才能量到超過 5 秒的實際耗時。

    函式本體會 ``SET LOCAL statement_timeout = '5000ms'``，對當次呼叫不生效，但會限制同交易之後的語句
    （2026-12-26 實測：第二次呼叫在 5 秒被取消）。所以每次呼叫各用一個交易，並在呼叫前重新關掉逾時。
    回傳 (各次耗時, 最後一次呼叫的結果列)。
    """
    samples, rows = [], []
    with engine.connect() as db:
        for _ in range(repeats):
            db.exec_driver_sql("SET LOCAL statement_timeout = 0")
            started = time.perf_counter()
            rows = db.execute(text(_CALL), _call_params(tenant, after)).all()
            samples.append((time.perf_counter() - started) * 1000)
            db.rollback()
            assert len(rows) == expected_rows
    return samples, rows


def _refresh_stats(admin):
    """更新統計資訊。W5_BENCH_STATS=all（預設）更新整個資料庫，queue 只更新佇列表，none 不更新。"""
    mode = os.getenv("W5_BENCH_STATS", "all")
    if mode == "none":
        return
    with admin.begin() as db:
        db.exec_driver_sql("ANALYZE" if mode == "all" else f"ANALYZE {QUEUE}")


def _explain(engine, tenant=None, after=None):
    """以 Registrar 登入對「函式呼叫本身」做 EXPLAIN (ANALYZE, BUFFERS)，取執行時間與讀取的緩衝頁數。

    Function Scan 節點的頁數包含函式內所有語句的讀取量（含每次呼叫固定的閉包檢查），執行時間也含固定成本。
    W5-0028 起函式改為游標逐筆驗權，沒有單一查詢語句可以單獨 EXPLAIN，所以量整個呼叫；
    2026-12-26 以前的紀錄量的是 0025 的查詢語句本身（不含固定成本），兩者的絕對值不能直接比較。
    先在同一連線呼叫 6 次再量：排除新連線填系統目錄快取的讀取，也讓函式內的語句進入可能改用通用計畫的狀態。
    temp_blocks 必須為 0：游標若退化成排序整個佇列，排序可能落到暫存檔而不計入共享頁數。
    """
    params = _call_params(tenant, after)
    with engine.connect() as db:
        try:
            for _ in range(6):
                db.exec_driver_sql("SET LOCAL statement_timeout = 0")
                db.execute(text(_CALL), params).all()
                db.rollback()
            db.exec_driver_sql("SET LOCAL statement_timeout = 0")
            plan = db.execute(text("EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + _CALL), params).scalar()
        finally:
            db.rollback()
    top = plan[0]
    node = top["Plan"]
    return {"execution_ms": round(top["Execution Time"], 1), "rows": node.get("Actual Rows"),
            "shared_hit": node.get("Shared Hit Blocks"), "shared_read": node.get("Shared Read Blocks"),
            "temp_blocks": node.get("Temp Read Blocks", 0) + node.get("Temp Written Blocks", 0)}


def _buffers(explain):
    """查詢讀取的共享緩衝頁數（命中加讀取）。與計畫形狀無關，是判斷成本是否隨資料量成長最直接的依據。"""
    return (explain["shared_hit"] or 0) + (explain["shared_read"] or 0)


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
                registered += _register_all(registrar)
            seed_s = time.perf_counter() - t0
            # 佇列表也更新統計：正式環境的 autovacuum 會在大量入列、出列後把它視為空表，
            # 量測要涵蓋這個狀態下的計畫（空表若改走循序掃描，會讀到尚未回收的頁面）。
            with admin.begin() as db:
                for tbl in ("public.document_index_jobs", "index_auth_grant.accepted", "vector_index.grants", QUEUE):
                    db.exec_driver_sql(f"ANALYZE {tbl}")
            samples, _ = _time_scan(raw_engine)
            points.append({"completed": _completed(admin, ctx.tenant), "registered_this_step": registered,
                           "seed_seconds": round(seed_s, 1), "scan_ms": [round(s, 1) for s in samples],
                           "scan_ms_median": round(statistics.median(samples), 1), "explain": _explain(raw_engine)})
            if BACKLOG_PROBE:
                # 少量待登錄（平常運作的狀態）：大量歷史之上新增一小批，量取第一頁的耗時與計畫。
                _grow_to(admin, ctx, points[-1]["completed"] + BACKLOG_PROBE)
                with admin.begin() as db:
                    db.exec_driver_sql(f"ANALYZE {QUEUE}")
                probe, _ = _time_scan(raw_engine, expected_rows=min(50, BACKLOG_PROBE))
                points[-1]["backlog_probe"] = {
                    "queued": BACKLOG_PROBE, "scan_ms": [round(s, 1) for s in probe],
                    "scan_ms_median": round(statistics.median(probe), 1), "explain": _explain(raw_engine)}
                _register_all(registrar)
            print("W5_POINT " + json.dumps(points[-1]), flush=True)
    finally:
        reg_engine.dispose()
        raw_engine.dispose()

    # EXPLAIN 量的是整個函式呼叫：每次呼叫固定的角色閉包檢查（與資料量無關）加上掃描。
    # 以呼叫耗時對 completed 存量做線性回歸；斜率接近 0 才代表成本與存量無關。
    xs = [p["completed"] for p in points]
    ys = [p["explain"]["execution_ms"] for p in points]
    slope, intercept, correlation = _regression(xs, ys)
    threshold = int((TIMEOUT_MS - intercept) / slope) if slope > 0 else None
    result = {"points": points, "call_ms_per_1k_rows": round(slope * 1000, 3), "call_intercept_ms": round(intercept, 2),
              "estimated_rows_at_5s_timeout": threshold, "correlation": correlation}
    print("W5_BENCH " + json.dumps(result), flush=True)
    with open("/tmp/w5_bench.json", "w", encoding="utf-8") as fh:
        json.dump(result, fh)
    # 驗收：空掃描不得隨 completed 存量明顯增加。
    # 成長判定是「最後一個量級對第一個量級」，只有一個檢查點時下列比較恆為真，所以直接失敗。
    assert len(points) >= 2, "W5_BENCH_CHECKPOINTS 至少要兩個量級才能判定成本是否隨存量成長"
    first, last = points[0], points[-1]
    # 1) 呼叫耗時（含固定的閉包檢查，約 200～400 ms）：1.5 倍加 50 ms，容許快取與量測抖動。
    #    0024 在 10 倍存量時掃描成長約 14 倍（TEST_EVIDENCE 2026-12-08 W5），這個門檻足以分辨。
    assert last["explain"]["execution_ms"] <= first["explain"]["execution_ms"] * 1.5 + 50, (first, last)
    assert last["scan_ms_median"] <= first["scan_ms_median"] * 1.5 + 50, (first, last)
    # 2) 讀取的緩衝頁數不得隨存量成長：這項與計畫形狀、快取、機器負載都無關，是最直接的依據。
    assert _buffers(last["explain"]) <= _buffers(first["explain"]) * 1.5 + 200, (first, last)
    assert all(p["explain"]["temp_blocks"] == 0 for p in points), [p["explain"] for p in points]
    # 少量待登錄（平常運作）：成本只能隨待登錄量、不得隨歷史量成長，且在 Registrar 的 statement_timeout 之內。
    probes = [p["backlog_probe"] for p in points if "backlog_probe" in p]
    for probe in probes:
        assert max(probe["scan_ms"]) < TIMEOUT_MS, probe
        assert _buffers(probe["explain"]) <= _buffers(probes[0]["explain"]) * 1.5 + 2000, (probes[0], probe)
        assert probe["explain"]["execution_ms"] <= probes[0]["explain"]["execution_ms"] * 1.5 + 50, (probes[0], probe)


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
    expected = min(50, seed["rows"])

    def measure():
        """全庫第一頁、帶游標的下一頁、限定租戶的第一頁各量一次（對應函式的三個游標分支）。"""
        out = {}
        samples, rows = _time_scan(raw_engine, expected_rows=expected)
        cursor = (rows[-1][2], rows[-1][1])
        for name, kwargs in (("first_page", {}), ("next_page", {"after": cursor}),
                             ("tenant_first_page", {"tenant": seed["tenant"]})):
            if kwargs:
                samples, _ = _time_scan(raw_engine, expected_rows=expected, **kwargs)
            out[name] = {"ms": [round(x, 1) for x in samples], "ms_median": round(statistics.median(samples), 1),
                         "explain": _explain(raw_engine, **kwargs)}
        return out

    registrar, reg_engine, raw_engine = _registrar_login(admin, logins)
    try:
        # 兩種統計狀態分開量：升級剛完成時佇列可能還沒有統計資訊，autovacuum 之後才會補上。
        with admin.connect() as db:
            analyzed_before = db.scalar(text(
                "SELECT (last_analyze IS NOT NULL OR last_autoanalyze IS NOT NULL) FROM pg_stat_user_tables "
                "WHERE schemaname = 'vector_index' AND relname = 'initial_candidate_queue'"))
        measures = {"before_analyze": measure()}
        with admin.begin() as db:
            db.exec_driver_sql(f"ANALYZE {QUEUE}")
        measures["after_analyze"] = measure()
        # 消化一段之後再量：已登錄的列出列後，佇列索引前端會留下尚未回收的項目，取第一頁要先跳過它們。
        drained = 0
        while drained < BACKFILL_DRAIN:
            report = registrar.run_once()
            assert not report.early_backoff_triggered, report
            assert report.accepted + report.replayed > 0, report
            drained += report.accepted + report.replayed
        if drained:
            measures["after_draining"] = measure()
    finally:
        reg_engine.dispose()
        raw_engine.dispose()
    result = {"queued": queued, "queue_total_bytes": size, "seed_seconds": seed["seed_seconds"],
              "queue_analyzed_before_first_measure": analyzed_before, "drained": drained, **measures}
    print("W5_BACKFILL " + json.dumps(result), flush=True)
    # 取 50 筆的成本必須與佇列總量無關（取滿即停），以讀取頁數判定：每筆候選約 20～30 頁，
    # 加上閉包檢查的固定讀取量，不應超過 1 萬頁；並且每個樣本都必須在 Registrar 掃描交易的
    # statement_timeout 之內（超過就會被取消，回填後的存量永遠排不掉；中位數只留作紀錄）。
    # 統計資訊更新前後都要成立：W5-0028 的設計目標就是不依賴統計資訊
    # （0025 在 100 萬筆時，更新統計後反而從 1.2 秒變成 20 秒）。
    for state, branches in measures.items():
        for branch, measured in branches.items():
            assert max(measured["ms"]) < TIMEOUT_MS, (state, branch, measured)
            assert _buffers(measured["explain"]) <= 10000, (state, branch, measured)
            assert measured["explain"]["temp_blocks"] == 0, (state, branch, measured)


def test_w5_revoked_rows_at_queue_head_cost(admin, logins):  # noqa: F811
    """量測（不設通過門檻）：授權已失效的列連續堆在佇列前端時，走過它們要多久。

    這類列不會被回傳也不會出列，每次呼叫都要走過；超過 5 秒可走過的量時 Registrar 每次掃描都逾時。
    結果用來訂部署限制（docs/development/issues/W5-0025-LARGE-BACKLOG-TIMEOUT.md）。
    做法：同一租戶逐級建立待登錄工作，再更新該成員的 membership 使授權世代改變，讓已上傳、尚未登錄的
    工作全部失效（等同租戶管理員修改成員角色的效果）；限定租戶呼叫，函式必須走完全部失效列並回傳 0 筆。
    """
    if not REVOKED_ROWS:
        pytest.skip("需要 W5_REVOKED_ROWS（以逗號分隔的失效列筆數）")
    _, reg_engine, raw_engine = _registrar_login(admin, logins)
    ctx = _bench_tenant(admin)
    points = []
    try:
        for target in REVOKED_ROWS:
            _grow_to(admin, ctx, target)
            with admin.begin() as db:
                db.execute(text("UPDATE public.memberships SET role = role WHERE tenant_id = :t AND user_id = :u"),
                           {"t": ctx.tenant, "u": ctx.user})
                db.exec_driver_sql("ANALYZE")
            with admin.connect() as db:
                queued = db.scalar(text(f"SELECT count(*) FROM {QUEUE} WHERE tenant_id = :t"), {"t": ctx.tenant})
            assert queued == target
            samples, _ = _time_scan(raw_engine, expected_rows=0, tenant=ctx.tenant, repeats=5)
            explain = _explain(raw_engine, tenant=ctx.tenant)
            median = statistics.median(samples)
            points.append({"revoked_rows": target, "ms": [round(x, 1) for x in samples], "ms_median": round(median, 1),
                           "explain": explain, "us_per_row": round(median * 1000 / target, 1),
                           "pages_per_row": round(_buffers(explain) / target, 1)})
            print("W5_REVOKED_POINT " + json.dumps(points[-1]), flush=True)
    finally:
        reg_engine.dispose()
        raw_engine.dispose()
    # 以最大量級的每列耗時換算 5 秒內可走過的失效列數（含固定成本，偏保守）。
    last = points[-1]
    result = {"points": points, "rows_walkable_in_5s": int(TIMEOUT_MS * 1000 / last["us_per_row"])}
    print("W5_REVOKED " + json.dumps(result), flush=True)
    assert all(p["explain"]["temp_blocks"] == 0 for p in points), points
