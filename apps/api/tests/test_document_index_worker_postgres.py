"""索引工作租約及資料庫授權邊界；只可在一次性 PostgreSQL 執行。"""

import os
import json
import secrets
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import DBAPIError

pytestmark = pytest.mark.skipif(
    os.getenv("RUN_INDEX_WORKER_ISOLATED_TESTS") != "1",
    reason="需要一次性隔離 PostgreSQL",
)


@pytest.mark.parametrize("default_acl", [
    "IN SCHEMA public GRANT SELECT ON TABLES",
    "IN SCHEMA public GRANT INSERT ON TABLES",
    "GRANT CREATE ON SCHEMAS",
    "IN SCHEMA public GRANT EXECUTE ON FUNCTIONS",
])
def test_migration_default_acl_rejects_external_grants(default_acl):
    """須由隔離 runner 停在 0012；每個案例以交易回滾自訂預設權限。"""
    engine = create_engine(os.environ["DATABASE_URL"])
    assert engine.url.host == "db" and engine.url.database == "registry_head"
    migration = Path("migrations/versions/0013_index_worker.sql").read_text(encoding="utf-8")
    role = "default_acl_" + secrets.token_hex(8)
    with engine.connect() as db:
        tx = db.begin()
        try:
            assert db.scalar(text("SELECT version_num FROM alembic_version")) == "0012_upload_recovery"
            db.exec_driver_sql(f"CREATE ROLE {role} NOLOGIN")
            db.exec_driver_sql(f"ALTER DEFAULT PRIVILEGES {default_acl} TO {role}")
            assert db.scalar(text("SELECT count(*) FROM pg_default_acl WHERE defaclrole=current_user::regrole")) > 0
            nested = db.begin_nested()
            with pytest.raises(DBAPIError) as exc:
                db.exec_driver_sql(migration)
            assert "自訂預設 ACL" in str(exc.value.orig)
            nested.rollback()
            assert db.scalar(text("SELECT to_regnamespace('index_worker')")) is None
        finally:
            tx.rollback()
    engine.dispose()


@pytest.mark.parametrize("grant", ["SELECT", "SELECT (status)", "TRIGGER"])
def test_migration_existing_acl_rejects_external_job_access(grant):
    """既存工作表有額外表級或欄級 ACL 時，不可建立部分 0013。"""
    engine = create_engine(os.environ["DATABASE_URL"])
    assert engine.url.host == "db" and engine.url.database == "registry_head"
    migration = Path("migrations/versions/0013_index_worker.sql").read_text(encoding="utf-8")
    role = "existing_acl_" + secrets.token_hex(8)
    with engine.connect() as db:
        tx = db.begin()
        try:
            assert db.scalar(text("SELECT version_num FROM alembic_version")) == "0012_upload_recovery"
            db.exec_driver_sql(f"CREATE ROLE {role} NOLOGIN")
            db.exec_driver_sql(f"GRANT {grant} ON public.document_index_jobs TO {role}")
            nested = db.begin_nested()
            with pytest.raises(DBAPIError) as exc:
                db.exec_driver_sql(migration)
            assert "包含非預期 ACL" in str(exc.value.orig)
            nested.rollback()
            assert db.scalar(text("SELECT to_regnamespace('index_worker')")) is None
        finally:
            tx.rollback()
    engine.dispose()


def test_migration_rejects_job_table_owned_by_runtime():
    """僅改既有表 owner；不依賴增加任何額外表或欄位授權。"""
    engine = create_engine(os.environ["DATABASE_URL"])
    assert engine.url.host == "db" and engine.url.database == "registry_head"
    migration = Path("migrations/versions/0013_index_worker.sql").read_text(encoding="utf-8")
    with engine.connect() as db:
        tx = db.begin()
        try:
            assert db.scalar(text("SELECT version_num FROM alembic_version")) == "0012_upload_recovery"
            db.exec_driver_sql("ALTER TABLE public.document_index_jobs OWNER TO agent_runtime")
            nested = db.begin_nested()
            with pytest.raises(DBAPIError) as exc:
                db.exec_driver_sql(migration)
            assert "擁有者或其角色繼承" in str(exc.value.orig)
            nested.rollback()
            assert db.scalar(text("SELECT to_regnamespace('index_worker')")) is None
        finally:
            tx.rollback()
    engine.dispose()


def test_migration_rejects_delegated_job_grantor():
    """測試 owner 委派 GRANT OPTION 後第三者再次授權的 ACL。"""
    engine = create_engine(os.environ["DATABASE_URL"])
    assert engine.url.host == "db" and engine.url.database == "registry_head"
    migration = Path("migrations/versions/0013_index_worker.sql").read_text(encoding="utf-8")
    role = "acl_grantor_" + secrets.token_hex(8)
    with engine.connect() as db:
        tx = db.begin()
        try:
            assert db.scalar(text("SELECT version_num FROM alembic_version")) == "0012_upload_recovery"
            db.exec_driver_sql(f"CREATE ROLE {role} NOLOGIN")
            db.exec_driver_sql(f"GRANT SELECT ON public.document_index_jobs TO {role} WITH GRANT OPTION")
            db.exec_driver_sql(f"SET LOCAL ROLE {role}")
            db.exec_driver_sql("GRANT SELECT ON public.document_index_jobs TO agent_runtime")
            db.exec_driver_sql("RESET ROLE")
            assert db.scalar(text("""SELECT count(*) FROM pg_class c, LATERAL aclexplode(c.relacl) a
              JOIN pg_roles r ON r.oid=a.grantor WHERE c.oid='public.document_index_jobs'::regclass
              AND r.rolname=:role"""), {"role": role}) == 1
            nested = db.begin_nested()
            with pytest.raises(DBAPIError) as exc:
                db.exec_driver_sql(migration)
            assert "包含非預期 ACL" in str(exc.value.orig)
            nested.rollback()
            assert db.scalar(text("SELECT to_regnamespace('index_worker')")) is None
        finally:
            tx.rollback()
    engine.dispose()


