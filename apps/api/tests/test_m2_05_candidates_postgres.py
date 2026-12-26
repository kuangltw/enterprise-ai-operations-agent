"""M2-05-1：Migration 0024 與 vector_index.list_initial_candidates 的真實 PostgreSQL 整合測試。

只在一次性資料庫執行（由 scripts/testing/run_m2_05_postgres_isolated.py 啟動），以
RUN_M2_05_POSTGRES_TESTS=1 明確啟用；未啟用時整份跳過（跳過不代表通過）。

涵蓋設計 §8 的 P1（0024 升級）、P2（基礎角色閉包）與 P3（候選過濾）。完整角色矩陣、
hybrid_v1 切換、五維撤權、跨租戶與並行屬 M2-05-2，不在本檔。

資料夾具刻意直接寫入並提交（需要多個連線與真實 Registrar 登入），因此每個測試都建立
自己的租戶，並以 p_tenant_id 限定查詢範圍，避免被其他測試的存量資料干擾。
"""

import json
import os
import secrets
import uuid
from pathlib import Path
from types import SimpleNamespace

import psycopg
import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.pool import NullPool
from test_index_auth_consume_postgres import _create_accepted_job, _create_service_login

pytestmark = pytest.mark.skipif(
    os.getenv("RUN_M2_05_POSTGRES_TESTS") != "1",
    reason="需要一次性隔離 PostgreSQL；以 RUN_M2_05_POSTGRES_TESTS=1 明確啟用",
)

# 0023 登錄的唯一 active hybrid_v1 模型（BGE-M3）。
HYBRID_HASH = "8907de79dd1c0c60e7593f3cd6b628f43cd4318ffe535136f89a81d34096725d"
REQUEST_NAMESPACE = uuid.UUID("a310cf47-4819-5694-b2b2-463679304d38")
SQL_0024 = Path(__file__).resolve().parents[1] / "migrations/versions/0024_vector_initial_candidates.sql"
SEED_FILE = Path("/tmp/m2_05_seed_at_0023.json")
CALL = text("SELECT * FROM vector_index.list_initial_candidates("
            "CAST(:m AS text), CAST(:l AS integer), CAST(:t AS uuid), "
            "CAST(:a AS timestamptz), CAST(:j AS uuid))")


def derive_request_key(tenant_id, source_job_id, model_hash):
    """與設計 §3 相同的決定性 UUIDv5；Registrar 實作完成後以其固定測試向量互相印證。"""
    payload = f"v1|initial|{str(tenant_id).lower()}|{str(source_job_id).lower()}|{model_hash}"
    return uuid.uuid5(REQUEST_NAMESPACE, payload)


def test_request_key_matches_design_fixed_vector():
    key = derive_request_key("11111111-1111-1111-1111-111111111111",
                             "22222222-2222-2222-2222-222222222222", HYBRID_HASH)
    assert str(key) == "b77a5946-610a-577b-beff-e1a74fb9bdc0"


# ---------------------------------------------------------------- 夾具與輔助函式

def _admin():
    """超級使用者引擎；NullPool 確保不留閒置連線（重套 0024 的 Preflight 要求無其他連線）。"""
    engine = create_engine(os.environ["DATABASE_URL"], poolclass=NullPool)
    assert engine.url.host == "db" and engine.url.database == "registry_head"
    return engine


@pytest.fixture
def admin():
    engine = _admin()
    yield engine
    engine.dispose()


