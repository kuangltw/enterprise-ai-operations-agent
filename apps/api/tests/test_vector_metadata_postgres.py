"""0017 靜態中繼資料：只在一次性、已升級至 0016 的 PostgreSQL 執行。"""
import os
from pathlib import Path

import psycopg
import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import DBAPIError

pytestmark = pytest.mark.skipif(
    os.getenv("RUN_VECTOR_METADATA_ISOLATED_TESTS") != "1",
    reason="需要明確啟用一次性 0016 PostgreSQL",
)
SQL = Path("migrations/versions/0017_vector_metadata.sql").read_text(encoding="utf-8")


@pytest.fixture
def db():
    engine = create_engine(os.environ["DATABASE_URL"])
    assert engine.url.host == "db" and engine.url.database == "registry_head"
    with engine.connect() as connection:
        tx = connection.begin()
        try:
            assert connection.scalar(text("SELECT version_num FROM alembic_version")) == "0016_index_cancel_lease"
            yield connection
        finally:
            tx.rollback()
    engine.dispose()


def test_migration_creates_locked_down_metadata_and_always_triggers(db):
    db.connection.driver_connection.execute(SQL)
    assert db.scalar(text("SELECT count(*) FROM pg_trigger WHERE tgrelid IN "
                          "('vector_index.grants'::regclass, 'vector_index.jobs'::regclass) "
                          "AND NOT tgisinternal AND tgenabled = 'A'")) == 4
    for role in ("agent_runtime", "agent_index_broker", "agent_index_writer"):
        assert not db.scalar(text("SELECT has_schema_privilege(:r, 'vector_index', 'USAGE')"), {"r": role})
        assert not db.scalar(text("SELECT has_table_privilege(:r, 'vector_index.grants', 'SELECT')"), {"r": role})


@pytest.mark.parametrize("drift", ["default_acl", "inherited_global_read"])
def test_migration_rejects_unexpected_privileges(db, drift):
    db.exec_driver_sql("CREATE ROLE vector_metadata_probe NOLOGIN")
    if drift == "default_acl":
        db.exec_driver_sql("ALTER DEFAULT PRIVILEGES GRANT SELECT ON TABLES TO vector_metadata_probe")
    else:
        db.exec_driver_sql("GRANT pg_read_all_data TO vector_metadata_probe")
    nested = db.begin_nested()
    try:
        with pytest.raises(psycopg.Error):
            db.connection.driver_connection.execute(SQL)
    finally:
        nested.rollback()
    assert db.scalar(text("SELECT to_regnamespace('vector_index')")) is None

@pytest.fixture
def completed_source():
    """經既有 upload 契約產生來源；僅供拋棄式資料庫。"""
    import secrets
    from uuid import uuid4
    from test_index_auth_consume_postgres import _create_accepted_job, _create_service_login

    engine = create_engine(os.environ["DATABASE_URL"])
    assert engine.url.host == "db" and engine.url.database == "registry_head"
    p = {key: uuid4() for key in ("tenant", "user", "session", "request")}
    p["email"] = f"{p['user']}@example.invalid"
    login, password = "vector_rt_" + secrets.token_hex(6), secrets.token_hex(24)
    with engine.begin() as conn:
        conn.execute(text("INSERT INTO tenants(id,name) VALUES (:tenant,'synthetic')"), p)
        conn.execute(text("INSERT INTO users(id,email,password_hash) VALUES (:user,:email,'synthetic')"), p)
        conn.execute(text("INSERT INTO memberships(tenant_id,user_id,role) VALUES (:tenant,:user,'staff')"), p)
        conn.execute(text("INSERT INTO sessions(id,user_id,expires_at) VALUES (:session,:user,clock_timestamp()+interval '1 hour')"), p)
        conn.exec_driver_sql(f"CREATE ROLE {login} LOGIN PASSWORD '{password}' IN ROLE agent_runtime")
        _, _, binding = _create_service_login(conn, p["tenant"], "index_broker")
    runtime = create_engine(engine.url.set(username=login, password=password))
    job = _create_accepted_job(engine, runtime, p)
    runtime.dispose()
    with engine.begin() as conn:
        conn.execute(text("""UPDATE public.document_index_jobs SET status='completed',
            lease_token=:token, lease_generation=:generation, lease_binding_id=:binding,
            lease_expires_at=clock_timestamp()+interval '1 hour', completion_hash=:digest
            WHERE id=:job"""), {"token": uuid4(), "generation": uuid4(), "binding": binding,
                                "digest": "a" * 64, "job": job["job_id"]})
        row = conn.execute(text("SELECT * FROM index_auth_grant.accepted WHERE job_id=:job"),
                           {"job": job["job_id"]}).mappings().one()
        source = dict(row)
    engine.dispose()
    return source


