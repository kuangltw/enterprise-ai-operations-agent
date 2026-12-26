"""W5-0025：Migration 0025 待登錄佇列的真實 PostgreSQL 整合測試。

只在一次性資料庫執行（由 scripts/testing/run_m2_05_postgres_isolated.py 啟動），以
RUN_M2_05_POSTGRES_TESTS=1 明確啟用；未啟用時整份跳過（跳過不代表通過）。

涵蓋設計 docs/development/W5-0025-DESIGN.md §5 的 1～4：
- Migration 事實（佇列表、觸發器、ACL、0024 索引已刪除）；
- 入列與出列行為（completed 入列、任何 kind 的 grant 出列）；
- 0024 階段既有存量經 0025 回填後可被列出；
- 與 0024 查詢逐筆等價（2x2 分支，含 rebuild-only 與授權失效的工作）；
- Registrar 與 agent_runtime 對佇列零權限。
效能（§5 第 5 項）在 test_m2_05_scan_bench_postgres.py。
"""

import json
import os
import re
import uuid
from pathlib import Path

import psycopg
import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from test_m2_05_candidates_postgres import (  # noqa: F401（admin、logins、tenant 為 pytest fixture）
    HYBRID_HASH, _accept, _add_job, _drop_tenant_login, _list, _new_tenant, _sqlstate, admin,
    derive_request_key, logins, tenant,
)

pytestmark = pytest.mark.skipif(
    os.getenv("RUN_M2_05_POSTGRES_TESTS") != "1",
    reason="需要一次性隔離 PostgreSQL；以 RUN_M2_05_POSTGRES_TESTS=1 明確啟用",
)

SQL_0024 = Path(__file__).resolve().parents[1] / "migrations/versions/0024_vector_initial_candidates.sql"
SEED_FILE_0024 = Path("/tmp/m2_05_seed_at_0024.json")
QUEUE = "vector_index.initial_candidate_queue"


def _queued(admin, job_ids):
    """回傳 job_ids 中目前在佇列裡的工作 ID 集合。"""
    with admin.connect() as db:
        rows = db.execute(text(f"SELECT source_parse_job_id FROM {QUEUE} WHERE source_parse_job_id = ANY(:ids)"),
                          {"ids": list(job_ids)}).scalars().all()
    return set(rows)


def _accept_rebuild(engine, ctx, job_id):
    """以正式契約建立 rebuild grant（不需要先有 initial grant）。"""
    with engine.begin() as db:
        return db.execute(text("SELECT * FROM vector_index.accept_rebuild(:t,:a,:s,:j,:m,:k)"),
                          {"t": ctx.tenant, "a": ctx.user, "s": ctx.session, "j": job_id,
                           "m": HYBRID_HASH, "k": uuid.uuid4()}).one()


# ---------------------------------------------------------------- 0024 階段播種與升級

def test_seed_at_0024_creates_registered_and_unregistered_sources(admin, logins):
    """僅在 M2_05_PHASE=seed0024（資料庫停在 0024）執行：建立升級前的存量。"""
    if os.getenv("M2_05_PHASE") != "seed0024":
        pytest.skip("僅由隔離腳本在 0024 階段以 M2_05_PHASE=seed0024 執行")
    with admin.connect() as db:
        assert db.scalar(text("SELECT version_num FROM alembic_version")) == "0024_vector_initial_candidates"
        assert db.scalar(text(f"SELECT to_regclass('{QUEUE}')")) is None
    ctx = _new_tenant(admin)
    unregistered = _add_job(admin, ctx, "completed")
    registered = _add_job(admin, ctx, "completed")
    pending = _add_job(admin, ctx, "pending")
    _, engine = logins.registrar()
    assert _accept(engine, ctx.tenant, registered,
                   derive_request_key(ctx.tenant, registered, HYBRID_HASH))[2] == "accepted"
    SEED_FILE_0024.write_text(json.dumps({
        "tenant": str(ctx.tenant), "unregistered": str(unregistered), "registered": str(registered),
        "pending": str(pending)}), encoding="utf-8")
    ctx.runtime.dispose()