def _new_tenant(admin):
    """建立租戶、使用者、staff 成員與工作階段，並備妥可呼叫 upload_recovery 的 runtime 登入。"""
    ctx = SimpleNamespace(tenant=uuid.uuid4(), user=uuid.uuid4(), session=uuid.uuid4())
    login, password = "m205_rt_" + secrets.token_hex(5), secrets.token_hex(24)
    with admin.begin() as db:
        db.execute(text("INSERT INTO tenants(id,name) VALUES (:t,'synthetic')"), {"t": ctx.tenant})
        db.execute(text("INSERT INTO users(id,email,password_hash) VALUES (:u,:e,'synthetic')"),
                   {"u": ctx.user, "e": f"{ctx.user}@example.invalid"})
        db.execute(text("INSERT INTO memberships(tenant_id,user_id,role) VALUES (:t,:u,'staff')"),
                   {"t": ctx.tenant, "u": ctx.user})
        db.execute(text("INSERT INTO sessions(id,user_id,expires_at) "
                        "VALUES (:s,:u,clock_timestamp()+interval '1 hour')"),
                   {"s": ctx.session, "u": ctx.user})
        db.exec_driver_sql(f"CREATE ROLE {login} LOGIN PASSWORD '{password}' IN ROLE agent_runtime")
        _, _, ctx.binding = _create_service_login(db, ctx.tenant, "index_broker")
    ctx.runtime_login = login
    ctx.runtime = create_engine(admin.url.set(username=login, password=password), poolclass=NullPool)
    return ctx


def _drop_tenant_login(admin, ctx):
    ctx.runtime.dispose()
    with admin.begin() as db:
        db.exec_driver_sql(f"DROP OWNED BY {ctx.runtime_login}")
        db.exec_driver_sql(f"DROP ROLE {ctx.runtime_login}")


_UPDATE_BY_STATE = {
    "processing": "status='processing', lease_token=:tok, lease_generation=:gen, lease_binding_id=:b, "
                  "lease_expires_at=clock_timestamp()+interval '1 hour'",
    "completed": "status='completed', lease_token=:tok, lease_generation=:gen, lease_binding_id=:b, "
                 "lease_expires_at=clock_timestamp()+interval '1 hour', completion_hash=:digest",
    "failed": "status='failed'",
}


def _add_job(admin, ctx, state="completed"):
    """經正式 upload 契約建立 pending 工作與入隊授權快照，再以超級使用者推進到指定狀態。"""
    p = {"tenant": ctx.tenant, "user": ctx.user, "session": ctx.session, "request": uuid.uuid4()}
    job = _create_accepted_job(admin, ctx.runtime, p)
    if state != "pending":
        with admin.begin() as db:
            db.execute(text(f"UPDATE public.document_index_jobs SET {_UPDATE_BY_STATE[state]} WHERE id=:job"),
                       {"tok": uuid.uuid4(), "gen": uuid.uuid4(), "b": ctx.binding, "digest": "a" * 64,
                        "job": job["job_id"]})
    return job["job_id"]


def _add_orphan_completed_job(admin, ctx):
    """模擬 0014 之前、沒有入隊授權快照的 completed 解析工作：只 claim 不 finish，再直接寫入工作列。"""
    with ctx.runtime.begin() as db:
        row = db.execute(
            text("SELECT * FROM upload_recovery.claim(:t,:u,:s,:r,'synthetic',:d,12,NULL)"),
            {"t": ctx.tenant, "u": ctx.user, "s": ctx.session, "r": uuid.uuid4(), "d": "b" * 64},
        ).mappings().one()
    job_id = uuid.uuid4()
    with admin.begin() as db:
        db.execute(text("""INSERT INTO public.document_index_jobs
            (id, tenant_id, document_version_id, status, lease_token, lease_generation, lease_binding_id,
             lease_expires_at, completion_hash)
            VALUES (:id,:t,:v,'completed',:tok,:gen,:b,clock_timestamp()+interval '1 hour',:digest)"""),
                   {"id": job_id, "t": ctx.tenant, "v": row["version_id"], "tok": uuid.uuid4(),
                    "gen": uuid.uuid4(), "b": ctx.binding, "digest": "c" * 64})
    return job_id


