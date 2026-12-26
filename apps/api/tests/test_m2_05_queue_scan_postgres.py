"""W5-0028：候選查詢改為沿佇列逐筆驗權（Migration 0028）的真實 PostgreSQL 整合測試。

只在一次性資料庫執行（由 scripts/testing/run_m2_05_postgres_isolated.py 啟動），以
RUN_M2_05_POSTGRES_TESTS=1 明確啟用；未啟用時整份跳過（跳過不代表通過）。

涵蓋設計 docs/development/W5-0028-DESIGN.md §5：
- Migration 事實：函式仍只有一個、擁有者／安全屬性／授權白名單不變、本體已換成游標版；
- 取第一頁的成本不隨佇列大小成長（0025 的單一語句會把整個佇列走一遍，待登錄 100 萬筆時逾時）；
- 授權已失效的列堆在佇列前端時，後方合法的工作仍會被回傳，而且分頁游標照常推進。
回傳集合與 0024 參考查詢逐筆等價的檢查沿用 test_m2_05_queue_postgres.py，不在此重複。
"""

import importlib.util
import os
import re
from pathlib import Path

import psycopg
import pytest
from sqlalchemy import text

from test_m2_05_candidates_postgres import (  # noqa: F401（admin、logins、tenant 為 pytest fixture）
    HYBRID_HASH, _add_job, _list, admin, logins, tenant,
)
from test_m2_05_scan_bench_postgres import _bench_tenant, _grow_to

pytestmark = pytest.mark.skipif(
    os.getenv("RUN_M2_05_POSTGRES_TESTS") != "1" or os.getenv("M2_05_PHASE") != "main",
    reason="W5-0028：需要 RUN_M2_05_POSTGRES_TESTS=1 與隔離的 head 資料庫",
)

HEAD = "0028_vector_candidate_queue_scan"
SQL_0028 = Path(__file__).resolve().parents[1] / "migrations" / "versions" / f"{HEAD}.sql"
SIGNATURE = "vector_index.list_initial_candidates(text,integer,uuid,timestamptz,uuid)"


# ---------------------------------------------------------------- Migration 事實

def test_head_is_0028_and_function_facts_are_unchanged(admin):
    with admin.connect() as db:
        assert db.scalar(text("SELECT version_num FROM alembic_version")) == HEAD
        proc = db.execute(text("""SELECT p.oid, p.proowner::regrole::text AS owner, p.prosecdef, p.proconfig,
                p.provolatile, p.prosrc,
                (SELECT count(*) FROM pg_proc q JOIN pg_namespace n ON n.oid = q.pronamespace
                 WHERE n.nspname = 'vector_index' AND q.proname = 'list_initial_candidates') AS overloads
            FROM pg_proc p WHERE p.oid = to_regprocedure(:s)"""), {"s": SIGNATURE}).mappings().one()
        assert (proc["owner"], proc["prosecdef"], proc["overloads"]) == ("agent_vector_owner", True, 1)
        assert proc["proconfig"] == ["search_path=pg_catalog, pg_temp"]
        # 本體是游標版：不再有把整個佇列與授權表一次 JOIN 的 RETURN QUERY，也沒有動態 SQL。
        assert "RETURN QUERY" not in proc["prosrc"]
        assert not re.search(r"(^|\s)EXECUTE\s+(format|'|\w+\s*\|\|)", proc["prosrc"], re.I)
        assert "RETURN NEXT" in proc["prosrc"]
        # 必須用 OPEN／FETCH：plpgsql 只對 OPEN 的游標以「快速取得前段資料」規劃；
        # 改成 FOR … IN SELECT 會以取完整個佇列來規劃，可能退化成先排序整個佇列。
        assert proc["prosrc"].count("OPEN ") == 4 and "FETCH " in proc["prosrc"]
        assert not re.search(r"\bFOR\s+\w+\s+IN\s+SELECT", proc["prosrc"], re.I)
        assert "p_after_created_at IS NULL OR" not in proc["prosrc"]
        assert "p_tenant_id IS NULL OR" not in proc["prosrc"]
        # VOLATILE：逐列檢查要用較新的快照，函式內的 SET LOCAL 也只在 VOLATILE 下可用。
        assert proc["provolatile"] == "v"
        # 授權白名單：擁有者以外只有 agent_runtime 可執行。
        grantees = set(db.execute(text("""SELECT a.grantee::regrole::text FROM pg_proc p
            CROSS JOIN LATERAL aclexplode(COALESCE(p.proacl, acldefault('f', p.proowner))) a
            WHERE p.oid = :o AND a.privilege_type = 'EXECUTE'"""), {"o": proc["oid"]}).scalars())
        assert grantees == {"agent_vector_owner", "agent_runtime"}
        for role in ("public", "agent_vector_worker"):
            assert not db.scalar(text("SELECT has_function_privilege(:r, :o, 'EXECUTE')"),
                                 {"r": role, "o": proc["oid"]})