@pytest.mark.parametrize("builtin", ["pg_read_all_data", "pg_write_all_data"])
@pytest.mark.parametrize("options", ["WITH INHERIT TRUE, SET FALSE", "WITH INHERIT FALSE, SET TRUE"])
def test_migration_rejects_service_login_with_global_data_role(builtin, options):
    """內建全域資料角色不寫進表 ACL，仍須檢查登入者可達的有效角色。"""
    engine = create_engine(os.environ["DATABASE_URL"])
    assert engine.url.host == "db" and engine.url.database == "registry_head"
    migration = Path("migrations/versions/0013_index_worker.sql").read_text(encoding="utf-8")
    role = "service_" + secrets.token_hex(8)
    with engine.connect() as db:
        tx = db.begin()
        try:
            assert db.scalar(text("SELECT version_num FROM alembic_version")) == "0012_upload_recovery"
            db.exec_driver_sql(f"CREATE ROLE {role} LOGIN")
            db.exec_driver_sql(f"GRANT agent_runtime TO {role}")
            db.exec_driver_sql(f"GRANT {builtin} TO {role} {options}")
            nested = db.begin_nested()
            with pytest.raises(DBAPIError) as exc:
                db.exec_driver_sql(migration)
            assert "登入角色具備索引敏感資料越權" in str(exc.value.orig)
            nested.rollback()
            assert db.scalar(text("SELECT to_regnamespace('index_worker')")) is None
        finally:
            tx.rollback()
    engine.dispose()


@pytest.mark.parametrize("options", ["WITH INHERIT TRUE, SET FALSE", "WITH INHERIT FALSE, SET TRUE"])
def test_migration_rejects_role_membership_to_job_table_owner(options):
    """即使表 owner 不變，其他角色能繼承 owner 即拒絕升級。"""
    engine = create_engine(os.environ["DATABASE_URL"])
    assert engine.url.host == "db" and engine.url.database == "registry_head"
    migration = Path("migrations/versions/0013_index_worker.sql").read_text(encoding="utf-8")
    role = "owner_member_" + secrets.token_hex(8)
    with engine.connect() as db:
        tx = db.begin()
        try:
            assert db.scalar(text("SELECT version_num FROM alembic_version")) == "0012_upload_recovery"
            db.exec_driver_sql(f"CREATE ROLE {role} NOLOGIN")
            owner = db.scalar(text("SELECT current_user"))
            assert owner == "postgres"
            db.exec_driver_sql(f"GRANT postgres TO {role} {options}")
            nested = db.begin_nested()
            with pytest.raises(DBAPIError) as exc:
                db.exec_driver_sql(migration)
            assert "擁有者或其角色繼承" in str(exc.value.orig)
            nested.rollback()
            assert db.scalar(text("SELECT to_regnamespace('index_worker')")) is None
        finally:
            tx.rollback()
    engine.dispose()


def test_index_schema_has_fenced_worker_entrypoints():
    engine = create_engine(os.environ["DATABASE_URL"])
    assert engine.url.host == "db" and engine.url.database == "registry_head"
    with engine.connect() as db:
        assert db.scalar(text("SELECT version_num FROM alembic_version")) == "0013_index_worker"
        assert db.scalar(text("SELECT to_regprocedure('index_worker.claim(uuid)') IS NOT NULL"))
        assert db.scalar(text("SELECT to_regprocedure('index_worker.finish(uuid,uuid,uuid,jsonb)') IS NOT NULL"))
        assert db.scalar(text("SELECT to_regclass('public.document_chunks') IS NOT NULL"))
    engine.dispose()


@pytest.fixture
def setup_job():
    """獨立登入與合成資料只存在於一次性測試叢集。"""
    admin = create_engine(os.environ["DATABASE_URL"])
    assert admin.url.host == "db" and admin.url.database == "registry_head"
    tenant, user, doc, ver, gen, job = (uuid4() for _ in range(6))
    name, password = "idx_" + secrets.token_hex(8), secrets.token_hex(24)
    p = {"tenant": tenant, "user": user, "doc": doc, "ver": ver, "gen": gen, "job": job,
         "key": f"{tenant}/{doc}/{ver}/{gen}.pdf", "email": f"{user}@example.invalid"}
    with admin.begin() as db:
        db.execute(text("INSERT INTO tenants (id, name) VALUES (:tenant, 'synthetic')"), p)
        db.execute(text("INSERT INTO users (id, email, password_hash) VALUES (:user, :email, 'synthetic')"), p)
        db.execute(text("INSERT INTO memberships (tenant_id,user_id,role) VALUES (:tenant,:user,'staff')"), p)
        db.execute(text("INSERT INTO documents (id,tenant_id,title,owner_id) VALUES (:doc,:tenant,'synthetic',:user)"), p)
        db.execute(text("INSERT INTO document_user_acl (tenant_id,document_id,user_id) VALUES (:tenant,:doc,:user)"), p)
        db.execute(text("""INSERT INTO document_versions
            (id,tenant_id,document_id,version,active_storage_key,sha256,storage_status,recovery_managed)
            VALUES (:ver,:tenant,:doc,1,:key,:digest,'stored',true)"""), {**p, "digest": "a" * 64})
        db.execute(text("""INSERT INTO upload_recovery.attempts
            (tenant_id,document_id,version_id,actor_id,generation,storage_key,expected_size,state)
            VALUES (:tenant,:doc,:ver,:user,:gen,:key,12,'stored')"""), p)
        db.execute(text("INSERT INTO document_index_jobs (id,tenant_id,document_version_id) VALUES (:job,:tenant,:ver)"), p)
        db.exec_driver_sql(f"CREATE ROLE {name} LOGIN PASSWORD '{password}' IN ROLE agent_index_runtime")
        db.execute(text("""INSERT INTO index_worker.login_tenants(login_name,login_oid,tenant_id)
          SELECT rolname,oid,:tenant FROM pg_roles WHERE rolname=:name"""), {"name": name, "tenant": tenant})
    worker = create_engine(admin.url.set(username=name, password=password))
    yield admin, worker, p
    worker.dispose()
    admin.dispose()