class _Logins:
    """Registrar 測試登入工廠；結束時一律 DROP OWNED + DROP ROLE，避免殘留角色污染後續 Preflight。"""

    def __init__(self, admin):
        self.admin, self.roles, self.engines = admin, [], []

    def role(self, ddl_suffix="", login=True):
        name = ("m205_reg_" if login else "m205_probe_") + secrets.token_hex(5)
        password = secrets.token_hex(24)
        with self.admin.begin() as db:
            db.exec_driver_sql(f"CREATE ROLE {name} {'LOGIN PASSWORD ' + repr(password) if login else 'NOLOGIN'}")
            if ddl_suffix:
                db.exec_driver_sql(ddl_suffix.format(r=name))
        self.roles.append(name)
        return name, password

    def registrar(self, extra_ddl=()):
        """依 §7.3 建立 registrar：agent_runtime 以 INHERIT TRUE, SET FALSE, ADMIN FALSE 授予。"""
        name, password = self.role(
            "GRANT agent_runtime TO {r} WITH INHERIT TRUE, SET FALSE, ADMIN FALSE")
        for ddl in extra_ddl:
            self.exec(ddl.format(r=name))
        return name, self.engine(name, password)

    def engine(self, name, password):
        engine = create_engine(self.admin.url.set(username=name, password=password), poolclass=NullPool)
        self.engines.append(engine)
        return engine

    def exec(self, ddl):
        with self.admin.begin() as db:
            db.exec_driver_sql(ddl)

    def close(self):
        for engine in self.engines:
            engine.dispose()
        with self.admin.begin() as db:
            for name in self.roles:
                db.exec_driver_sql(f"DROP OWNED BY {name}")
                db.exec_driver_sql(f"DROP ROLE {name}")


@pytest.fixture
def logins(admin):
    factory = _Logins(admin)
    yield factory
    factory.close()


@pytest.fixture
def tenant(admin):
    ctx = _new_tenant(admin)
    yield ctx
    _drop_tenant_login(admin, ctx)


def _list(engine, *, model=HYBRID_HASH, limit=50, tenant_id=None, after=None, after_job=None):
    with engine.connect() as db:
        try:
            return db.execute(CALL, {"m": model, "l": limit, "t": tenant_id, "a": after, "j": after_job}).all()
        finally:
            db.rollback()


def _sqlstate(exc):
    return getattr(exc.value.orig, "sqlstate", None)


def _expect_denied(engine, sqlstate, **kwargs):
    with pytest.raises(DBAPIError) as exc:
        _list(engine, **kwargs)
    assert _sqlstate(exc) == sqlstate, str(exc.value.orig)


def _accept(engine, tenant_id, job_id, request_key, model=HYBRID_HASH):
    with engine.begin() as db:
        return db.execute(text("SELECT * FROM vector_index.accept_initial(:t,:j,:m,:k)"),
                          {"t": tenant_id, "j": job_id, "m": model, "k": request_key}).one()


def _job_order(admin, job_ids):
    with admin.connect() as db:
        rows = db.execute(text("SELECT id, created_at FROM public.document_index_jobs WHERE id = ANY(:ids) "
                               "ORDER BY created_at, id"), {"ids": list(job_ids)}).all()
    return rows


# ---------------------------------------------------------------- P1：0024 升級

def test_seed_at_0023_creates_preexisting_completed_source(admin):
    """僅在 M2_05_PHASE=seed（資料庫停在 0023）執行：建立「升級前已存在」的 completed 來源。"""
    if os.getenv("M2_05_PHASE") != "seed":
        pytest.skip("僅由隔離腳本在 0023 階段以 M2_05_PHASE=seed 執行")
    with admin.connect() as db:
        assert db.scalar(text("SELECT version_num FROM alembic_version")) == "0023_m2_04_hybrid_and_search"
        assert db.scalar(text("SELECT to_regprocedure('vector_index.list_initial_candidates"
                              "(text,integer,uuid,timestamptz,uuid)')")) is None
    ctx = _new_tenant(admin)
    job_id = _add_job(admin, ctx, "completed")
    pending_id = _add_job(admin, ctx, "pending")
    SEED_FILE.write_text(json.dumps({"tenant": str(ctx.tenant), "completed": str(job_id),
                                     "pending": str(pending_id)}), encoding="utf-8")
    ctx.runtime.dispose()


