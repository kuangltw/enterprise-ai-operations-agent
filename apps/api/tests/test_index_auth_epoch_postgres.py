"""隔離原型：授權世代不可因撤權、重授或 rollback 而沿用。"""

import os
import secrets
from pathlib import Path
from uuid import uuid4

import pytest
import psycopg
from sqlalchemy import create_engine, text
from sqlalchemy.exc import DBAPIError

pytestmark = pytest.mark.skipif(
    os.getenv("RUN_INDEX_AUTH_EPOCH_ISOLATED_TESTS") != "1",
    reason="需要明確啟用一次性隔離 PostgreSQL",
)


@pytest.mark.parametrize("kind", ["set", "alter_system", "trigger", "schema_create", "unexpected_trigger", "disabled_fk", "write_all"])
def test_epoch_preflight_rejects_replica_and_source_trigger_bypass(kind):
    """需在一次性 0012 資料庫、且尚未安裝原型時執行。"""
    engine = create_engine(os.environ["DATABASE_URL"])
    assert engine.url.host == "db" and engine.url.database == "registry_head"
    sql = Path("migrations/versions/0013_index_auth_epoch.sql").read_text(encoding="utf-8")
    role = "unsafe_epoch_" + secrets.token_hex(8)
    with engine.connect() as db:
        tx = db.begin()
        try:
            assert db.scalar(text("SELECT to_regnamespace('index_auth_epoch')")) is None
            db.exec_driver_sql(f"CREATE ROLE {role} LOGIN")
            db.exec_driver_sql(f"GRANT agent_runtime TO {role}")
            if kind == "set":
                db.exec_driver_sql(f"GRANT SET ON PARAMETER session_replication_role TO {role}")
            elif kind == "alter_system":
                db.exec_driver_sql(f"GRANT ALTER SYSTEM ON PARAMETER session_replication_role TO {role}")
            elif kind == "trigger":
                db.exec_driver_sql(f"GRANT TRIGGER ON public.users TO {role}")
            elif kind == "schema_create":
                db.exec_driver_sql(f"GRANT CREATE ON SCHEMA public TO {role}")
            elif kind == "write_all":
                db.exec_driver_sql(f"GRANT pg_write_all_data TO {role}")
            elif kind == "unexpected_trigger":
                db.exec_driver_sql("""CREATE FUNCTION public.epoch_override_test() RETURNS trigger
                    LANGUAGE plpgsql AS $$ BEGIN NEW := jsonb_populate_record(NEW,
                    jsonb_build_object('auth_epoch',to_jsonb(OLD)->'auth_epoch')); RETURN NEW; END $$""")
                db.exec_driver_sql("""CREATE TRIGGER z_epoch_override_test BEFORE UPDATE ON public.users
                    FOR EACH ROW EXECUTE FUNCTION public.epoch_override_test()""")
            else:
                db.exec_driver_sql("ALTER TABLE public.document_user_acl DISABLE TRIGGER ALL")
            nested = db.begin_nested()
            with pytest.raises(psycopg.Error) as exc:
                db.connection.driver_connection.execute(sql)
            assert ("登入角色可竄改 epoch" if kind == "write_all" else "epoch 原型的權限") in str(exc.value)
            nested.rollback()
            assert db.scalar(text("SELECT to_regnamespace('index_auth_epoch')")) is None
        finally:
            tx.rollback()
    engine.dispose()


def test_epoch_preflight_rejects_nologin_role_with_live_backend():
    """停用 LOGIN 不會終止既有連線；仍須檢查該角色的權限閉包。"""
    engine = create_engine(os.environ["DATABASE_URL"])
    assert engine.url.host == "db" and engine.url.database == "registry_head"
    sql = Path("migrations/versions/0013_index_auth_epoch.sql").read_text(encoding="utf-8")
    role, password = "old_epoch_" + secrets.token_hex(8), secrets.token_hex(24)
    with engine.begin() as db:
        db.exec_driver_sql(f"CREATE ROLE {role} LOGIN PASSWORD '{password}'")
        db.exec_driver_sql(f"GRANT SET ON PARAMETER session_replication_role TO {role}")
    old_engine = create_engine(engine.url.set(username=role, password=password))
    try:
        with old_engine.connect() as old:
            old.execute(text("SELECT 1"))
            with engine.begin() as db:
                db.exec_driver_sql(f"ALTER ROLE {role} NOLOGIN")
            with engine.connect() as db:
                tx = db.begin()
                try:
                    with pytest.raises(psycopg.Error) as exc:
                        db.connection.driver_connection.execute(sql)
                    assert "epoch 原型的權限" in str(exc.value)
                finally:
                    tx.rollback()
    finally:
        old_engine.dispose()
        engine.dispose()