@pytest.fixture
def setup_broker():
    """以獨立 LOGIN 驗證尚未開放作業的 broker 權限邊界。"""
    admin = create_engine(os.environ["DATABASE_URL"])
    assert admin.url.host == "db" and admin.url.database == "registry_head"
    tenant, other = uuid4(), uuid4()
    name, password = "broker_" + secrets.token_hex(8), secrets.token_hex(24)
    runtime, runtime_password = "runtime_" + secrets.token_hex(8), secrets.token_hex(24)
    with admin.begin() as db:
        db.execute(text("INSERT INTO tenants (id,name) VALUES (:a,'synthetic'),(:b,'synthetic')"),
                   {"a": tenant, "b": other})
        db.exec_driver_sql(f"CREATE ROLE {name} LOGIN PASSWORD '{password}'")
        db.exec_driver_sql(f"GRANT agent_index_broker TO {name} WITH INHERIT TRUE, SET FALSE")
        db.exec_driver_sql(f"CREATE ROLE {runtime} LOGIN PASSWORD '{runtime_password}' IN ROLE agent_index_runtime")
        db.execute(text("""INSERT INTO index_worker.broker_login_identities(login_name,login_oid,tenant_id)
          SELECT rolname,oid,:tenant FROM pg_roles WHERE rolname=:name"""), {"name": name, "tenant": tenant})
        binding = db.scalar(text("""INSERT INTO index_worker.broker_bindings(login_name,login_oid,tenant_id,purpose)
          SELECT rolname,oid,:tenant,'index_broker' FROM pg_roles WHERE rolname=:name RETURNING binding_id"""),
          {"name": name, "tenant": tenant})
    broker = create_engine(admin.url.set(username=name, password=password))
    untrusted = create_engine(admin.url.set(username=runtime, password=runtime_password))
    yield admin, broker, untrusted, {"tenant": tenant, "other": other, "name": name, "binding": binding}
    untrusted.dispose()
    broker.dispose()
    admin.dispose()


def test_broker_ready_is_false_and_direct_tables_are_inaccessible(setup_broker):
    admin, broker, _, p = setup_broker
    with broker.connect() as db:
        assert db.scalar(text("SELECT index_worker.broker_ready()")) is False
    for table in ("index_worker.broker_bindings", "public.document_index_jobs", "public.document_chunks"):
        with pytest.raises(DBAPIError), broker.begin() as db:
            db.execute(text(f"SELECT * FROM {table}"))
    for role in ("agent_index_owner", "agent_index_runtime", "agent_runtime"):
        with pytest.raises(DBAPIError), broker.begin() as db:
            db.execute(text(f"SET ROLE {role}"))
    with admin.connect() as db:
        assert not db.scalar(text("SELECT has_function_privilege(:name,'index_worker.claim(uuid)','EXECUTE')"), p)