def test_source_constraints_deduplication_and_state_transitions(completed_source, db):
    from uuid import uuid4

    db.connection.driver_connection.execute(SQL)
    p = dict(completed_source, id=uuid4(), request=uuid4(), digest="a" * 64, model="b" * 64)
    insert = text("""INSERT INTO vector_index.grants
      (tenant_id,id,request_id,kind,source_parse_job_id,version_id,source_completion_hash,model_spec_hash,
       user_epoch,tenant_epoch,membership_epoch,document_epoch,acl_epoch)
      VALUES (:tenant_id,:id,:request,'initial',:job_id,:version_id,:digest,:model,
       :user_epoch,:tenant_epoch,:membership_epoch,:document_epoch,:acl_epoch)""")
    db.execute(insert, p)

    def reject(statement, values, state, constraint=None, message=None):
        nested = db.begin_nested()
        try:
            with pytest.raises(DBAPIError) as exc:
                db.execute(statement, values)
            assert exc.value.orig.sqlstate == state
            if constraint is not None:
                assert exc.value.orig.diag.constraint_name == constraint
            if message is not None:
                assert message in str(exc.value.orig)
        finally:
            nested.rollback()

    reject(insert, {**p, "id": uuid4(), "request": uuid4()}, "23505", "vector_initial_once")
    reject(insert, {**p, "id": uuid4(), "model": "d" * 64}, "23505", "grants_tenant_id_request_id_key")
    rebuild_insert = text(str(insert).replace("'initial'", "'rebuild'"))
    rebuild = {**p, "id": uuid4(), "request": uuid4()}
    db.execute(rebuild_insert, rebuild)
    db.execute(rebuild_insert, {**rebuild, "id": uuid4(), "request": uuid4()})
    # 換一個合法模型摘要，確保失敗來自來源或 epoch FK，而非 initial 去重。
    base = {**p, "id": uuid4(), "request": uuid4(), "model": "d" * 64}
    def fk_name(columns):
        return db.scalar(text("SELECT conname FROM pg_constraint WHERE conrelid='vector_index.grants'::regclass "
                              "AND contype='f' AND pg_get_constraintdef(oid) LIKE :prefix"),
                         {"prefix": f"FOREIGN KEY ({columns})%"})

    source_fk = fk_name("source_parse_job_id, tenant_id, version_id, source_status, source_completion_hash")
    epoch_fk = fk_name("user_epoch")
    assert source_fk and epoch_fk
    for changes in ({"tenant_id": uuid4()}, {"version_id": uuid4()}, {"digest": "c" * 64}):
        reject(insert, {**base, **changes}, "23503", source_fk)
    # 不存在的工作可能先被任一來源 FK 拒絕；故分別辨識該兩個 FK。
    accepted_fk = fk_name("source_parse_job_id")
    nested = db.begin_nested()
    try:
        with pytest.raises(DBAPIError) as exc:
            db.execute(insert, {**base, "job_id": uuid4()})
        assert exc.value.orig.sqlstate == "23503"
        assert exc.value.orig.diag.constraint_name in (accepted_fk, source_fk)
    finally:
        nested.rollback()
    reject(insert, {**base, "user_epoch": -1}, "23503", epoch_fk)
    reject(insert, {**base, "model": "B" * 64}, "23514", "grants_model_spec_hash_check")
    reject(text("UPDATE public.document_index_jobs SET completion_hash=:digest WHERE id=:job_id"),
           {**p, "digest": "c" * 64}, "23503", source_fk)
    reject(text("UPDATE public.document_index_jobs SET status='processing', completion_hash=NULL WHERE id=:job_id"),
           p, "23503", source_fk)
    job = {"tenant": p["tenant_id"], "grant": p["id"], "id": uuid4()}
    db.execute(text("INSERT INTO vector_index.jobs(tenant_id,id,grant_id) VALUES (:tenant,:id,:grant)"), job)
    job_insert = text("INSERT INTO vector_index.jobs(tenant_id,id,grant_id) VALUES (:tenant,:id,:grant)")
    reject(job_insert, {**job, "id": uuid4()}, "23505", "jobs_tenant_id_grant_id_key")
    reject(job_insert, {**job, "tenant": uuid4(), "id": uuid4()}, "23503", "jobs_tenant_id_grant_id_fkey")
    reject(text("INSERT INTO vector_index.jobs(tenant_id,id,grant_id,status,revoked_at,revoke_reason) VALUES (:tenant,:id,:grant,'revoked',clock_timestamp(),'cancelled')"), {**job, "id": uuid4()}, "P0001", message="必須以 pending 建立")
    reject(text("UPDATE vector_index.grants SET model_spec_hash=:model WHERE tenant_id=:tenant"), {**job, "model": "c" * 64}, "P0001", message="授權不可變更")
    reject(text("DELETE FROM vector_index.jobs WHERE tenant_id=:tenant"), job, "P0001", message="僅允許撤銷")
    reject(text("UPDATE vector_index.jobs SET status='revoked', revoked_at=clock_timestamp(), revoke_reason='bad' WHERE tenant_id=:tenant"), job, "23514", "jobs_check")
    reject(text("UPDATE vector_index.jobs SET status='revoked', revoked_at=clock_timestamp() WHERE tenant_id=:tenant"), job, "23514", "jobs_check")
    reject(text("UPDATE vector_index.jobs SET status='revoked', revoked_at=created_at-interval '1 second', revoke_reason='cancelled' WHERE tenant_id=:tenant"), job, "23514", "jobs_check")
    for field, value in (("id", uuid4()), ("tenant_id", uuid4()),
                         ("grant_id", rebuild["id"])):
        reject(text(f"UPDATE vector_index.jobs SET status='revoked', revoked_at=clock_timestamp(), "
                    f"revoke_reason='cancelled', {field}=:new_value WHERE tenant_id=:tenant"),
               {**job, "new_value": value}, "P0001", message="僅允許撤銷")
    reject(text("UPDATE vector_index.jobs SET status='revoked', revoked_at=clock_timestamp(), "
                "revoke_reason='cancelled', created_at=created_at-interval '1 second' WHERE tenant_id=:tenant"),
           job, "P0001", message="僅允許撤銷")
    db.execute(text("UPDATE vector_index.jobs SET status='revoked', revoked_at=clock_timestamp(), revoke_reason='cancelled' WHERE tenant_id=:tenant"), job)
    reject(text("UPDATE vector_index.jobs SET status='pending', revoked_at=NULL, revoke_reason=NULL WHERE tenant_id=:tenant"), job, "P0001", message="僅允許撤銷")
    db.exec_driver_sql("SET LOCAL session_replication_role = replica")
    reject(text("DELETE FROM vector_index.grants WHERE tenant_id=:tenant"), job, "P0001", message="授權不可變更")
    reject(text("TRUNCATE vector_index.jobs"), {}, "P0001", message="僅允許撤銷")
    reject(text("TRUNCATE vector_index.grants, vector_index.jobs"), {}, "P0001", message="授權不可變更")