def test_epoch_preflight_rejects_live_replica_session_after_revocation():
    """REVOKE 與 NOLOGIN 不會重設既有 session，必須先排空連線。"""
    engine = create_engine(os.environ["DATABASE_URL"])
    assert engine.url.host == "db" and engine.url.database == "registry_head"
    sql = Path("migrations/versions/0013_index_auth_epoch.sql").read_text(encoding="utf-8")
    role, password = "replica_epoch_" + secrets.token_hex(8), secrets.token_hex(24)
    with engine.begin() as db:
        db.exec_driver_sql(f"CREATE ROLE {role} LOGIN PASSWORD '{password}'")
        db.exec_driver_sql(f"GRANT SET ON PARAMETER session_replication_role TO {role}")
    old_engine = create_engine(engine.url.set(username=role, password=password))
    try:
        with old_engine.connect() as old:
            old.exec_driver_sql("SET session_replication_role = replica")
            old.commit()
            with engine.begin() as db:
                db.exec_driver_sql(f"REVOKE SET ON PARAMETER session_replication_role FROM {role}")
                db.exec_driver_sql(f"ALTER ROLE {role} NOLOGIN")
                assert not db.scalar(text("SELECT has_parameter_privilege(:role,'session_replication_role','SET')"),
                                     {"role": role})
            assert old.scalar(text("SELECT current_setting('session_replication_role')")) == "replica"
            with engine.connect() as db:
                tx = db.begin()
                try:
                    with pytest.raises(psycopg.Error) as exc:
                        db.connection.driver_connection.execute(sql)
                    assert "epoch 原型的權限" in str(exc.value)
                finally:
                    tx.rollback()
    finally:
        old_engine.dispose()
        engine.dispose()


@pytest.mark.parametrize("route", ["direct", "indirect"])
@pytest.mark.parametrize("privilege", ["replica_set", "source_trigger", "history_write"])
def test_epoch_preflight_rejects_admin_only_privilege_path(route, privilege):
    """ADMIN 可自授開啟 SET/INHERIT；即使目前 USAGE、SET 均不可達也必須拒絕。"""
    engine = create_engine(os.environ["DATABASE_URL"])
    assert engine.url.host == "db" and engine.url.database == "registry_head"
    sql = Path("migrations/versions/0013_index_auth_epoch.sql").read_text(encoding="utf-8")
    suffix = secrets.token_hex(8)
    login, group, bridge = f"epoch_login_{suffix}", f"epoch_group_{suffix}", f"epoch_bridge_{suffix}"
    with engine.connect() as db:
        tx = db.begin()
        try:
            assert db.scalar(text("SELECT to_regnamespace('index_auth_epoch')")) is None
            db.exec_driver_sql(f"CREATE ROLE {login} LOGIN")
            db.exec_driver_sql(f"CREATE ROLE {group} NOLOGIN")
            db.exec_driver_sql(f"GRANT agent_runtime TO {login}")
            if privilege == "replica_set":
                db.exec_driver_sql(f"GRANT SET ON PARAMETER session_replication_role TO {group}")
            elif privilege == "source_trigger":
                db.exec_driver_sql(f"GRANT TRIGGER ON public.users TO {group}")
            else:
                db.exec_driver_sql(f"GRANT pg_write_all_data TO {group}")
            if route == "indirect":
                db.exec_driver_sql(f"CREATE ROLE {bridge} NOLOGIN")
                db.exec_driver_sql(f"GRANT {group} TO {bridge} WITH INHERIT FALSE, SET FALSE, ADMIN TRUE")
                db.exec_driver_sql(f"GRANT {bridge} TO {login} WITH INHERIT FALSE, SET FALSE, ADMIN TRUE")
            else:
                db.exec_driver_sql(f"GRANT {group} TO {login} WITH INHERIT FALSE, SET FALSE, ADMIN TRUE")
            flags = db.execute(text("""SELECT pg_has_role(:login,:group,'MEMBER'),
              pg_has_role(:login,:group,'USAGE'),pg_has_role(:login,:group,'SET')"""),
              {"login": login, "group": group}).one()
            assert flags == (True, False, False)
            nested = db.begin_nested()
            with pytest.raises(psycopg.Error) as exc:
                db.connection.driver_connection.execute(sql)
            expected = "登入角色可竄改 epoch" if privilege == "history_write" else "epoch 原型的權限"
            assert expected in str(exc.value)
            nested.rollback()
            assert db.scalar(text("SELECT to_regnamespace('index_auth_epoch')")) is None
        finally:
            tx.rollback()
    engine.dispose()