def test_broker_created_object_acl_matches_allowlist(setup_broker):
    """檢查實際 ACL，包含欄位層級與預設 PUBLIC 函式權限。"""
    admin, _, _, _ = setup_broker
    with admin.connect() as db:
        schema_acl = db.execute(text("""SELECT pg_get_userbyid(a.grantee),a.privilege_type
          FROM pg_namespace n, LATERAL aclexplode(COALESCE(n.nspacl,acldefault('n',n.nspowner))) a
          WHERE n.nspname='index_worker' AND a.grantee<>n.nspowner""")).all()
        assert set(schema_acl) == {("agent_index_owner", "USAGE"), ("agent_index_broker", "USAGE")}
        table_acl = db.execute(text("""SELECT n.nspname,c.relname,pg_get_userbyid(a.grantee),a.privilege_type
          FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace,
          LATERAL aclexplode(COALESCE(c.relacl,acldefault('r',c.relowner))) a
          WHERE (n.nspname,c.relname) IN (('index_worker','broker_bindings'),
           ('index_worker','broker_login_identities'),('public','document_chunks'),('public','document_index_jobs'))
           AND a.grantee<>c.relowner""")).all()
        assert set(table_acl) == {
            ("index_worker", "broker_bindings", "agent_index_owner", "SELECT"),
            ("public", "document_chunks", "agent_index_owner", "INSERT"),
            ("public", "document_index_jobs", "agent_index_owner", "SELECT"),
            ("public", "document_index_jobs", "agent_upload_owner", "SELECT"),
        }
        column_acl = db.execute(text("""SELECT c.relname,col.attname,pg_get_userbyid(a.grantee),a.privilege_type
          FROM pg_attribute col JOIN pg_class c ON c.oid=col.attrelid
          JOIN pg_namespace n ON n.oid=c.relnamespace, LATERAL aclexplode(col.attacl) a
          WHERE (n.nspname,c.relname) IN (('index_worker','broker_bindings'),
            ('index_worker','broker_login_identities'),('public','document_chunks'),('public','document_index_jobs'))
            AND a.grantee<>c.relowner""")).all()
        expected = {("broker_bindings", "login_oid", "agent_index_owner", "UPDATE")}
        expected |= {("document_index_jobs", col, "agent_index_owner", "UPDATE") for col in (
            "status", "attempt_count", "lease_token", "lease_generation", "lease_expires_at",
            "error_code", "completion_hash", "next_attempt_at")}
        expected |= {("document_index_jobs", col, "agent_upload_owner", "INSERT")
                     for col in ("tenant_id", "document_version_id")}
        assert set(column_acl) == expected
        unexpected = db.scalar(text("""SELECT count(*) FROM pg_proc f
          JOIN pg_namespace n ON n.oid=f.pronamespace,
          LATERAL aclexplode(COALESCE(f.proacl,acldefault('f',f.proowner))) a
          WHERE n.nspname='index_worker' AND a.grantee<>f.proowner AND NOT
            (a.privilege_type='EXECUTE' AND NOT a.is_grantable AND
             (a.grantee='agent_index_owner'::regrole OR
              (f.proname='broker_ready' AND a.grantee='agent_index_broker'::regrole)))"""))
        assert unexpected == 0


def test_broker_binding_generation_cannot_be_reused(setup_broker):
    admin, broker, _, p = setup_broker
    with pytest.raises(DBAPIError), admin.begin() as db:
        db.execute(text("DELETE FROM index_worker.broker_bindings WHERE binding_id=:binding"), p)
    with pytest.raises(DBAPIError), admin.begin() as db:
        db.execute(text("UPDATE index_worker.broker_bindings SET tenant_id=:other WHERE binding_id=:binding"), p)
    with admin.begin() as db:
        db.execute(text("UPDATE index_worker.broker_bindings SET state='retired' WHERE binding_id=:binding"), p)
    with pytest.raises(DBAPIError), broker.begin() as db:
        db.execute(text("SELECT index_worker.broker_ready()"))
    with pytest.raises(DBAPIError), admin.begin() as db:
        db.execute(text("UPDATE index_worker.broker_bindings SET state='active' WHERE binding_id=:binding"), p)
    with pytest.raises(DBAPIError), admin.begin() as db:
        db.execute(text("""INSERT INTO index_worker.broker_bindings(binding_id,login_name,login_oid,tenant_id,purpose)
          SELECT :binding,rolname,oid,:tenant,'index_broker' FROM pg_roles WHERE rolname=:name"""), p)
    with admin.begin() as db:
        new = db.scalar(text("""INSERT INTO index_worker.broker_bindings(login_name,login_oid,tenant_id,purpose)
          SELECT rolname,oid,:tenant,'index_broker' FROM pg_roles WHERE rolname=:name RETURNING binding_id"""), p)
    assert new != p["binding"]
    with broker.connect() as db:
        assert db.scalar(text("SELECT index_worker.broker_ready()")) is False


def test_broker_rejects_other_role_membership_or_set_role(setup_broker):
    admin, broker, _, p = setup_broker
    with pytest.raises(DBAPIError), broker.begin() as db:
        db.execute(text("SET ROLE agent_index_broker"))
    extra = "extra_" + secrets.token_hex(8)
    with admin.begin() as db:
        db.exec_driver_sql(f"CREATE ROLE {extra} NOLOGIN")
        db.exec_driver_sql(f"GRANT {extra} TO {p['name']}")
    with pytest.raises(DBAPIError), broker.begin() as db:
        db.execute(text("SELECT index_worker.broker_ready()"))


def test_broker_rejects_binding_with_set_role_granted(setup_broker):
    admin, broker, _, p = setup_broker
    with admin.begin() as db:
        db.exec_driver_sql(f"GRANT agent_index_broker TO {p['name']} WITH SET TRUE")
    with pytest.raises(DBAPIError), broker.begin() as db:
        db.execute(text("SELECT index_worker.broker_ready()"))


def test_broker_rejects_binding_with_admin_option(setup_broker):
    admin, broker, _, p = setup_broker
    with admin.begin() as db:
        db.exec_driver_sql(f"GRANT agent_index_broker TO {p['name']} WITH ADMIN TRUE")
    with pytest.raises(DBAPIError), broker.begin() as db:
        db.execute(text("SELECT index_worker.broker_ready()"))