def test_upgrade_backfills_only_unregistered_completed_jobs(admin, logins):
    assert SEED_FILE_0024.exists(), "缺少 0024 階段種子；請以 run_m2_05_postgres_isolated.py 執行"
    seed = {k: uuid.UUID(v) for k, v in json.loads(SEED_FILE_0024.read_text(encoding="utf-8")).items()}
    assert _queued(admin, [seed["unregistered"], seed["registered"], seed["pending"]]) == {seed["unregistered"]}
    _, engine = logins.registrar()
    assert [row[1] for row in _list(engine, tenant_id=seed["tenant"])] == [seed["unregistered"]]


# ---------------------------------------------------------------- Migration 事實

def test_queue_objects_from_0025_are_locked_down_at_head(admin):
    with admin.connect() as db:
        assert db.scalar(text("SELECT version_num FROM alembic_version")) == "0028_vector_candidate_queue_scan"
        table = db.execute(text(f"""SELECT c.oid, c.relowner::regrole::text AS owner FROM pg_class c
            WHERE c.oid = to_regclass('{QUEUE}')""")).mappings().one()
        assert table["owner"] == "agent_vector_owner"
        # 表 ACL 只允許擁有者；PUBLIC、agent_runtime 不得有任何權限。
        foreign = db.scalar(text("""SELECT count(*) FROM pg_class c
            CROSS JOIN LATERAL aclexplode(COALESCE(c.relacl, acldefault('r', c.relowner))) a
            WHERE c.oid = :oid AND a.grantee <> c.relowner"""), {"oid": table["oid"]})
        assert foreign == 0
        for role in ("public", "agent_runtime", "agent_vector_worker"):
            assert not db.scalar(text("SELECT has_table_privilege(:r, :o, 'SELECT,INSERT,UPDATE,DELETE')"),
                                 {"r": role, "o": table["oid"]})
        indexes = set(db.execute(text("""SELECT array_to_string(array_agg(a.attname ORDER BY k.ord), ',')
            FROM pg_index i CROSS JOIN LATERAL unnest(i.indkey) WITH ORDINALITY AS k(attnum, ord)
            JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = k.attnum
            WHERE i.indrelid = :oid GROUP BY i.indexrelid"""), {"oid": table["oid"]}).scalars())
        assert indexes == {"tenant_id,source_parse_job_id", "parse_created_at,source_parse_job_id",
                           "tenant_id,parse_created_at,source_parse_job_id"}
        # 0024 兩個局部索引已刪除；grants 上的索引保留給防禦性 NOT EXISTS 與出列觸發器使用。
        assert db.scalar(text("SELECT to_regclass('public.idx_document_index_jobs_completed_created')")) is None
        assert db.scalar(text("SELECT to_regclass('public.idx_document_index_jobs_tenant_completed_created')")) is None
        assert db.scalar(text("SELECT to_regclass('vector_index.idx_vector_grants_tenant_source_job')")) is not None


def test_queue_triggers_are_always_enabled_with_locked_down_functions(admin):
    with admin.connect() as db:
        rows = db.execute(text("""SELECT t.tgrelid::regclass::text AS rel, t.tgenabled, p.proowner::regrole::text AS owner,
                p.prosecdef, p.proconfig, p.oid AS fn
            FROM pg_trigger t JOIN pg_proc p ON p.oid = t.tgfoid
            WHERE NOT t.tgisinternal AND p.proname IN ('enqueue_initial_candidate', 'dequeue_initial_candidate')
            ORDER BY rel""")).mappings().all()
        assert [(r["rel"], r["tgenabled"]) for r in rows] == [
            ("document_index_jobs", "A"), ("vector_index.grants", "A")]
        for row in rows:
            assert (row["owner"], row["prosecdef"]) == ("agent_vector_owner", True)
            assert row["proconfig"] == ["search_path=pg_catalog, pg_temp"]
            for role in ("public", "agent_runtime"):
                assert not db.scalar(text("SELECT has_function_privilege(:r, :o, 'EXECUTE')"),
                                     {"r": role, "o": row["fn"]})


SQL_0025 = SQL_0024.with_name("0025_vector_candidate_queue.sql")