@pytest.fixture(scope="module")
def admin():
    engine = create_engine(os.environ["DATABASE_URL"])
    assert engine.url.host == "db" and engine.url.database == "registry_head"
    sql = Path("migrations/versions/0013_index_auth_epoch.sql").read_text(encoding="utf-8")
    with engine.begin() as db:
        assert db.scalar(text("SELECT version_num FROM alembic_version")) == "0012_upload_recovery"
        p = {"tenant": uuid4(), "user": uuid4(), "doc": uuid4()}
        p["email"] = f"{p['user']}@example.invalid"
        db.execute(text("INSERT INTO tenants(id,name) VALUES (:tenant,'synthetic-backfill')"), p)
        db.execute(text("INSERT INTO users(id,email,password_hash) VALUES (:user,:email,'synthetic')"), p)
        db.execute(text("INSERT INTO memberships(tenant_id,user_id,role) VALUES (:tenant,:user,'staff')"), p)
        db.execute(text("INSERT INTO documents(id,tenant_id,title,owner_id) VALUES (:doc,:tenant,'synthetic',:user)"), p)
        db.execute(text("INSERT INTO document_user_acl(tenant_id,document_id,user_id) VALUES (:tenant,:doc,:user)"), p)
        # 無參數傳遞給 psycopg；SQL 的 PostgreSQL format(%I) 不是驅動程式佔位符。
        db.connection.driver_connection.execute(sql)
        populated = epochs(db, p)
        assert len(set(populated)) == 5 and all(value > 0 for value in populated)
        assert db.scalar(text("SELECT count(*) FROM index_auth_epoch.history WHERE value=ANY(:values)"),
                         {"values": list(populated)}) == 5
    yield engine
    engine.dispose()


@pytest.fixture
def records(admin):
    p = {"tenant": uuid4(), "user": uuid4(), "doc": uuid4()}
    p["email"] = f"{p['user']}@example.invalid"
    with admin.begin() as db:
        db.execute(text("INSERT INTO tenants(id,name) VALUES (:tenant,'synthetic')"), p)
        db.execute(text("INSERT INTO users(id,email,password_hash) VALUES (:user,:email,'synthetic')"), p)
        db.execute(text("INSERT INTO memberships(tenant_id,user_id,role) VALUES (:tenant,:user,'staff')"), p)
        db.execute(text("INSERT INTO documents(id,tenant_id,title,owner_id) VALUES (:doc,:tenant,'synthetic',:user)"), p)
        db.execute(text("INSERT INTO document_user_acl(tenant_id,document_id,user_id) VALUES (:tenant,:doc,:user)"), p)
    return p


def epochs(db, p):
    return tuple(db.scalar(text(sql), p) for sql in (
        "SELECT auth_epoch FROM users WHERE id=:user",
        "SELECT auth_epoch FROM tenants WHERE id=:tenant",
        "SELECT auth_epoch FROM memberships WHERE (tenant_id,user_id)=(:tenant,:user)",
        "SELECT auth_epoch FROM documents WHERE (tenant_id,id)=(:tenant,:doc)",
        "SELECT auth_epoch FROM document_user_acl WHERE (tenant_id,document_id,user_id)=(:tenant,:doc,:user)",
    ))