def test_broker_retirement_never_rebinds_existing_login_to_another_tenant(setup_broker):
    admin, broker, _, p = setup_broker
    with broker.connect() as old_connection:
        assert old_connection.scalar(text("SELECT index_worker.broker_ready()")) is False
        old_connection.rollback()
        with admin.begin() as db:
            db.execute(text("UPDATE index_worker.broker_bindings SET state='retired' WHERE binding_id=:binding"), p)
        with pytest.raises(DBAPIError), admin.begin() as db:
            db.execute(text("UPDATE index_worker.broker_login_identities SET tenant_id=:other WHERE login_name=:name"), p)
        with pytest.raises(DBAPIError), admin.begin() as db:
            db.execute(text("""INSERT INTO index_worker.broker_bindings(login_name,login_oid,tenant_id,purpose)
              SELECT rolname,oid,:other,'index_broker' FROM pg_roles WHERE rolname=:name"""), p)
        with pytest.raises(DBAPIError):
            old_connection.execute(text("SELECT index_worker.broker_ready()"))
        old_connection.rollback()
    with admin.begin() as db:
        second = "broker_" + secrets.token_hex(8)
        password = secrets.token_hex(24)
        db.exec_driver_sql(f"CREATE ROLE {second} LOGIN PASSWORD '{password}'")
        db.exec_driver_sql(f"GRANT agent_index_broker TO {second} WITH INHERIT TRUE, SET FALSE")
        db.execute(text("""INSERT INTO index_worker.broker_login_identities(login_name,login_oid,tenant_id)
          SELECT rolname,oid,:tenant FROM pg_roles WHERE rolname=:name"""), {"tenant": p["other"], "name": second})
        db.execute(text("""INSERT INTO index_worker.broker_bindings(login_name,login_oid,tenant_id,purpose)
          SELECT rolname,oid,:tenant,'index_broker' FROM pg_roles WHERE rolname=:name"""),
          {"tenant": p["other"], "name": second})
    replacement = create_engine(admin.url.set(username=second, password=password))
    try:
        with replacement.connect() as db:
            assert db.scalar(text("SELECT index_worker.broker_ready()")) is False
    finally:
        replacement.dispose()


def test_broker_and_runtime_cannot_call_operational_functions_even_if_misgranted(setup_broker):
    admin, broker, runtime, p = setup_broker
    calls = ("index_worker.candidates()", "index_worker.claim(gen_random_uuid())",
             "index_worker.finish(gen_random_uuid(),gen_random_uuid(),gen_random_uuid(),'[]'::jsonb)",
             "index_worker.fail(gen_random_uuid(),gen_random_uuid(),gen_random_uuid(),'transient')")
    for engine in (broker, runtime):
        for call in calls:
            with pytest.raises(DBAPIError) as exc, engine.begin() as db:
                db.execute(text(f"SELECT * FROM {call}"))
            assert exc.value.orig.sqlstate == "42501"
            assert "索引授權尚未完成" not in str(exc.value.orig)
    # 即使部署時發生錯誤授權，函式本體也保持 fail closed。
    with admin.begin() as db:
        db.exec_driver_sql(f"GRANT USAGE ON SCHEMA index_worker TO {runtime.url.username}")
        db.exec_driver_sql(f"""GRANT EXECUTE ON FUNCTION index_worker.candidates(), index_worker.claim(uuid),
          index_worker.finish(uuid,uuid,uuid,jsonb), index_worker.fail(uuid,uuid,uuid,text)
          TO {runtime.url.username}, {broker.url.username}""")
    try:
        for engine in (broker, runtime):
            for call in calls:
                with pytest.raises(DBAPIError) as exc, engine.begin() as db:
                    db.execute(text(f"SELECT * FROM {call}"))
                assert exc.value.orig.sqlstate == "42501"
                assert "索引授權尚未完成" in str(exc.value.orig)
    finally:
        with admin.begin() as db:
            db.exec_driver_sql(f"""REVOKE EXECUTE ON FUNCTION index_worker.candidates(), index_worker.claim(uuid),
              index_worker.finish(uuid,uuid,uuid,jsonb), index_worker.fail(uuid,uuid,uuid,text)
              FROM {runtime.url.username}, {broker.url.username}""")
            db.exec_driver_sql(f"REVOKE USAGE ON SCHEMA index_worker FROM {runtime.url.username}")


def claim(worker, job):
    with worker.begin() as db:
        return db.execute(text("SELECT * FROM index_worker.claim(:job)"), {"job": job}).mappings().one_or_none()


def finish(worker, job, token, gen, chunks):
    with worker.begin() as db:
        db.execute(text("SELECT index_worker.finish(:job,:token,:gen,CAST(:chunks AS jsonb))"),
                   {"job": job, "token": token, "gen": gen, "chunks": json.dumps(chunks)})


def chunk(content="synthetic"):
    return {"content": content, "page_start": 1, "page_end": 1,
            "parser_version": "parser-1", "chunker_version": "chunker-1"}


def test_two_workers_claim_only_once_and_finish_atomically(setup_job):
    admin, worker, p = setup_job
    barrier = Barrier(2)

    def run():
        barrier.wait(timeout=5)
        return claim(worker, p["job"])

    with ThreadPoolExecutor(max_workers=2) as pool:
        rows = list(pool.map(lambda _: run(), range(2)))
    assert len([r for r in rows if r is not None]) == 1
    lease = next(r for r in rows if r is not None)
    assert lease["generation"] == p["gen"] and lease["storage_key"] == p["key"]
    assert lease["expected_size"] == 12
    finish(worker, p["job"], lease["token"], p["gen"], [chunk()])
    finish(worker, p["job"], lease["token"], p["gen"], [chunk()])
    with pytest.raises(DBAPIError):
        finish(worker, p["job"], lease["token"], p["gen"], [chunk("different")])
    with admin.connect() as db:
        row = db.execute(text("SELECT status FROM document_index_jobs WHERE id=:job"), p).one()
        assert row.status == "completed"
        assert db.scalar(text("SELECT count(*) FROM document_chunks WHERE document_version_id=:ver"), p) == 1
        assert db.scalar(text("SELECT content_hash FROM document_chunks WHERE document_version_id=:ver"), p) == \
            "b3cc0475bb78a5026098858e9889acf666d31062d513d303314eca31d36e72f2"
        assert db.scalar(text("SELECT indexing_status FROM document_versions WHERE id=:ver"), p) == "pending"
        assert db.scalar(text("SELECT current_version FROM documents WHERE id=:doc"), p) is None