def test_upgrade_keeps_preexisting_data_and_lists_it(admin, logins):
    """含既有存量資料升級：0023 時代建立的 completed 來源在 0024 後可被列出並可登錄。"""
    assert SEED_FILE.exists(), "缺少 0023 階段種子；請以 run_m2_05_postgres_isolated.py 執行"
    seed = json.loads(SEED_FILE.read_text(encoding="utf-8"))
    tenant_id, job_id = uuid.UUID(seed["tenant"]), uuid.UUID(seed["completed"])
    _, engine = logins.registrar()
    rows = _list(engine, tenant_id=tenant_id)
    assert [row[1] for row in rows] == [job_id]
    result = _accept(engine, tenant_id, job_id, derive_request_key(tenant_id, job_id, HYBRID_HASH))
    assert result[2] == "accepted"


def test_candidate_function_postflight_facts_hold_at_head(admin):
    """0025 重建、0028 替換函式本體之後，0024 建立的擁有者、安全屬性與 ACL 白名單必須維持不變。"""
    with admin.connect() as db:
        assert db.scalar(text("SELECT version_num FROM alembic_version")) == "0028_vector_candidate_queue_scan"
        proc = db.execute(text("""SELECT p.oid, p.proowner::regrole::text AS owner, p.prosecdef, p.proconfig,
            p.prosrc, (SELECT count(*) FROM pg_proc q JOIN pg_namespace n ON n.oid = q.pronamespace
                       WHERE n.nspname='vector_index' AND q.proname='list_initial_candidates') AS overloads
            FROM pg_proc p WHERE p.oid = 'vector_index.list_initial_candidates(text,integer,uuid,timestamptz,uuid)'::regprocedure""")).mappings().one()
        assert (proc["owner"], proc["prosecdef"], proc["overloads"]) == ("agent_vector_owner", True, 1)
        assert proc["proconfig"] == ["search_path=pg_catalog, pg_temp"]
        acl = db.execute(text("""SELECT a.grantee::regrole::text AS grantee, a.privilege_type, a.is_grantable
            FROM pg_proc p CROSS JOIN LATERAL aclexplode(p.proacl) a WHERE p.oid = :oid"""),
                         {"oid": proc["oid"]}).mappings().all()
        assert {(row["grantee"], row["privilege_type"], row["is_grantable"]) for row in acl} == {
            ("agent_vector_owner", "EXECUTE", False), ("agent_runtime", "EXECUTE", False)}
        for role, expected in (("public", False), ("agent_vector_worker", False), ("agent_runtime", True)):
            assert db.scalar(text("SELECT has_function_privilege(:r, :o, 'EXECUTE')"),
                             {"r": role, "o": proc["oid"]}) is expected
        # 靜態 plpgsql：沒有動態 SQL，且 2x2 分支各為一個無 OR 的靜態游標
        # （W5-0028 起由 RETURN QUERY 改為游標逐筆驗權；游標版的其餘事實見 test_m2_05_queue_scan_postgres.py）。
        assert proc["prosrc"].count("OPEN v_cur FOR") == 4 and "RETURN QUERY" not in proc["prosrc"]
        assert not __import__("re").search(r"(^|\s)EXECUTE\s+(format|'|\w+\s*\|\|)", proc["prosrc"], __import__("re").I)
        assert "p_after_created_at IS NULL OR" not in proc["prosrc"]
        assert "p_tenant_id IS NULL OR" not in proc["prosrc"]
        # 0025 刪除 0024 的兩個 completed 局部索引（新函式改由佇列驅動）；grants 索引保留。
        indexes = db.execute(text("""SELECT c.relname, i.indisvalid, i.indisready FROM pg_class c
            JOIN pg_index i ON i.indexrelid = c.oid WHERE c.relname IN (
              'idx_document_index_jobs_completed_created', 'idx_document_index_jobs_tenant_completed_created',
              'idx_vector_grants_tenant_source_job')""")).all()
        assert [row[0] for row in indexes] == ["idx_vector_grants_tenant_source_job"]
        assert all(row[1] and row[2] for row in indexes)
        assert db.scalar(text("SELECT count(*) FROM pg_default_acl")) == 0