def test_reapplying_0028_is_rejected_by_anti_reapply_guard(admin):
    with admin.connect() as db:
        tx = db.begin()
        try:
            with pytest.raises(psycopg.Error) as exc:
                db.connection.driver_connection.execute(SQL_0028.read_text(encoding="utf-8"))
            assert "0028 防重套" in str(exc.value), str(exc.value)
        finally:
            tx.rollback()


def test_0028_refuses_to_replace_a_body_that_is_not_the_0025_version(admin):
    """函式本體若已被之後的 Migration 改寫（不是 0025 的版本），重跑 0028 不得把它蓋回去。

    在回滾的交易內把本體換成不含 0025 與 0028 特徵的內容，模擬版本表被誤操作後重跑的情況。
    """
    with admin.connect() as db:
        tx = db.begin()
        try:
            definition = db.scalar(text("SELECT pg_get_functiondef(to_regprocedure(:s))"), {"s": SIGNATURE})
            head, sep, _ = definition.partition("AS $function$")
            assert sep
            db.connection.driver_connection.execute(head + "AS $function$ BEGIN RETURN; END $function$")
            with pytest.raises(psycopg.Error) as exc:
                db.connection.driver_connection.execute(SQL_0028.read_text(encoding="utf-8"))
            assert "不是 0025 版本" in str(exc.value), str(exc.value)
        finally:
            tx.rollback()