def test_expired_lease_cannot_finish_after_reclaim(setup_job):
    admin, worker, p = setup_job
    old = claim(worker, p["job"])
    with admin.begin() as db:
        db.execute(text("UPDATE document_index_jobs SET lease_expires_at=clock_timestamp()-interval '1 second' WHERE id=:job"), p)
    new = claim(worker, p["job"])
    assert old["token"] != new["token"]
    with pytest.raises(DBAPIError):
        finish(worker, p["job"], old["token"], p["gen"], [chunk()])
    finish(worker, p["job"], new["token"], p["gen"], [chunk()])


@pytest.mark.parametrize("commit_first", [True, False])
def test_expired_lease_serializes_with_uncommitted_finish(setup_job, commit_first):
    """finish 返回後可跨過期限；列鎖序列化提交或回滾與接手。"""
    admin, worker, p = setup_job
    lease = claim(worker, p["job"])
    with admin.begin() as db:
        expiry = db.scalar(text("""UPDATE document_index_jobs
            SET lease_expires_at=clock_timestamp()+interval '3 seconds' WHERE id=:job
            RETURNING lease_expires_at"""), p)

    conn = worker.connect()
    tx = conn.begin()
    try:
        finish_pid = conn.scalar(text("SELECT pg_backend_pid()"))
        conn.execute(text("SELECT index_worker.finish(:job,:token,:gen,CAST(:chunks AS jsonb))"),
                     {"job": p["job"], "token": lease["token"], "gen": p["gen"],
                      "chunks": json.dumps([chunk("first")])})
        deadline = time.monotonic() + 8
        expired = False
        while time.monotonic() < deadline:
            with admin.connect() as db:
                expired = db.scalar(text("SELECT clock_timestamp() >= :expiry"), {"expiry": expiry})
            if expired:
                break
            time.sleep(0.02)
        assert expired, "資料庫時鐘未在預期時間超過租約"

        with ThreadPoolExecutor(max_workers=1) as pool:
            competing = pool.submit(claim, worker, p["job"])
            try:
                deadline = time.monotonic() + 5
                waiting = None
                while time.monotonic() < deadline:
                    with admin.connect() as db:
                        waiting = db.execute(text("""SELECT pid, wait_event, pg_blocking_pids(pid) AS blockers
                            FROM pg_stat_activity
                            WHERE usename=:name AND wait_event_type='Lock'
                              AND query LIKE '%index_worker.claim%'
                              AND :finish_pid = ANY(pg_blocking_pids(pid))"""),
                            {"name": worker.url.username, "finish_pid": finish_pid}).mappings().one_or_none()
                    if waiting is not None:
                        break
                    time.sleep(0.02)
                assert waiting is not None and not competing.done()
                assert finish_pid in waiting["blockers"]
                assert waiting["wait_event"] in ("transactionid", "tuple")
            finally:
                if tx.is_active:
                    if commit_first:
                        tx.commit()
                    else:
                        tx.rollback()
            result = competing.result(timeout=5)
    finally:
        if tx.is_active:
            tx.rollback()
        conn.close()

    if commit_first:
        assert result is None
        expected_content = "first"
    else:
        assert result is not None and result["token"] != lease["token"]
        finish(worker, p["job"], result["token"], p["gen"], [chunk("reclaimed")])
        expected_content = "reclaimed"
    with admin.connect() as db:
        assert db.scalar(text("SELECT status FROM document_index_jobs WHERE id=:job"), p) == "completed"
        assert db.execute(text("SELECT content FROM document_chunks WHERE document_version_id=:ver"), p).scalars().all() == [expected_content]


def test_revoked_acl_rejects_finish_and_expired_work_fails_closed(setup_job):
    admin, worker, p = setup_job
    lease = claim(worker, p["job"])
    with admin.begin() as db:
        db.execute(text("DELETE FROM document_user_acl WHERE tenant_id=:tenant AND document_id=:doc"), p)
    with pytest.raises(DBAPIError):
        finish(worker, p["job"], lease["token"], p["gen"], [chunk()])
    with admin.begin() as db:
        db.execute(text("UPDATE document_index_jobs SET lease_expires_at=clock_timestamp()-interval '1 second' WHERE id=:job"), p)
    assert claim(worker, p["job"]) is None
    with admin.connect() as db:
        assert db.scalar(text("SELECT status FROM document_index_jobs WHERE id=:job"), p) == "failed"
        assert db.scalar(text("SELECT count(*) FROM document_chunks WHERE document_version_id=:ver"), p) == 0