def _reapply(admin, prepare=None):
    """在單一連線與交易內重套 0024 SQL；回傳錯誤訊息（必須失敗），並一律回滾。"""
    with admin.connect() as db:
        tx = db.begin()
        try:
            if prepare:
                db.exec_driver_sql(prepare)
            with pytest.raises(psycopg.Error) as exc:
                db.connection.driver_connection.execute(SQL_0024.read_text(encoding="utf-8"))
            return str(exc.value)
        finally:
            tx.rollback()


def test_reapplying_0024_is_rejected_by_anti_reapply_guard(admin):
    assert "防重套" in _reapply(admin)


def test_preflight_rejects_default_acl(admin):
    message = _reapply(admin, "ALTER DEFAULT PRIVILEGES GRANT SELECT ON TABLES TO PUBLIC")
    assert "pg_default_acl" in message and "防重套" not in message


def test_downgrade_is_forbidden():
    import importlib.util
    spec = importlib.util.spec_from_file_location("m0024", SQL_0024.with_suffix(".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert (module.revision, module.down_revision) == (
        "0024_vector_initial_candidates", "0023_m2_04_hybrid_and_search")
    captured = []
    module.op.execute = captured.append  # 不連線；只確認降版 SQL 會拋例外
    module.downgrade()
    assert "RAISE EXCEPTION" in captured[0]


# ---------------------------------------------------------------- P2（基礎）：呼叫者閉包

def test_registrar_login_can_list_and_accept_and_issuer_is_login(admin, logins, tenant):
    name, engine = logins.registrar()
    job_id = _add_job(admin, tenant, "completed")
    rows = _list(engine, tenant_id=tenant.tenant)
    assert [(row[0], row[1]) for row in rows] == [(tenant.tenant, job_id)]
    key = derive_request_key(tenant.tenant, job_id, HYBRID_HASH)
    first = _accept(engine, tenant.tenant, job_id, key)
    assert first[2:] == ("accepted", "pending")
    assert _accept(engine, tenant.tenant, job_id, key)[:2] == first[:2]
    with admin.connect() as db:
        issuer = db.scalar(text("SELECT issuer_name FROM vector_index.admission WHERE tenant_id=:t AND grant_id=:g"),
                           {"t": tenant.tenant, "g": first[0]})
    assert issuer == name


def test_public_login_without_agent_runtime_is_denied(logins):
    name, password = logins.role()
    _expect_denied(logins.engine(name, password), "42501")


def test_vector_worker_member_is_denied(logins):
    name, password = logins.role("GRANT agent_vector_worker TO {r} WITH INHERIT TRUE, SET FALSE, ADMIN FALSE")
    _expect_denied(logins.engine(name, password), "42501")


def test_runtime_member_without_accept_initial_execute_is_denied(logins):
    """把 accept_initial 的 EXECUTE 針對該登入單獨撤銷後，函式前提 1 必須擋下。"""
    name, engine = logins.registrar()
    assert _list(engine, tenant_id=uuid.uuid4()) == []
    logins.exec(f"REVOKE EXECUTE ON FUNCTION vector_index.accept_initial(uuid,uuid,text,uuid) FROM agent_runtime")
    try:
        # agent_runtime 本身不再有 EXECUTE，所有 registrar 都應被擋下。
        _expect_denied(engine, "42501", tenant_id=uuid.uuid4())
    finally:
        logins.exec("GRANT EXECUTE ON FUNCTION vector_index.accept_initial(uuid,uuid,text,uuid) TO agent_runtime")
    assert _list(engine, tenant_id=uuid.uuid4()) == []


def test_set_role_session_is_denied_after_baseline_succeeds(logins):
    name, engine = logins.registrar()
    probe, _ = logins.role("GRANT {r} TO " + name + " WITH INHERIT FALSE, SET TRUE", login=False)
    with engine.connect() as db:
        assert db.execute(CALL, {"m": HYBRID_HASH, "l": 1, "t": None, "a": None, "j": None}).all() is not None
        db.exec_driver_sql(f"SET ROLE {probe}")
        with pytest.raises(DBAPIError) as exc:
            db.execute(CALL, {"m": HYBRID_HASH, "l": 1, "t": None, "a": None, "j": None})
        assert _sqlstate(exc) == "42501"
        db.rollback()


def test_non_read_committed_transaction_is_denied(logins):
    _, engine = logins.registrar()
    with engine.connect() as db:
        db.exec_driver_sql("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        with pytest.raises(DBAPIError) as exc:
            db.execute(CALL, {"m": HYBRID_HASH, "l": 1, "t": None, "a": None, "j": None})
        assert _sqlstate(exc) == "42501"
        db.rollback()


def test_non_origin_session_replication_role_is_denied(logins):
    """先授予再撤銷 SET 權限：session 已是 replica、角色閉包乾淨，證明拒絕來自會話前提本身。"""
    name, engine = logins.registrar()
    logins.exec(f"GRANT SET ON PARAMETER session_replication_role TO {name}")
    with engine.connect() as db:
        db.exec_driver_sql("SET session_replication_role = replica")
        db.commit()
        logins.exec(f"REVOKE SET ON PARAMETER session_replication_role FROM {name}")
        with pytest.raises(DBAPIError) as exc:
            db.execute(CALL, {"m": HYBRID_HASH, "l": 1, "t": None, "a": None, "j": None})
        assert _sqlstate(exc) == "42501"
        db.rollback()


CLOSURE_VIOLATIONS = {
    "other_core_role": "GRANT agent_vector_worker TO {r} WITH INHERIT TRUE, SET FALSE, ADMIN FALSE",
    "retired_keys_view_select": "GRANT SELECT ON public.document_upload_retired_keys TO {r}",
    "versions_column_outside_whitelist": "GRANT SELECT (upload_operation) ON public.document_versions TO {r}",
    "versions_whitelist_column_write": "GRANT UPDATE (indexing_status) ON public.document_versions TO {r}",
    "versions_table_level_write": "GRANT INSERT ON public.document_versions TO {r}",
    "index_worker_schema_usage": "GRANT USAGE ON SCHEMA index_worker TO {r}",
    "schema_create": "GRANT CREATE ON SCHEMA upload_recovery TO {r}",
    "vector_table_select": "GRANT SELECT ON vector_index.grants TO {r}",
    "predefined_role_member": "GRANT pg_read_all_data TO {r}",
    "admin_option": "GRANT agent_runtime TO {r} WITH ADMIN OPTION",
    "privileged_attribute": "ALTER ROLE {r} CREATEDB",
}


@pytest.mark.parametrize("name", sorted(CLOSURE_VIOLATIONS))
def test_closure_violation_is_denied_while_clean_registrar_passes(logins, name):
    """差異式驗證：同一個登入先證明可呼叫，加上單一違規授權後必須 42501，避免誤把其他原因當成拒絕。"""
    role, engine = logins.registrar()
    assert _list(engine, tenant_id=uuid.uuid4()) == []
    logins.exec(CLOSURE_VIOLATIONS[name].format(r=role))
    _expect_denied(engine, "42501", tenant_id=uuid.uuid4())


# ---------------------------------------------------------------- P3：候選過濾

def test_only_completed_jobs_with_grant_snapshot_are_candidates(admin, logins, tenant):
    _, engine = logins.registrar()
    pending, processing, failed = (_add_job(admin, tenant, s) for s in ("pending", "processing", "failed"))
    orphan = _add_orphan_completed_job(admin, tenant)
    assert _list(engine, tenant_id=tenant.tenant) == []
    completed = _add_job(admin, tenant, "completed")
    rows = _list(engine, tenant_id=tenant.tenant)
    assert [row[1] for row in rows] == [completed]
    assert {pending, processing, failed, orphan}.isdisjoint(row[1] for row in rows)
    # 回傳欄位只有三個識別／時間欄位，不外洩儲存鍵或 actor。
    assert len(rows[0]) == 3


def test_job_with_existing_grant_is_no_longer_listed(admin, logins, tenant):
    _, engine = logins.registrar()
    job_id = _add_job(admin, tenant, "completed")
    assert [row[1] for row in _list(engine, tenant_id=tenant.tenant)] == [job_id]
    _accept(engine, tenant.tenant, job_id, derive_request_key(tenant.tenant, job_id, HYBRID_HASH))
    assert _list(engine, tenant_id=tenant.tenant) == []


def test_two_by_two_branches_return_correct_windows(admin, logins, tenant):
    _, engine = logins.registrar()
    other = _new_tenant(admin)
    try:
        ids = [_add_job(admin, tenant, "completed") for _ in range(3)]
        foreign = _add_job(admin, other, "completed")
        ordered = _job_order(admin, ids)
        j1, j2, j3 = ordered
        mine = lambda rows: [row[1] for row in rows if row[0] == tenant.tenant]  # noqa: E731

        # 分支 1：不限租戶、無游標。
        assert mine(_list(engine, limit=200)) == [j1[0], j2[0], j3[0]]
        # 分支 2：不限租戶、有游標，嚴格大於游標。
        after_j1 = _list(engine, limit=200, after=j1[1], after_job=j1[0])
        assert mine(after_j1) == [j2[0], j3[0]]
        assert all((row[2], row[1]) > (j1[1], j1[0]) for row in after_j1)
        # 分支 3：限定租戶、無游標；不含其他租戶，且 limit 生效。
        rows = _list(engine, tenant_id=tenant.tenant)
        assert [row[1] for row in rows] == [j1[0], j2[0], j3[0]] and foreign not in [row[1] for row in rows]
        assert [row[1] for row in _list(engine, tenant_id=tenant.tenant, limit=1)] == [j1[0]]
        # 分支 4：限定租戶、有游標。
        assert [row[1] for row in _list(engine, tenant_id=tenant.tenant, after=j2[1], after_job=j2[0])] == [j3[0]]
        assert _list(engine, tenant_id=tenant.tenant, after=j3[1], after_job=j3[0]) == []
        # 另一租戶只看得到自己的列。
        assert [row[1] for row in _list(engine, tenant_id=other.tenant)] == [foreign]
    finally:
        _drop_tenant_login(admin, other)


@pytest.mark.parametrize("kwargs", [
    {"after": "2026-01-01T00:00:00+00:00"},
    {"after_job": uuid.UUID(int=1)},
    {"model": "ABCDEF" + "0" * 58},
    {"model": "a" * 63},
    {"model": "g" * 64},
    {"model": None},
    {"limit": 0},
    {"limit": 201},
    {"limit": None},
], ids=["cursor_only_time", "cursor_only_job", "uppercase_hash", "short_hash", "non_hex_hash", "null_hash",
        "limit_zero", "limit_over_max", "limit_null"])
def test_invalid_parameters_raise_22023(logins, kwargs):
    _, engine = logins.registrar()
    _expect_denied(engine, "22023", **kwargs)


@pytest.mark.parametrize("model", ["0" * 64, "b" * 64], ids=["unregistered_zero", "unregistered_b"])
def test_unregistered_model_is_rejected_with_42501(logins, model):
    _, engine = logins.registrar()
    _expect_denied(engine, "42501", model=model)