@pytest.mark.parametrize("table,identity,change,restore,index", [
    ("users", "id=:user", "status='disabled'", "status='active'", 0),
    ("tenants", "id=:tenant", "status='suspended'", "status='active'", 1),
    ("memberships", "(tenant_id,user_id)=(:tenant,:user)", "role='viewer'", "role='staff'", 2),
    ("documents", "(tenant_id,id)=(:tenant,:doc)", "status='deleted'", "status='active'", 3),
])
def test_authorization_update_then_restore_does_not_reuse_epoch(admin, records, table, identity, change, restore, index):
    with admin.begin() as db:
        before = epochs(db, records)[index]
        db.execute(text(f"UPDATE {table} SET {change} WHERE {identity}"), records)
        changed = epochs(db, records)[index]
        db.execute(text(f"UPDATE {table} SET {restore} WHERE {identity}"), records)
        restored = epochs(db, records)[index]
        assert before < changed < restored


def test_membership_revoke_cascades_acl_and_regrant_has_new_epochs(admin, records):
    with admin.begin() as db:
        before = epochs(db, records)
        db.execute(text("DELETE FROM memberships WHERE (tenant_id,user_id)=(:tenant,:user)"), records)
        assert epochs(db, records)[2] is None and epochs(db, records)[4] is None
        db.execute(text("INSERT INTO memberships(tenant_id,user_id,role) VALUES (:tenant,:user,'staff')"), records)
        db.execute(text("INSERT INTO document_user_acl(tenant_id,document_id,user_id) VALUES (:tenant,:doc,:user)"), records)
        after = epochs(db, records)
        assert after[2] > before[2] and after[4] > before[4]


def test_delete_and_recreate_identity_never_reuses_epoch(admin, records):
    with admin.begin() as db:
        before = epochs(db, records)
        db.execute(text("DELETE FROM documents WHERE (tenant_id,id)=(:tenant,:doc)"), records)
        db.execute(text("DELETE FROM memberships WHERE (tenant_id,user_id)=(:tenant,:user)"), records)
        db.execute(text("DELETE FROM users WHERE id=:user"), records)
        db.execute(text("DELETE FROM tenants WHERE id=:tenant"), records)
        db.execute(text("INSERT INTO tenants(id,name) VALUES (:tenant,'synthetic')"), records)
        db.execute(text("INSERT INTO users(id,email,password_hash) VALUES (:user,:email,'synthetic')"), records)
        db.execute(text("INSERT INTO memberships(tenant_id,user_id,role) VALUES (:tenant,:user,'staff')"), records)
        db.execute(text("INSERT INTO documents(id,tenant_id,title,owner_id) VALUES (:doc,:tenant,'synthetic',:user)"), records)
        db.execute(text("INSERT INTO document_user_acl(tenant_id,document_id,user_id) VALUES (:tenant,:doc,:user)"), records)
        after = epochs(db, records)
        assert all(new > old for old, new in zip(before, after))
        assert db.scalar(text("SELECT count(*) FROM index_auth_epoch.history WHERE value=ANY(:values)"),
                         {"values": list(before)}) == 5


def test_rollback_restores_row_but_does_not_reuse_issued_sequence(admin, records):
    with admin.connect() as db:
        original = epochs(db, records)[2]
        db.rollback()
        tx = db.begin()
        issued = db.scalar(text("UPDATE memberships SET role='viewer' WHERE (tenant_id,user_id)=(:tenant,:user) RETURNING auth_epoch"), records)
        tx.rollback()
        assert epochs(db, records)[2] == original
        assert db.scalar(text("SELECT count(*) FROM index_auth_epoch.history WHERE value=:value"), {"value": issued}) == 0
        db.rollback()
        with db.begin():
            next_value = db.scalar(text("UPDATE memberships SET role='viewer' WHERE (tenant_id,user_id)=(:tenant,:user) RETURNING auth_epoch"), records)
            assert next_value > issued > original