def test_invalid_chunk_rolls_back_all_chunks_and_wrong_generation_fails(setup_job):
    admin, worker, p = setup_job
    lease = claim(worker, p["job"])
    with pytest.raises(DBAPIError):
        finish(worker, p["job"], lease["token"], uuid4(), [chunk()])
    with pytest.raises(DBAPIError):
        finish(worker, p["job"], lease["token"], p["gen"], [chunk(), chunk(" ")])
    with admin.connect() as db:
        assert db.scalar(text("SELECT count(*) FROM document_chunks WHERE document_version_id=:ver"), p) == 0
        assert db.scalar(text("SELECT status FROM document_index_jobs WHERE id=:job"), p) == "processing"


def test_runtime_has_no_direct_chunk_access(setup_job):
    _, worker, p = setup_job
    with pytest.raises(DBAPIError), worker.begin() as db:
        db.execute(text("SELECT * FROM document_chunks"))
    with worker.connect() as db:
        assert p["job"] in db.execute(text("SELECT * FROM index_worker.candidates()")).scalars().all()
        assert db.execute(text("SELECT * FROM index_worker.claim(:job)"), {"job": uuid4()}).all() == []


def test_mapping_change_disallows_other_tenant_job_and_prior_completion(setup_job):
    admin, worker, p = setup_job
    lease = claim(worker, p["job"])
    other = uuid4()
    with admin.begin() as db:
        db.execute(text("INSERT INTO tenants (id,name) VALUES (:id,'synthetic-other')"), {"id": other})
        db.execute(text("UPDATE index_worker.login_tenants SET tenant_id=:other WHERE tenant_id=:tenant"),
                   {"other": other, "tenant": p["tenant"]})
    with pytest.raises(DBAPIError):
        finish(worker, p["job"], lease["token"], p["gen"], [chunk()])
    with worker.connect() as db:
        assert p["job"] not in db.execute(text("SELECT * FROM index_worker.candidates()")).scalars().all()
    assert claim(worker, p["job"]) is None


def test_transient_failure_applies_backoff_and_retry_limit(setup_job):
    admin, worker, p = setup_job
    for attempt in range(3):
        lease = claim(worker, p["job"])
        assert lease is not None
        with worker.begin() as db:
            db.execute(text("SELECT index_worker.fail(:job,:token,:gen,'transient')"),
                       {"job": p["job"], "token": lease["token"], "gen": p["gen"]})
        assert claim(worker, p["job"]) is None
        if attempt < 2:
            with admin.begin() as db:
                db.execute(text("UPDATE document_index_jobs SET next_attempt_at=clock_timestamp()-interval '1 second' WHERE id=:job"), p)
    with admin.connect() as db:
        assert db.scalar(text("SELECT status FROM document_index_jobs WHERE id=:job"), p) == "failed"


def test_nonstored_attempt_cannot_be_claimed(setup_job):
    admin, worker, p = setup_job
    with admin.begin() as db:
        db.execute(text("UPDATE upload_recovery.attempts SET state='uncertain' WHERE version_id=:ver"), p)
    assert claim(worker, p["job"]) is None
    with admin.connect() as db:
        assert db.scalar(text("SELECT status FROM document_index_jobs WHERE id=:job"), p) == "failed"


def test_extra_direct_database_privilege_rejects_worker(setup_job):
    admin, worker, p = setup_job
    name = worker.url.username
    with admin.begin() as db:
        db.exec_driver_sql(f"GRANT SELECT ON public.documents TO {name}")
    with pytest.raises(DBAPIError):
        claim(worker, p["job"])


def test_internal_source_helper_never_elevates_direct_caller(setup_job):
    admin, worker, p = setup_job
    with admin.connect() as db:
        assert not db.scalar(text("SELECT prosecdef FROM pg_proc WHERE oid='index_worker.lock_source(uuid,uuid)'::regprocedure"))
        assert not db.scalar(text("SELECT has_function_privilege(:name,'index_worker.lock_source(uuid,uuid)','EXECUTE')"),
                             {"name": worker.url.username})
    with pytest.raises(DBAPIError), worker.begin() as db:
        db.execute(text("SELECT * FROM index_worker.lock_source(:tenant,:job)"), p)
    # 模擬不安全的預設 EXECUTE ACL；INVOKER 仍無底層資料表讀取權限。
    with admin.begin() as db:
        db.exec_driver_sql(f"GRANT EXECUTE ON FUNCTION index_worker.lock_source(uuid,uuid) TO {worker.url.username}")
    with pytest.raises(DBAPIError), worker.begin() as db:
        db.execute(text("SELECT * FROM index_worker.lock_source(:tenant,:job)"), p)
    assert claim(worker, p["job"]) is not None


def test_lease_expiring_while_waiting_for_document_lock_cannot_finish(setup_job):
    admin, worker, p = setup_job
    lease = claim(worker, p["job"])
    blocker = admin.connect()
    tx = blocker.begin()
    try:
        blocker.execute(text("SELECT id FROM documents WHERE id=:doc FOR UPDATE"), p)
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(finish, worker, p["job"], lease["token"], p["gen"], [chunk()])
            try:
                deadline = time.monotonic() + 5
                waiting = 0
                while time.monotonic() < deadline:
                    with admin.connect() as db:
                        waiting = db.scalar(text("""SELECT count(*) FROM pg_stat_activity
                            WHERE usename=:name AND wait_event_type='Lock' AND query LIKE '%index_worker.finish%'"""),
                            {"name": worker.url.username})
                    if waiting:
                        break
                    time.sleep(0.02)
                assert waiting == 1
                with admin.begin() as db:
                    db.execute(text("UPDATE document_index_jobs SET lease_expires_at=clock_timestamp()-interval '1 second' WHERE id=:job"), p)
            finally:
                tx.rollback()
            with pytest.raises(DBAPIError):
                future.result(timeout=5)
    finally:
        if tx.is_active:
            tx.rollback()
        blocker.close()
    with admin.connect() as db:
        assert db.scalar(text("SELECT count(*) FROM document_chunks WHERE document_version_id=:ver"), p) == 0