def test_reapplying_0025_is_rejected_by_anti_reapply_guard(admin):
    """在回滾交易內重套 0025 必須被防重套擋下，而不是被誤報為「0024 尚未套用」。"""
    with admin.connect() as db:
        tx = db.begin()
        try:
            with pytest.raises(psycopg.Error) as exc:
                db.connection.driver_connection.execute(SQL_0025.read_text(encoding="utf-8"))
            assert "0025 防重套" in str(exc.value), str(exc.value)
        finally:
            tx.rollback()


def test_0025_downgrade_is_forbidden():
    import importlib.util
    spec = importlib.util.spec_from_file_location("m0025", SQL_0025.with_suffix(".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert (module.revision, module.down_revision) == (
        "0025_vector_candidate_queue", "0024_vector_initial_candidates")
    captured = []
    module.op.execute = captured.append  # 不連線；只確認降版 SQL 會拋例外
    module.downgrade()
    assert "RAISE EXCEPTION" in captured[0]


# ---------------------------------------------------------------- 入列與出列

def test_completion_enqueues_and_initial_grant_dequeues(admin, logins, tenant):
    _, engine = logins.registrar()
    pending = _add_job(admin, tenant, "pending")
    processing = _add_job(admin, tenant, "processing")
    completed = _add_job(admin, tenant, "completed")
    assert _queued(admin, [pending, processing, completed]) == {completed}
    _accept(engine, tenant.tenant, completed, derive_request_key(tenant.tenant, completed, HYBRID_HASH))
    assert _queued(admin, [completed]) == set()


def test_rebuild_grant_also_dequeues(admin, logins, tenant):
    """出列不限 kind：與 0024 的 NOT EXISTS grants 一致，只有 rebuild grant 的工作不得永遠留在佇列。"""
    _, engine = logins.registrar()
    job_id = _add_job(admin, tenant, "completed")
    assert _queued(admin, [job_id]) == {job_id}
    _accept_rebuild(engine, tenant, job_id)
    assert _queued(admin, [job_id]) == set()
    assert _list(engine, tenant_id=tenant.tenant) == []


def test_non_status_update_on_completed_job_does_not_requeue(admin, tenant):
    job_id = _add_job(admin, tenant, "completed")
    with admin.begin() as db:
        db.execute(text("DELETE FROM vector_index.initial_candidate_queue WHERE source_parse_job_id = :j"),
                   {"j": job_id})
        db.execute(text("UPDATE public.document_index_jobs SET lease_expires_at = lease_expires_at "
                        "+ interval '1 minute' WHERE id = :j"), {"j": job_id})
    try:
        # 觸發條件只看 status 由非 completed 變成 completed；其他欄位更新不得重新入列。
        assert _queued(admin, [job_id]) == set()
    finally:
        # 補回刻意刪除的佇列列，避免全庫稽核把本測試製造的缺口當成漏入列。
        with admin.begin() as db:
            db.execute(text(f"INSERT INTO {QUEUE} SELECT tenant_id, id, created_at FROM public.document_index_jobs "
                            "WHERE id = :j"), {"j": job_id})


# ---------------------------------------------------------------- 與 0024 逐筆等價

def _reference_queries():
    """從 0024 SQL 取出 2x2 分支的原始查詢，作為等價性的參考實作（依 0024 的分支順序）。"""
    bodies = re.findall(r"RETURN QUERY\n(.*?)LIMIT p_limit;", SQL_0024.read_text(encoding="utf-8"), re.S)
    assert len(bodies) == 4
    names = {"p_tenant_id": ":t", "p_after_created_at": ":a", "p_after_job_id": ":j"}
    out = []
    for body in bodies:
        for name, bind in names.items():
            body = re.sub(rf"\b{name}\b", bind, body)
        out.append(text(body + "LIMIT :l"))
    return out


def _reference(admin, branch, **params):
    with admin.connect() as db:
        return db.execute(_reference_queries()[branch], params).all()


def _disable_user(admin, ctx):
    """停用使用者會遞增授權 epoch，讓該使用者的工作永久不合格（0024 與 0025 都不得列出）。"""
    with admin.begin() as db:
        db.execute(text("UPDATE public.users SET status = 'disabled' WHERE id = :u"), {"u": ctx.user})


def test_queue_results_match_0024_reference_on_all_four_branches(admin, logins, tenant):
    _, engine = logins.registrar()
    other = _new_tenant(admin)
    try:
        plain = [_add_job(admin, tenant, "completed") for _ in range(3)]
        initial = _add_job(admin, tenant, "completed")
        rebuild_only = _add_job(admin, tenant, "completed")
        _accept(engine, tenant.tenant, initial, derive_request_key(tenant.tenant, initial, HYBRID_HASH))
        _accept_rebuild(engine, tenant, rebuild_only)
        revoked = _add_job(admin, other, "completed")
        _disable_user(admin, other)

        pick = lambda rows: [tuple(r) for r in rows if r[0] in (tenant.tenant, other.tenant)]  # noqa: E731
        first = _list(engine, limit=200, tenant_id=tenant.tenant)
        assert {r[1] for r in first} == set(plain)
        cursor = {"a": first[0][2], "j": first[0][1]}

        cases = [
            (0, {}, {"t": None, "a": None, "j": None}),
            (1, {"after": cursor["a"], "after_job": cursor["j"]}, {"t": None, **cursor}),
            (2, {"tenant_id": tenant.tenant}, {"t": tenant.tenant, "a": None, "j": None}),
            (3, {"tenant_id": tenant.tenant, "after": cursor["a"], "after_job": cursor["j"]},
             {"t": tenant.tenant, **cursor}),
        ]
        # 每個分支都必須實際回傳本測試的合格工作，避免兩邊都被 LIMIT 截成空清單而「相等」。
        must_include = {0: set(plain), 1: set(plain) - {cursor["j"]}, 2: set(plain), 3: set(plain) - {cursor["j"]}}
        for branch, call, ref in cases:
            got = pick(_list(engine, limit=200, **call))
            expected = pick(_reference(admin, branch, l=200, **ref))
            assert got == expected, (branch, got, expected)
            assert must_include[branch] <= {r[1] for r in got}, (branch, got)
        listed = {r[1] for r in _list(engine, limit=200)}
        assert {initial, rebuild_only, revoked}.isdisjoint(listed)
    finally:
        _drop_tenant_login(admin, other)


# ---------------------------------------------------------------- 授權

@pytest.mark.parametrize("sql", [
    f"SELECT 1 FROM {QUEUE} LIMIT 1",
    f"INSERT INTO {QUEUE} VALUES (gen_random_uuid(), gen_random_uuid(), clock_timestamp())",
    f"DELETE FROM {QUEUE}",
], ids=["select", "insert", "delete"])
def test_registrar_has_no_direct_queue_privilege(logins, sql):
    _, engine = logins.registrar()
    with engine.connect() as db:
        with pytest.raises(DBAPIError) as exc:
            db.exec_driver_sql(sql)
        assert _sqlstate(exc) == "42501"
        db.rollback()


def test_no_completed_unregistered_job_is_missing_from_queue(admin):
    """唯讀稽核：completed、有入隊授權快照、無任何 grant，卻不在佇列的工作必須為 0（漏入列即永不登錄）。

    限定有 index_auth_grant.accepted 快照的工作：沒有快照的 completed（測試以超級使用者直接 INSERT 的
    orphan 夾具）0024 本來就不會列出，也不經產線完成路徑，不屬於候選。
    """
    with admin.connect() as db:
        missing = db.scalars(text(f"""SELECT dij.id FROM public.document_index_jobs dij
            WHERE dij.status = 'completed' AND dij.completion_hash IS NOT NULL
              AND EXISTS (SELECT 1 FROM index_auth_grant.accepted ag
                          WHERE (ag.tenant_id, ag.job_id) = (dij.tenant_id, dij.id))
              AND NOT EXISTS (SELECT 1 FROM vector_index.grants vg
                              WHERE vg.tenant_id = dij.tenant_id AND vg.source_parse_job_id = dij.id)
              AND NOT EXISTS (SELECT 1 FROM {QUEUE} q
                              WHERE q.tenant_id = dij.tenant_id AND q.source_parse_job_id = dij.id)""")).all()
    assert missing == [], missing