def test_supplied_epoch_is_replaced_on_insert_and_update(admin):
    user = uuid4()
    p = {"user": user, "email": f"{user}@example.invalid"}
    with admin.begin() as db:
        original = db.scalar(text("INSERT INTO users(id,email,password_hash,auth_epoch) VALUES (:user,:email,'synthetic',1) RETURNING auth_epoch"), p)
        updated = db.scalar(text("UPDATE users SET auth_epoch=1 WHERE id=:user RETURNING auth_epoch"), p)
        assert original != 1 and updated > original


def test_runtime_cannot_access_sequence_history_or_disable_trigger(admin, records):
    name, password = "epoch_" + secrets.token_hex(8), secrets.token_hex(24)
    with admin.begin() as db:
        db.exec_driver_sql(f"CREATE ROLE {name} LOGIN PASSWORD '{password}' IN ROLE agent_runtime")
    runtime = create_engine(admin.url.set(username=name, password=password))
    try:
        with runtime.begin() as db:
            old = epochs(db, records)[2]
            db.execute(text("UPDATE memberships SET role='viewer' WHERE (tenant_id,user_id)=(:tenant,:user)"), records)
            assert epochs(db, records)[2] > old
        for statement in (
            "SELECT nextval('index_auth_epoch.values_seq')",
            "INSERT INTO index_auth_epoch.history(value) VALUES (1)",
            "TRUNCATE index_auth_epoch.history",
            "ALTER TABLE public.memberships DISABLE TRIGGER auth_epoch_assign",
            "SET session_replication_role = replica",
        ):
            with pytest.raises(DBAPIError), runtime.begin() as db:
                db.execute(text(statement))
    finally:
        runtime.dispose()


def test_trigger_and_sequence_ownership_are_restricted(admin):
    with admin.connect() as db:
        assert db.scalar(text("""SELECT pg_get_userbyid(proowner) FROM pg_proc
            WHERE oid='index_auth_epoch.assign_epoch()'::regprocedure AND prosecdef""")) == "agent_auth_epoch_owner"
        assert db.scalar(text("SELECT pg_get_userbyid(relowner) FROM pg_class WHERE oid='index_auth_epoch.values_seq'::regclass")) == "agent_auth_epoch_owner"
        assert not db.scalar(text("SELECT has_sequence_privilege('agent_runtime','index_auth_epoch.values_seq','USAGE,UPDATE')"))
        assert not db.scalar(text("SELECT has_table_privilege('agent_runtime','index_auth_epoch.history','INSERT,UPDATE,DELETE,TRUNCATE')"))
        assert not db.scalar(text("SELECT has_function_privilege('agent_runtime','index_auth_epoch.assign_epoch()','EXECUTE')"))
        assert not db.scalar(text("SELECT has_schema_privilege('agent_runtime','index_auth_epoch','USAGE,CREATE')"))
        assert db.execute(text("SELECT cycle,cache_size FROM pg_sequences WHERE schemaname='index_auth_epoch' AND sequencename='values_seq'")).one() == (False, 1)
        assert db.scalar(text("""SELECT count(*) FROM pg_trigger WHERE tgname='auth_epoch_assign'
            AND tgrelid IN ('public.users'::regclass,'public.tenants'::regclass,
              'public.memberships'::regclass,'public.documents'::regclass,'public.document_user_acl'::regclass)
            AND tgenabled='A'""")) == 5


def test_replica_mode_keeps_epoch_trigger_but_disables_fk_cascade(admin, records):
    """僅以隔離 superuser 證明 ALWAYS 不是允許服務取得 replica 的充分理由。"""
    with admin.connect() as db:
        tx = db.begin()
        try:
            before = epochs(db, records)[2]
            db.exec_driver_sql("SET LOCAL session_replication_role = replica")
            db.execute(text("UPDATE memberships SET role='viewer' WHERE (tenant_id,user_id)=(:tenant,:user)"), records)
            assert epochs(db, records)[2] > before
            db.execute(text("DELETE FROM memberships WHERE (tenant_id,user_id)=(:tenant,:user)"), records)
            assert epochs(db, records)[4] is not None
        finally:
            tx.rollback()
    with admin.connect() as db:
        assert epochs(db, records)[2] is not None and epochs(db, records)[4] is not None