@pytest.mark.parametrize("operation", ["rebind", "delete", "membership"])
def test_authorization_change_waits_for_inflight_finish(setup_job, operation):
    """完成交易等待文件鎖時仍持有映射及成員資格鎖。"""
    admin, worker, p = setup_job
    lease = claim(worker, p["job"])
    other = uuid4()
    with admin.begin() as db:
        db.execute(text("INSERT INTO tenants (id,name) VALUES (:id,'synthetic-other')"), {"id": other})

    def mapping_change():
        with admin.begin() as db:
            db.execute(text("SET LOCAL application_name = 'index_mapping_change_test'"))
            if operation == "rebind":
                db.execute(text("UPDATE index_worker.login_tenants SET tenant_id=:other WHERE login_name=:name"),
                           {"other": other, "name": worker.url.username})
            elif operation == "delete":
                db.execute(text("DELETE FROM index_worker.login_tenants WHERE login_name=:name"),
                           {"name": worker.url.username})
            else:
                db.execute(text("DELETE FROM memberships WHERE tenant_id=:tenant AND user_id=:user"), p)

    def wait_for_lock(worker_login=False):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            with admin.connect() as db:
                if worker_login:
                    waiting = db.scalar(text("""SELECT count(*) FROM pg_stat_activity
                        WHERE usename=:name AND wait_event_type='Lock' AND query LIKE '%index_worker.finish%'"""),
                        {"name": worker.url.username})
                else:
                    waiting = db.scalar(text("""SELECT count(*) FROM pg_stat_activity
                        WHERE application_name='index_mapping_change_test' AND wait_event_type='Lock'"""))
            if waiting:
                return True
            time.sleep(0.02)
        return False

    blocker = admin.connect()
    tx = blocker.begin()
    try:
        blocker.execute(text("SELECT id FROM documents WHERE id=:doc FOR UPDATE"), p)
        with ThreadPoolExecutor(max_workers=2) as pool:
            complete = pool.submit(finish, worker, p["job"], lease["token"], p["gen"], [chunk()])
            try:
                assert wait_for_lock(worker_login=True)
                change = pool.submit(mapping_change)
                assert wait_for_lock()
                assert not change.done()
            finally:
                tx.rollback()
            complete.result(timeout=5)
            change.result(timeout=5)
    finally:
        if tx.is_active:
            tx.rollback()
        blocker.close()
    with admin.connect() as db:
        assert db.scalar(text("SELECT status FROM document_index_jobs WHERE id=:job"), p) == "completed"
        assert db.scalar(text("SELECT count(*) FROM document_chunks WHERE document_version_id=:ver"), p) == 1
    with pytest.raises(DBAPIError):
        finish(worker, p["job"], lease["token"], p["gen"], [chunk()])


def test_membership_deletion_rejects_inflight_completion(setup_job):
    admin, worker, p = setup_job
    lease = claim(worker, p["job"])
    with admin.begin() as db:
        db.execute(text("DELETE FROM memberships WHERE tenant_id=:tenant AND user_id=:user"), p)
    with pytest.raises(DBAPIError):
        finish(worker, p["job"], lease["token"], p["gen"], [chunk()])
    with admin.connect() as db:
        assert db.scalar(text("SELECT count(*) FROM document_chunks WHERE document_version_id=:ver"), p) == 0


def test_worker_cannot_list_or_claim_existing_other_tenant_job(setup_job):
    admin, worker, _ = setup_job
    tenant, user, doc, ver, gen, job = (uuid4() for _ in range(6))
    p = {"tenant": tenant, "user": user, "doc": doc, "ver": ver, "job": job,
         "email": f"{user}@example.invalid", "key": f"{tenant}/{doc}/{ver}/{gen}.pdf"}
    with admin.begin() as db:
        db.execute(text("INSERT INTO tenants (id,name) VALUES (:tenant,'synthetic-other')"), p)
        db.execute(text("INSERT INTO users (id,email,password_hash) VALUES (:user,:email,'synthetic')"), p)
        db.execute(text("INSERT INTO memberships (tenant_id,user_id,role) VALUES (:tenant,:user,'staff')"), p)
        db.execute(text("INSERT INTO documents (id,tenant_id,title,owner_id) VALUES (:doc,:tenant,'synthetic',:user)"), p)
        db.execute(text("INSERT INTO document_user_acl (tenant_id,document_id,user_id) VALUES (:tenant,:doc,:user)"), p)
        db.execute(text("""INSERT INTO document_versions
            (id,tenant_id,document_id,version,active_storage_key,sha256,storage_status)
            VALUES (:ver,:tenant,:doc,1,:key,:digest,'stored')"""), {**p, "digest": "b" * 64})
        db.execute(text("INSERT INTO document_index_jobs (id,tenant_id,document_version_id) VALUES (:job,:tenant,:ver)"), p)
    with worker.connect() as db:
        assert job not in db.execute(text("SELECT * FROM index_worker.candidates()")).scalars().all()
    assert claim(worker, job) is None
    with admin.connect() as db:
        assert db.scalar(text("SELECT status FROM document_index_jobs WHERE id=:job"), p) == "pending"