def test_0028_downgrade_is_forbidden():
    spec = importlib.util.spec_from_file_location("m0028", SQL_0028.with_suffix(".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert (module.revision, module.down_revision) == (HEAD, "0027_agent_worker_privilege")
    captured = []
    module.op.execute = captured.append  # 不連線；只確認降版 SQL 會拋例外
    module.downgrade()
    assert "RAISE EXCEPTION" in captured[0]


# ---------------------------------------------------------------- 成本不隨佇列大小成長

def _first_page_cost(engine, tenant_id):
    """以 Registrar 登入對函式呼叫本身做 EXPLAIN (ANALYZE, BUFFERS)。

    Function Scan 節點的緩衝頁數包含函式內所有語句讀取的頁數（閉包檢查的系統目錄查詢也在內，
    那一部分與佇列大小無關），所以可以直接比較不同佇列大小下的讀取量；與計畫形狀、機器負載無關。
    """
    call = ("SELECT * FROM vector_index.list_initial_candidates("
            "CAST(:m AS text), 50, CAST(:t AS uuid))")
    params = {"m": HYBRID_HASH, "t": tenant_id}
    with engine.connect() as db:
        try:
            # 先在同一連線呼叫一次：新連線第一次呼叫會讀系統目錄來填快取，那些頁數與佇列無關。
            db.execute(text(call), params).all()
            db.rollback()
            plan = db.execute(text("EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + call), params).scalar()
        finally:
            db.rollback()
    node = plan[0]["Plan"]
    # 暫存檔讀寫必須為 0：游標若退化成排序整個佇列，排序可能落到暫存檔而不計入 shared 頁數。
    assert node.get("Temp Read Blocks", 0) == 0 and node.get("Temp Written Blocks", 0) == 0, node
    return node.get("Shared Hit Blocks", 0) + node.get("Shared Read Blocks", 0), node["Actual Rows"]


def test_first_page_cost_does_not_grow_with_queue_size(admin, logins):
    """待登錄量變成五倍，取第一頁（50 筆）讀取的頁數不得跟著成長。

    限定租戶呼叫，避免同一個資料庫中其他測試留下的佇列列影響比較。
    本測試擋的是「逐列成本」與「取滿即停」。游標退化成先排序整個佇列在這個資料量下看不出來
    （幾千筆的排序只讀幾十頁），那一項由函式本體形狀的檢查（必須 OPEN／FETCH）與百萬筆壓力量測把關。
    """
    _, engine = logins.registrar()
    ctx = _bench_tenant(admin)
    costs = {}
    for queued in (400, 2000):
        _grow_to(admin, ctx, queued)
        with admin.begin() as db:
            db.exec_driver_sql("ANALYZE")  # 統計資訊為最新時也必須成立；過時的情況由壓力量測涵蓋
        costs[queued], rows = _first_page_cost(engine, ctx.tenant)
        assert rows == 50
    assert costs[2000] <= costs[400] * 1.5 + 300, costs
    # 每筆候選約 20～30 頁的唯一鍵查找，加上閉包檢查的固定讀取量；遠低於走遍 2,000 筆佇列的量。
    assert costs[2000] <= 6000, costs


# ---------------------------------------------------------------- 失效列不阻擋後方工作

def test_many_revoked_rows_at_queue_head_do_not_hide_later_valid_jobs(admin, logins, tenant):
    """佇列前端有超過一頁的失效列時，第一頁仍回傳後方合法的工作，游標分頁可接續取完。

    若實作對走訪列數設上限而提早結束，回傳會少於一頁，Registrar 會把它當成掃描結束，
    後方的合法工作就永遠不會被登錄。
    """
    _, engine = logins.registrar()
    revoked = [_add_job(admin, tenant, "completed") for _ in range(7)]
    with admin.begin() as db:
        # 以刪除文件讓這 7 筆不再符合授權條件；工作本身仍是 completed、沒有 grant，所以留在佇列。
        db.execute(text("""UPDATE public.documents SET status = 'deleted' WHERE tenant_id = :t AND id IN (
            SELECT document_id FROM index_auth_grant.accepted WHERE job_id = ANY(:jobs))"""),
                   {"t": tenant.tenant, "jobs": revoked})
    created = [_add_job(admin, tenant, "completed") for _ in range(5)]
    # 期望順序取自資料庫的 (created_at, id)，不假設建立順序：測試環境的系統時鐘可能倒退。
    with admin.connect() as db:
        valid = list(db.execute(text("SELECT id FROM public.document_index_jobs WHERE id = ANY(:jobs) "
                                     "ORDER BY created_at, id"), {"jobs": created}).scalars())
    first = _list(engine, tenant_id=tenant.tenant, limit=3)
    assert [row[1] for row in first] == valid[:3]
    second = _list(engine, tenant_id=tenant.tenant, limit=3, after=first[-1][2], after_job=first[-1][1])
    assert [row[1] for row in second] == valid[3:]
    # 失效列仍留在佇列中（佇列只是提示，不因授權失效而出列）。
    with admin.connect() as db:
        assert db.scalar(text("SELECT count(*) FROM vector_index.initial_candidate_queue "
                              "WHERE tenant_id = :t AND source_parse_job_id = ANY(:jobs)"),
                         {"t": tenant.tenant, "jobs": revoked}) == 7


def test_call_leaves_no_open_cursor_in_the_callers_transaction(admin, logins, tenant):
    """函式內的游標走訪的是未經驗權的佇列列；呼叫結束後不得留在呼叫者的交易裡可被 FETCH。

    取滿一頁提早結束、佇列走完兩種路徑都要檢查。
    """
    _, engine = logins.registrar()
    for _ in range(3):
        _add_job(admin, tenant, "completed")
    call = text("SELECT * FROM vector_index.list_initial_candidates(CAST(:m AS text), :l, CAST(:t AS uuid))")
    with engine.connect() as db:
        try:
            for limit, expected in ((2, 2), (50, 3)):
                rows = db.execute(call, {"m": HYBRID_HASH, "l": limit, "t": tenant.tenant}).all()
                assert len(rows) == expected
                assert db.execute(text("SELECT name FROM pg_cursors")).all() == []
        finally:
            db.rollback()


def test_missing_close_would_leave_a_cursor_the_caller_can_see(admin, logins, tenant):
    """反向驗證上一個測試抓得到問題：把函式的 CLOSE 拿掉，呼叫後 pg_cursors 就會多出一個游標。

    在回滾的交易內替換函式並切換成 Registrar 身分呼叫，不影響其他測試；用來證明「無條件 CLOSE」
    是必要的，而且 pg_cursors 檢查不是恆為空。
    """
    name, _ = logins.registrar()
    _add_job(admin, tenant, "completed")
    with admin.connect() as db:
        tx = db.begin()
        try:
            definition = db.scalar(text("SELECT pg_get_functiondef(to_regprocedure(:s))"), {"s": SIGNATURE})
            assert definition.count("CLOSE v_cur;") == 1
            db.connection.driver_connection.execute(definition.replace("CLOSE v_cur;", "NULL;"))
            db.exec_driver_sql(f'SET LOCAL SESSION AUTHORIZATION "{name}"')
            rows = db.execute(text(
                "SELECT * FROM vector_index.list_initial_candidates(CAST(:m AS text), 50, CAST(:t AS uuid))"),
                {"m": HYBRID_HASH, "t": tenant.tenant}).all()
            assert len(rows) == 1
            assert db.scalar(text("SELECT count(*) FROM pg_cursors")) == 1
        finally:
            tx.rollback()


# ---------------------------------------------------------------- 部署查核 SQL

def invalid_rows_sql(function_body: str) -> str:
    """由函式本體產生「佇列中授權已失效的列數（依租戶）」的查核 SQL。

    做法是把逐列授權檢查原文的 v_q 換成佇列別名 q，再取反。部署說明（GETTING_STARTED）
    刊載的查核 SQL 就是這個函式對 0028 本體的輸出；之後的 Migration 若改了授權條件，
    必須用同樣方式重新產生文件中的 SQL。
    """
    match = re.search(r"IF EXISTS \(\s*(SELECT 1\s+FROM public\.document_index_jobs dij.*?)\n\s*\) THEN",
                      function_body, re.S)
    assert match, "找不到逐列授權檢查"
    check = match.group(1).replace("v_q.", "q.")
    return ("SELECT q.tenant_id, count(*) AS invalid_rows\nFROM vector_index.initial_candidate_queue q\n"
            f"WHERE NOT EXISTS (\n      {check}\n)\nGROUP BY q.tenant_id ORDER BY invalid_rows DESC")


def test_deployment_check_sql_counts_exactly_the_rows_the_function_skips(admin, logins, tenant):
    """部署說明的查核 SQL 算出的失效列數，等於函式實際略過的列數。"""
    _, engine = logins.registrar()
    revoked = [_add_job(admin, tenant, "completed") for _ in range(3)]
    with admin.begin() as db:
        db.execute(text("""UPDATE public.documents SET status = 'deleted' WHERE tenant_id = :t AND id IN (
            SELECT document_id FROM index_auth_grant.accepted WHERE job_id = ANY(:jobs))"""),
                   {"t": tenant.tenant, "jobs": revoked})
    valid = [_add_job(admin, tenant, "completed") for _ in range(2)]
    with admin.connect() as db:
        sql = invalid_rows_sql(db.scalar(text("SELECT prosrc FROM pg_proc WHERE oid = to_regprocedure(:s)"),
                                         {"s": SIGNATURE}))
        counts = {str(row[0]): row[1] for row in db.exec_driver_sql(sql)}
    assert counts.get(str(tenant.tenant)) == 3
    assert sorted(row[1] for row in _list(engine, tenant_id=tenant.tenant, limit=50)) == sorted(valid)
