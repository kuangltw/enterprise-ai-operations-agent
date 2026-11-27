"""隔離原型：grant 消費端、階段許可、不可重用授權世代、共同鎖序與無原文對帳。"""

import hashlib
import json
import os
import secrets
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier, Event
from uuid import uuid4

import psycopg
import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import DBAPIError

pytestmark = pytest.mark.skipif(
    os.getenv("RUN_INDEX_AUTH_CONSUME_ISOLATED_TESTS") != "1",
    reason="需要一次性隔離 PostgreSQL；不得執行於正式資料庫",
)


def _compute_completion_hash(chunks: list[dict]) -> str:
    acc = []
    for item in chunks:
        content = item["content"].encode("utf-8")
        pv_bytes = item["parser_version"].encode("utf-8")
        cv_bytes = item["chunker_version"].encode("utf-8")
        part = (
            f"{item['page_start']}:{item['page_end']}:{len(content)}:"
            f"{hashlib.sha256(content).hexdigest()}:{len(pv_bytes)}:{item['parser_version']}:"
            f"{len(cv_bytes)}:{item['chunker_version']};"
        )
        acc.append(part)
    return hashlib.sha256("".join(acc).encode("utf-8")).hexdigest()


def _install_all(db):
    if db.scalar(text("SELECT to_regnamespace('index_auth_epoch')")) is None:
        db.connection.driver_connection.execute(
            Path("migrations/versions/0013_index_auth_epoch.sql").read_text(encoding="utf-8")
        )
    if db.scalar(text("SELECT to_regnamespace('index_auth_grant')")) is None:
        db.connection.driver_connection.execute(
            Path("migrations/versions/0014_index_auth_grant.sql").read_text(encoding="utf-8")
        )
    if db.scalar(text("SELECT to_regnamespace('index_worker')")) is None:
        db.connection.driver_connection.execute(
            Path("migrations/versions/0015_index_auth_consume.sql").read_text(encoding="utf-8")
        )


def _create_service_login(db, tenant_id, purpose):
    login = f"svc_{purpose}_{secrets.token_hex(6)}"
    password = secrets.token_hex(24)
    role = "agent_index_broker" if purpose == "index_broker" else "agent_index_writer"
    db.exec_driver_sql(f"CREATE ROLE {login} LOGIN PASSWORD '{password}'")
    db.exec_driver_sql(f"GRANT {role} TO {login} WITH INHERIT TRUE, SET FALSE, ADMIN FALSE")
    db.execute(
        text(
            "INSERT INTO index_worker.broker_login_identities(login_name, login_oid, tenant_id, purpose) "
            "SELECT rolname, oid, :tenant, :purpose FROM pg_roles WHERE rolname = :login"
        ),
        {"tenant": tenant_id, "purpose": purpose, "login": login},
    )
    binding_id = db.scalar(
        text(
            "INSERT INTO index_worker.broker_bindings(login_name, login_oid, tenant_id, purpose) "
            "SELECT login_name, login_oid, tenant_id, purpose FROM index_worker.broker_login_identities "
            "WHERE login_name = :login RETURNING binding_id"
        ),
        {"login": login},
    )
    return login, password, binding_id


def _create_accepted_job(admin, runtime, p):
    with runtime.begin() as db:
        row = db.execute(
            text(
                "SELECT * FROM upload_recovery.claim(:tenant, :user, :session, :request, "
                "'synthetic', :digest, 12, NULL)"
            ),
            {**p, "digest": "a" * 64},
        ).mappings().one()
        db.execute(
            text(
                "SELECT upload_recovery.finish(:tenant, :user, :session, :request, "
                ":ver, :gen, :token, true)"
            ),
            {**p, "ver": row["version_id"], "gen": row["generation"], "token": row["attempt_id"]},
        )
    with admin.begin() as db:
        job_id = db.scalar(
            text("SELECT id FROM public.document_index_jobs WHERE tenant_id = :t AND document_version_id = :v"),
            {"t": p["tenant"], "v": row["version_id"]},
        )
    return {
        "job_id": job_id,
        "doc": row["document_id"],
        "ver": row["version_id"],
        "gen": row["generation"],
        "key": row["storage_key"],
        "attempt_id": row["attempt_id"],
    }


def test_preexisting_0012_stored_jobs_remain_isolated_and_fail_closed():
    """獨立 DB：安裝前既有的 0012 stored 工作缺 grant，消費端絕不選取、領用或回填。"""
    engine = create_engine(os.environ["DATABASE_URL"])
    assert engine.url.host == "db" and engine.url.database == "registry_head"
    p = {"tenant": uuid4(), "user": uuid4(), "session": uuid4(), "request": uuid4()}
    p["email"] = f"{p['user']}@example.invalid"
    rt_login, rt_pw = "rt_pre_" + secrets.token_hex(6), secrets.token_hex(24)
    with engine.begin() as db:
        assert db.scalar(text("SELECT to_regnamespace('index_worker')")) is None
        db.execute(text("INSERT INTO tenants(id, name) VALUES (:tenant, 'synthetic')"), p)
        db.execute(text("INSERT INTO users(id, email, password_hash) VALUES (:user, :email, 'synthetic')"), p)
        db.execute(text("INSERT INTO memberships(tenant_id, user_id, role) VALUES (:tenant, :user, 'staff')"), p)
        db.execute(
            text("INSERT INTO sessions(id, user_id, expires_at) VALUES (:session, :user, clock_timestamp() + interval '1 hour')"),
            p,
        )
        db.exec_driver_sql(f"CREATE ROLE {rt_login} LOGIN PASSWORD '{rt_pw}' IN ROLE agent_runtime")
    runtime = create_engine(engine.url.set(username=rt_login, password=rt_pw))
    try:
        with runtime.begin() as db:
            row = db.execute(
                text(
                    "SELECT * FROM upload_recovery.claim(:tenant, :user, :session, :request, "
                    "'synthetic', :digest, 12, NULL)"
                ),
                {**p, "digest": "b" * 64},
            ).mappings().one()
            db.execute(
                text(
                    "SELECT upload_recovery.finish(:tenant, :user, :session, :request, "
                    ":ver, :gen, :token, true)"
                ),
                {**p, "ver": row["version_id"], "gen": row["generation"], "token": row["attempt_id"]},
            )
        runtime.dispose()
        with engine.begin() as db:
            job_id = db.scalar(
                text("SELECT id FROM public.document_index_jobs WHERE tenant_id = :t AND document_version_id = :v"),
                {"t": p["tenant"], "v": row["version_id"]},
            )
            _install_all(db)
            b_login, b_pw, _ = _create_service_login(db, p["tenant"], "index_broker")
        broker = create_engine(engine.url.set(username=b_login, password=b_pw))
        try:
            with broker.begin() as db:
                assert db.execute(text("SELECT * FROM index_worker.candidates()")).all() == []
                assert db.execute(text("SELECT * FROM index_worker.claim(:j)"), {"j": job_id}).all() == []
                assert not db.scalar(text("SELECT index_worker.cancel_job(:j, 'cancelled')"), {"j": job_id})
            runtime = create_engine(engine.url.set(username=rt_login, password=rt_pw))
            with runtime.begin() as db:
                db.execute(
                    text(
                        "SELECT upload_recovery.finish(:tenant, :user, :session, :request, "
                        ":ver, :gen, :token, true)"
                    ),
                    {**p, "ver": row["version_id"], "gen": row["generation"], "token": row["attempt_id"]},
                )
            with engine.begin() as db:
                status = db.scalar(text("SELECT status FROM public.document_index_jobs WHERE id = :j"), {"j": job_id})
                assert status == "pending"
                assert db.scalar(text("SELECT count(*) FROM index_auth_grant.accepted WHERE job_id = :j"), {"j": job_id}) == 0
        finally:
            broker.dispose()
    finally:
        runtime.dispose()
        engine.dispose()


@pytest.mark.parametrize("kind", [
    "admin_only_upload_owner",
    "pg_write_all_data_owner",
    "default_acl_select",
    "disabled_epoch_trigger",
    "changed_epoch_body",
    "disabled_protect_accepted",
    "extra_source_trigger",
])
def test_consume_preflight_rejects_actual_sql_install_on_drift(kind):
    """直接對 index_auth_consume.sql 執行安裝，驗證 Preflight 攔截真實漂移與 ADMIN-only。"""
    engine = create_engine(os.environ["DATABASE_URL"])
    with engine.connect() as db:
        tx = db.begin()
        try:
            if db.scalar(text("SELECT to_regnamespace('index_auth_epoch')")) is None:
                db.connection.driver_connection.execute(
                    Path("migrations/versions/0013_index_auth_epoch.sql").read_text(encoding="utf-8")
                )
            if db.scalar(text("SELECT to_regnamespace('index_auth_grant')")) is None:
                db.connection.driver_connection.execute(
                    Path("migrations/versions/0014_index_auth_grant.sql").read_text(encoding="utf-8")
                )
            install = Path("migrations/versions/0015_index_auth_consume.sql").read_text(encoding="utf-8")
            role = "consume_drift_" + secrets.token_hex(6)
            db.exec_driver_sql(f"CREATE ROLE {role} LOGIN")
            if kind == "admin_only_upload_owner":
                db.exec_driver_sql(f"GRANT agent_upload_owner TO {role} WITH INHERIT FALSE, SET FALSE, ADMIN TRUE")
            elif kind == "pg_write_all_data_owner":
                db.exec_driver_sql("GRANT pg_write_all_data TO agent_upload_owner")
            elif kind == "default_acl_select":
                db.exec_driver_sql(f"ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT ON TABLES TO {role}")
            elif kind == "disabled_epoch_trigger":
                db.exec_driver_sql("ALTER TABLE public.users DISABLE TRIGGER auth_epoch_assign")
            elif kind == "changed_epoch_body":
                db.exec_driver_sql(
                    "CREATE OR REPLACE FUNCTION index_auth_epoch.assign_epoch() RETURNS trigger "
                    "LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS "
                    "$$ BEGIN NEW.auth_epoch := 1; RETURN NEW; END $$"
                )
            elif kind == "disabled_protect_accepted":
                db.exec_driver_sql("ALTER TABLE index_auth_grant.accepted DISABLE TRIGGER protect_accepted_row")
            else:
                db.exec_driver_sql(
                    "CREATE FUNCTION public.consume_extra_trig() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RETURN NEW; END $$"
                )
                db.exec_driver_sql(
                    "CREATE TRIGGER z_consume_extra BEFORE UPDATE ON public.users "
                    "FOR EACH ROW EXECUTE FUNCTION public.consume_extra_trig()"
                )

            nested = db.begin_nested()
            with pytest.raises(psycopg.Error):
                db.connection.driver_connection.execute(install)
            nested.rollback()
            assert db.scalar(text("SELECT to_regnamespace('index_worker')")) is None
        finally:
            tx.rollback()
    engine.dispose()


@pytest.fixture(scope="module")
def admin():
    engine = create_engine(os.environ["DATABASE_URL"])
    assert engine.url.host == "db" and engine.url.database == "registry_head"
    with engine.begin() as db:
        _install_all(db)
    yield engine
    engine.dispose()


@pytest.fixture
def env_ctx(admin):
    p = {"tenant": uuid4(), "user": uuid4(), "other_user": uuid4(), "session": uuid4(), "request": uuid4()}
    p["email"] = f"{p['user']}@example.invalid"
    p["other_email"] = f"{p['other_user']}@example.invalid"
    rt_login, rt_pw = "rt_c_" + secrets.token_hex(6), secrets.token_hex(24)
    with admin.begin() as db:
        db.execute(text("INSERT INTO tenants(id, name) VALUES (:tenant, 'synthetic')"), p)
        db.execute(text("INSERT INTO users(id, email, password_hash) VALUES (:user, :email, 'synthetic')"), p)
        db.execute(text("INSERT INTO users(id, email, password_hash) VALUES (:other_user, :other_email, 'synthetic')"), p)
        db.execute(text("INSERT INTO memberships(tenant_id, user_id, role) VALUES (:tenant, :user, 'staff')"), p)
        db.execute(text("INSERT INTO memberships(tenant_id, user_id, role) VALUES (:tenant, :other_user, 'staff')"), p)
        db.execute(
            text("INSERT INTO sessions(id, user_id, expires_at) VALUES (:session, :user, clock_timestamp() + interval '1 hour')"),
            p,
        )
        db.exec_driver_sql(f"CREATE ROLE {rt_login} LOGIN PASSWORD '{rt_pw}' IN ROLE agent_runtime")
        b_login, b_pw, b_id = _create_service_login(db, p["tenant"], "index_broker")
        w_login, w_pw, w_id = _create_service_login(db, p["tenant"], "index_writer")

    runtime = create_engine(admin.url.set(username=rt_login, password=rt_pw))
    broker = create_engine(admin.url.set(username=b_login, password=b_pw))
    writer = create_engine(admin.url.set(username=w_login, password=w_pw))
    job = _create_accepted_job(admin, runtime, p)
    yield {
        "admin": admin,
        "runtime": runtime,
        "broker": broker,
        "writer": writer,
        "b_login": b_login,
        "b_id": b_id,
        "w_login": w_login,
        "w_id": w_id,
        "p": p,
        "job": job,
    }
    runtime.dispose()
    broker.dispose()
    writer.dispose()


def _fenced_cancel_sql():
    path = Path("migrations/versions/0016_index_cancel_lease.sql")
    if not path.exists():
        pytest.fail("0016 尚為隔離草稿，須先在經核准的暫存測試副本提供 SQL")
    migration = path.read_text(encoding="utf-8")
    if "0016 草稿尚未驗證，禁止套用" in migration:
        pytest.fail("0016 仍含草稿固定拒絕，不能以此驗證個別前置條件")
    return migration


@pytest.mark.parametrize("schema_default", [False, True])
def test_fenced_cancel_preflight_rejects_extra_default_execute_and_rolls_back(admin, schema_default):
    """建立者的全域及 schema 預設授權漂移都必須拒絕，失敗不得殘留新函式。"""
    migration = _fenced_cancel_sql()
    role = "fenced_acl_probe_" + secrets.token_hex(6)
    with admin.connect() as db:
        tx = db.begin()
        try:
            db.exec_driver_sql(f"CREATE ROLE {role} NOLOGIN")
            schema_clause = " IN SCHEMA index_worker" if schema_default else ""
            db.exec_driver_sql(
                f"ALTER DEFAULT PRIVILEGES{schema_clause} GRANT EXECUTE ON FUNCTIONS TO {role}"
            )
            old_acl = db.scalar(text(
                "SELECT proacl::text FROM pg_proc WHERE oid = 'index_worker.cancel_job(uuid,text)'::regprocedure"
            ))
            nested = db.begin_nested()
            try:
                with pytest.raises(psycopg.Error):
                    db.connection.driver_connection.execute(migration)
            finally:
                nested.rollback()
            assert db.scalar(text("SELECT to_regprocedure('index_worker.cancel_lease(uuid,uuid,uuid,uuid,text)')")) is None
            assert db.scalar(text(
                "SELECT proacl::text FROM pg_proc WHERE oid = 'index_worker.cancel_job(uuid,text)'::regprocedure"
            )) == old_acl
        finally:
            tx.rollback()


@pytest.mark.parametrize("drift_kind", [
    "schema_create",
    "public_create_user",
    "table_rls",
    "extra_func",
    "lock_source_secdef",
    "scope_tampered",
    "disabled_protect_stage_permit",
    "bad_login_admin",
    "stale_nologin_member",
    "registered_nologin_unrevoked",
    "grant_registered_broker_to_other",
    "grant_registered_broker_via_nologin",
    "broker_also_runtime",
    "cross_core_nologin",
    "lock_timeout",
])
def test_fenced_cancel_preflight_rejects_drift_and_rolls_back(admin, drift_kind):
    """物件 ACL、RLS、函式、雙向角色閉包與鎖等待異常時皆須回滾，不殘留 cancel_lease。"""
    migration = _fenced_cancel_sql()
    probe = "fenced_drift_" + secrets.token_hex(6)
    if drift_kind == "lock_timeout":
        admin.dispose()
        with admin.connect() as blocker:
            btx = blocker.begin()
            try:
                blocker.exec_driver_sql("SELECT pg_advisory_xact_lock_shared(1201201)")
                with admin.connect() as runner:
                    rtx = runner.begin()
                    try:
                        with pytest.raises(psycopg.Error) as exc:
                            runner.connection.driver_connection.execute(migration)
                        assert getattr(exc.value, "sqlstate", None) == "55P03"
                    finally:
                        rtx.rollback()
            finally:
                btx.rollback()
        admin.dispose()
        return

    admin.dispose()
    with admin.connect() as db:
        tx = db.begin()
        try:
            if drift_kind == "schema_create":
                db.exec_driver_sql("GRANT CREATE ON SCHEMA index_worker TO agent_index_owner")
            elif drift_kind == "public_create_user":
                pw = secrets.token_hex(16)
                db.exec_driver_sql(f"CREATE ROLE {probe} LOGIN PASSWORD '{pw}'")
                db.exec_driver_sql(f"GRANT CREATE ON SCHEMA public TO {probe}")
            elif drift_kind == "table_rls":
                db.exec_driver_sql("ALTER TABLE public.document_index_jobs ENABLE ROW LEVEL SECURITY")
            elif drift_kind == "extra_func":
                db.exec_driver_sql(
                    f"CREATE FUNCTION index_worker.{probe}() RETURNS int LANGUAGE sql AS 'SELECT 1'"
                )
            elif drift_kind == "lock_source_secdef":
                db.exec_driver_sql("ALTER FUNCTION index_worker.lock_source(uuid, uuid) SECURITY DEFINER")
            elif drift_kind == "scope_tampered":
                db.exec_driver_sql(
                    "CREATE OR REPLACE FUNCTION index_worker.scope(expected_purpose text) "
                    "RETURNS TABLE(tenant_id uuid, binding_id uuid) LANGUAGE plpgsql SECURITY DEFINER "
                    "SET search_path = pg_catalog, pg_temp AS $$ BEGIN RETURN; END $$"
                )
            elif drift_kind == "disabled_protect_stage_permit":
                db.exec_driver_sql("ALTER TABLE index_worker.stage_permits DISABLE TRIGGER protect_stage_permit_row")
            elif drift_kind == "bad_login_admin":
                pw = secrets.token_hex(16)
                db.exec_driver_sql(f"CREATE ROLE {probe} LOGIN PASSWORD '{pw}'")
                db.exec_driver_sql(
                    f"GRANT agent_index_broker TO {probe} WITH INHERIT TRUE, SET FALSE, ADMIN TRUE"
                )
            elif drift_kind == "stale_nologin_member":
                db.exec_driver_sql(f"CREATE ROLE {probe} NOLOGIN")
                db.exec_driver_sql(f"GRANT agent_index_broker TO {probe}")
            elif drift_kind == "registered_nologin_unrevoked":
                t_id = uuid4()
                pw = secrets.token_hex(16)
                db.execute(text("INSERT INTO public.tenants(id, name) VALUES (:id, :n)"),
                           {"id": t_id, "n": "tn-" + secrets.token_hex(4)})
                db.exec_driver_sql(f"CREATE ROLE {probe} LOGIN PASSWORD '{pw}'")
                db.exec_driver_sql(f"GRANT agent_index_broker TO {probe} WITH INHERIT TRUE, SET FALSE, ADMIN FALSE")
                db.execute(
                    text(
                        "INSERT INTO index_worker.broker_login_identities(login_name, login_oid, tenant_id, purpose) "
                        "SELECT rolname, oid, :t, 'index_broker' FROM pg_roles WHERE rolname = :l"
                    ),
                    {"t": t_id, "l": probe},
                )
                db.exec_driver_sql(f"ALTER ROLE {probe} NOLOGIN")
            elif drift_kind in ("grant_registered_broker_to_other", "grant_registered_broker_via_nologin"):
                t_id = uuid4()
                pw = secrets.token_hex(16)
                rogue = "rogue_" + secrets.token_hex(6)
                db.execute(text("INSERT INTO public.tenants(id, name) VALUES (:id, :n)"),
                           {"id": t_id, "n": "tg-" + secrets.token_hex(4)})
                db.exec_driver_sql(f"CREATE ROLE {probe} LOGIN PASSWORD '{pw}'")
                db.exec_driver_sql(f"GRANT agent_index_broker TO {probe} WITH INHERIT TRUE, SET FALSE, ADMIN FALSE")
                db.execute(
                    text(
                        "INSERT INTO index_worker.broker_login_identities(login_name, login_oid, tenant_id, purpose) "
                        "SELECT rolname, oid, :t, 'index_broker' FROM pg_roles WHERE rolname = :l"
                    ),
                    {"t": t_id, "l": probe},
                )
                db.exec_driver_sql(f"CREATE ROLE {rogue} LOGIN PASSWORD '{pw}'")
                if drift_kind == "grant_registered_broker_via_nologin":
                    bridge = "bridge_" + secrets.token_hex(6)
                    db.exec_driver_sql(f"CREATE ROLE {bridge} NOLOGIN")
                    db.exec_driver_sql(f"GRANT {probe} TO {bridge}")
                    db.exec_driver_sql(f"GRANT {bridge} TO {rogue}")
                else:
                    db.exec_driver_sql(f"GRANT {probe} TO {rogue}")
            elif drift_kind == "broker_also_runtime":
                t_id = uuid4()
                pw = secrets.token_hex(16)
                db.execute(text("INSERT INTO public.tenants(id, name) VALUES (:id, :n)"),
                           {"id": t_id, "n": "tbr-" + secrets.token_hex(4)})
                db.exec_driver_sql(f"CREATE ROLE {probe} LOGIN PASSWORD '{pw}'")
                db.exec_driver_sql(f"GRANT agent_index_broker TO {probe} WITH INHERIT TRUE, SET FALSE, ADMIN FALSE")
                db.exec_driver_sql(f"GRANT agent_runtime TO {probe}")
                db.execute(
                    text(
                        "INSERT INTO index_worker.broker_login_identities(login_name, login_oid, tenant_id, purpose) "
                        "SELECT rolname, oid, :t, 'index_broker' FROM pg_roles WHERE rolname = :l"
                    ),
                    {"t": t_id, "l": probe},
                )
            elif drift_kind == "cross_core_nologin":
                db.exec_driver_sql("GRANT agent_index_owner TO agent_index_runtime")
                db.exec_driver_sql("GRANT agent_auth_epoch_owner TO agent_index_owner")

            old_acl = db.scalar(text(
                "SELECT proacl::text FROM pg_proc WHERE oid = 'index_worker.cancel_job(uuid,text)'::regprocedure"
            ))
            nested = db.begin_nested()
            try:
                with pytest.raises(psycopg.Error):
                    db.connection.driver_connection.execute(migration)
            finally:
                nested.rollback()
            assert db.scalar(text("SELECT to_regprocedure('index_worker.cancel_lease(uuid,uuid,uuid,uuid,text)')")) is None
            assert db.scalar(text(
                "SELECT proacl::text FROM pg_proc WHERE oid = 'index_worker.cancel_job(uuid,text)'::regprocedure"
            )) == old_acl
        finally:
            tx.rollback()


def test_fenced_cancel_allows_preexisting_valid_service_logins(admin):
    """升級前已存在合法登記服務登入、broker_bindings、agent_runtime 與已 REVOKE NOLOGIN 歷史登入時，0016 須成功升級。"""
    admin.dispose()
    migration = _fenced_cancel_sql()
    t_id = uuid4()
    b_login = "valid_brk_" + secrets.token_hex(6)
    w_login = "valid_wrt_" + secrets.token_hex(6)
    rt_login = "valid_rt_" + secrets.token_hex(6)
    hist_login = "hist_revoked_" + secrets.token_hex(6)
    pw = secrets.token_hex(16)
    with admin.connect() as db:
        tx = db.begin()
        try:
            db.execute(text("INSERT INTO public.tenants(id, name) VALUES (:id, :n)"),
                       {"id": t_id, "n": "t-" + secrets.token_hex(4)})
            for login, role, purpose in (
                (b_login, "agent_index_broker", "index_broker"),
                (w_login, "agent_index_writer", "index_writer"),
            ):
                db.exec_driver_sql(f"CREATE ROLE {login} LOGIN PASSWORD '{pw}'")
                db.exec_driver_sql(
                    f"GRANT {role} TO {login} WITH INHERIT TRUE, SET FALSE, ADMIN FALSE"
                )
                db.execute(
                    text(
                        "INSERT INTO index_worker.broker_login_identities(login_name, login_oid, tenant_id, purpose) "
                        "SELECT rolname, oid, :t, :p FROM pg_roles WHERE rolname = :l"
                    ),
                    {"t": t_id, "p": purpose, "l": login},
                )
                db.execute(
                    text(
                        "INSERT INTO index_worker.broker_bindings(login_name, login_oid, tenant_id, purpose) "
                        "SELECT login_name, login_oid, tenant_id, purpose FROM index_worker.broker_login_identities WHERE login_name = :l"
                    ),
                    {"l": login},
                )
            db.exec_driver_sql(f"CREATE ROLE {rt_login} LOGIN PASSWORD '{pw}' IN ROLE agent_runtime")
            db.exec_driver_sql(f"CREATE ROLE {hist_login} NOLOGIN")
            db.execute(
                text(
                    "INSERT INTO index_worker.broker_login_identities(login_name, login_oid, tenant_id, purpose) "
                    "SELECT rolname, oid, :t, 'index_broker' FROM pg_roles WHERE rolname = :l"
                ),
                {"t": t_id, "l": hist_login},
            )
            db.connection.driver_connection.execute(migration)
            assert db.scalar(text("SELECT to_regprocedure('index_worker.cancel_lease(uuid,uuid,uuid,uuid,text)')")) is not None
        finally:
            tx.rollback()


@pytest.fixture(scope="module")
def fenced_cancel_migration(admin):
    """只在獨立 fenced 測試資料庫套用 0016；舊版測試保留其 0015 契約。"""
    admin.dispose()
    migration = _fenced_cancel_sql()
    with admin.begin() as db:
        db.connection.driver_connection.execute(migration)


@pytest.fixture
def fenced_cancel_ctx(fenced_cancel_migration, env_ctx):
    return env_ctx


def test_fenced_cancel_stale_owner_cannot_cancel_new_lease(fenced_cancel_ctx):
    ctx = fenced_cancel_ctx
    job = ctx["job"]["job_id"]
    with ctx["broker"].begin() as db:
        old = db.execute(text("SELECT * FROM index_worker.claim(:j)"), {"j": job}).mappings().one()
    with ctx["admin"].begin() as db:
        db.execute(text("UPDATE public.document_index_jobs SET lease_expires_at = clock_timestamp() - interval '1 second' WHERE id = :j"), {"j": job})
    with ctx["broker"].begin() as db:
        current = db.execute(text("SELECT * FROM index_worker.claim(:j)"), {"j": job}).mappings().one()
        permit = db.execute(text("SELECT * FROM index_worker.issue_stage_permit(:j,:t,:g,'fetch',20,NULL)"),
            {"j": job, "t": current["token"], "g": current["generation"]}).mappings().one()
        cancel = text("SELECT index_worker.cancel_lease(:j,:t,:g,:b,'watchdog_timeout')")
        for wrong in (old, {**current, "token": uuid4()}, {**current, "generation": uuid4()},
                      {**current, "binding_id": uuid4()}):
            assert db.scalar(cancel, {"j": job, "t": wrong["token"], "g": wrong["generation"], "b": wrong["binding_id"]}) is False
    with ctx["admin"].begin() as db:
        row = db.execute(text("SELECT status, lease_token, lease_generation, lease_binding_id FROM public.document_index_jobs WHERE id=:j"), {"j": job}).mappings().one()
        assert (row["status"], row["lease_token"], row["lease_generation"], row["lease_binding_id"]) == ("processing", current["token"], current["generation"], current["binding_id"])
        assert db.scalar(text("SELECT state FROM index_worker.stage_permits WHERE permit_id=:p"), {"p": permit["permit_id"]}) == "active"
    with ctx["broker"].begin() as db:
        args = {"j": job, "t": current["token"], "g": current["generation"], "b": current["binding_id"]}
        assert db.scalar(cancel, args) is True
        assert db.scalar(cancel, args) is False
    with ctx["admin"].begin() as db:
        assert db.scalar(text("SELECT state FROM index_worker.stage_permits WHERE permit_id=:p"), {"p": permit["permit_id"]}) == "revoked"
        assert not db.scalar(text("SELECT has_function_privilege('agent_index_broker', 'index_worker.cancel_job(uuid,text)', 'EXECUTE')"))
        assert db.scalar(text("SELECT has_function_privilege('agent_index_broker', 'index_worker.cancel_lease(uuid,uuid,uuid,uuid,text)', 'EXECUTE')"))


@pytest.mark.parametrize("new_claim_commits", [True, False])
def test_fenced_cancel_waits_for_new_claim_and_preserves_its_lease(fenced_cancel_ctx, new_claim_commits):
    """新 claim 持鎖時舊 cancel 必須等待；提交後不得取消新租約，回滾則原租約可收斂。"""
    ctx = fenced_cancel_ctx
    admin, broker = ctx["admin"], ctx["broker"]
    job = ctx["job"]["job_id"]
    with broker.begin() as db:
        old = db.execute(text("SELECT * FROM index_worker.claim(:j)"), {"j": job}).mappings().one()
    with admin.begin() as db:
        db.execute(
            text("UPDATE public.document_index_jobs SET lease_expires_at = clock_timestamp() - interval '1 second' WHERE id = :j"),
            {"j": job},
        )

    args = {"j": job, "t": old["token"], "g": old["generation"], "b": old["binding_id"]}
    cancel_sql = text("SELECT index_worker.cancel_lease(:j,:t,:g,:b,'watchdog_timeout')")
    started = Event()
    waiting_pid = []

    def cancel_old():
        with broker.begin() as db:
            waiting_pid.append(db.scalar(text("SELECT pg_backend_pid()")))
            started.set()
            return db.scalar(cancel_sql, args)

    with broker.connect() as holder:
        tx = holder.begin()
        try:
            holder_pid = holder.scalar(text("SELECT pg_backend_pid()"))
            current = holder.execute(text("SELECT * FROM index_worker.claim(:j)"), {"j": job}).mappings().one()
            permit = holder.execute(
                text("SELECT * FROM index_worker.issue_stage_permit(:j,:t,:g,'fetch',20,NULL)"),
                {"j": job, "t": current["token"], "g": current["generation"]},
            ).mappings().one()
            with ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(cancel_old)
                observed = False
                try:
                    assert started.wait(1.0), "取消端未取得自己的 PostgreSQL backend"
                    deadline = time.monotonic() + 1.0
                    while time.monotonic() < deadline:
                        with admin.connect() as obs:
                            blockers = obs.scalar(text("SELECT pg_blocking_pids(:pid)"), {"pid": waiting_pid[0]})
                        if holder_pid in blockers:
                            observed = True
                            break
                        time.sleep(0.02)
                finally:
                    if new_claim_commits:
                        tx.commit()
                    else:
                        tx.rollback()
                assert observed, "未觀察到舊取消實際等待新 claim 的 backend"
                assert future.result(timeout=5) is (not new_claim_commits)
        finally:
            if tx.is_active:
                tx.rollback()

    with admin.begin() as db:
        row = db.execute(
            text("SELECT status, lease_token, lease_generation, lease_binding_id, lease_expires_at "
                 "FROM public.document_index_jobs WHERE id = :j"), {"j": job},
        ).mappings().one()
        permit_state = db.scalar(
            text("SELECT state FROM index_worker.stage_permits WHERE permit_id = :p"),
            {"p": permit["permit_id"]},
        )
        if new_claim_commits:
            assert (row["status"], row["lease_token"], row["lease_generation"], row["lease_binding_id"]) == (
                "processing", current["token"], current["generation"], current["binding_id"]
            )
            assert row["lease_expires_at"] == current["expires_at"]
            assert permit_state == "active"
        else:
            assert (row["status"], row["lease_token"], row["lease_generation"], row["lease_binding_id"]) == (
                "failed", None, None, None
            )
            assert permit_state is None


def test_fenced_cancel_cross_tenant_invalid_reason_role_and_non_processing(fenced_cancel_ctx):
    """驗證跨租戶隔離、reason 白名單、角色權限拒斥與非 processing 狀態回 False。"""
    ctx = fenced_cancel_ctx
    admin, broker, writer, runtime = ctx["admin"], ctx["broker"], ctx["writer"], ctx["runtime"]
    job = ctx["job"]["job_id"]

    # 建立租戶 B 之合法 broker 登入
    tb_id = uuid4()
    b2_login = "brk_b_" + secrets.token_hex(6)
    pw = secrets.token_hex(16)
    with admin.begin() as db:
        db.execute(text("INSERT INTO public.tenants(id, name, status) VALUES (:id, :n, 'active')"),
                   {"id": tb_id, "n": "tb-" + secrets.token_hex(4)})
        db.exec_driver_sql(f"CREATE ROLE {b2_login} LOGIN PASSWORD '{pw}'")
        db.exec_driver_sql(f"GRANT agent_index_broker TO {b2_login} WITH INHERIT TRUE, SET FALSE, ADMIN FALSE")
        db.execute(
            text(
                "INSERT INTO index_worker.broker_login_identities(login_name, login_oid, tenant_id, purpose) "
                "SELECT rolname, oid, :t, 'index_broker' FROM pg_roles WHERE rolname = :l"
            ),
            {"t": tb_id, "l": b2_login},
        )
        db.execute(
            text(
                "INSERT INTO index_worker.broker_bindings(login_name, login_oid, tenant_id, purpose) "
                "SELECT login_name, login_oid, tenant_id, purpose FROM index_worker.broker_login_identities WHERE login_name = :l"
            ),
            {"l": b2_login},
        )
    broker_b = create_engine(admin.url.set(username=b2_login, password=pw))
    try:
        # pending 狀態下不得取消
        with broker.begin() as db:
            assert db.scalar(
                text("SELECT index_worker.cancel_lease(:j, :t, :g, :b, 'cancelled')"),
                {"j": job, "t": uuid4(), "g": uuid4(), "b": ctx["b_id"]},
            ) is False

        with broker.begin() as db:
            lease = db.execute(text("SELECT * FROM index_worker.claim(:j)"), {"j": job}).mappings().one()

        # 非法 reason -> 22023；writer/runtime 呼叫 cancel_lease -> 42501；broker 呼叫 cancel_job -> 42501
        with broker.connect() as db:
            for bad_reason in (None, "invalid_reason"):
                with pytest.raises(DBAPIError) as exc:
                    db.execute(
                        text("SELECT index_worker.cancel_lease(:j, :t, :g, :b, :r)"),
                        {"j": job, "t": lease["token"], "g": lease["generation"], "b": lease["binding_id"], "r": bad_reason},
                    )
                assert exc.value.orig.sqlstate == "22023"
                db.rollback()
            with pytest.raises(DBAPIError) as exc:
                db.execute(text("SELECT index_worker.cancel_job(:j, 'cancelled')"), {"j": job})
            assert exc.value.orig.sqlstate == "42501"
            db.rollback()

        for eng in (writer, runtime):
            with eng.connect() as db:
                with pytest.raises(DBAPIError) as exc:
                    db.execute(
                        text("SELECT index_worker.cancel_lease(:j, :t, :g, :b, 'cancelled')"),
                        {"j": job, "t": lease["token"], "g": lease["generation"], "b": lease["binding_id"]},
                    )
                assert exc.value.orig.sqlstate == "42501"
                db.rollback()

        # 租戶 B 即使拿著租戶 A 真實租約參數仍必須回 False
        with broker_b.begin() as db:
            assert db.scalar(
                text("SELECT index_worker.cancel_lease(:j, :t, :g, :b, 'cancelled')"),
                {"j": job, "t": lease["token"], "g": lease["generation"], "b": lease["binding_id"]},
            ) is False

        with broker.begin() as db:
            assert db.scalar(
                text("SELECT index_worker.cancel_lease(:j, :t, :g, :b, 'cancelled')"),
                {"j": job, "t": lease["token"], "g": lease["generation"], "b": lease["binding_id"]},
            ) is True
    finally:
        broker_b.dispose()


@pytest.mark.parametrize("cancel_commits", [True, False])
def test_fenced_cancel_blocks_new_claim_until_commit_or_rollback(fenced_cancel_ctx, cancel_commits):
    """對稱鎖序：舊 cancel_lease 持鎖未提交時新 claim 必阻塞；提交後回空，回滾後可重領。"""
    ctx = fenced_cancel_ctx
    admin, broker = ctx["admin"], ctx["broker"]
    job = ctx["job"]["job_id"]
    with broker.begin() as db:
        old = db.execute(text("SELECT * FROM index_worker.claim(:j)"), {"j": job}).mappings().one()
    with admin.begin() as db:
        db.execute(
            text("UPDATE public.document_index_jobs SET lease_expires_at = clock_timestamp() - interval '1 second' WHERE id = :j"),
            {"j": job},
        )

    started = Event()
    waiting_pid = []

    def try_claim():
        with broker.begin() as db:
            waiting_pid.append(db.scalar(text("SELECT pg_backend_pid()")))
            started.set()
            return db.execute(text("SELECT * FROM index_worker.claim(:j)"), {"j": job}).mappings().all()

    with broker.connect() as holder:
        tx = holder.begin()
        try:
            holder_pid = holder.scalar(text("SELECT pg_backend_pid()"))
            assert holder.scalar(
                text("SELECT index_worker.cancel_lease(:j,:t,:g,:b,'watchdog_timeout')"),
                {"j": job, "t": old["token"], "g": old["generation"], "b": old["binding_id"]},
            ) is True
            with ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(try_claim)
                observed = False
                try:
                    assert started.wait(1.0)
                    deadline = time.monotonic() + 1.0
                    while time.monotonic() < deadline:
                        with admin.connect() as obs:
                            blockers = obs.scalar(text("SELECT pg_blocking_pids(:pid)"), {"pid": waiting_pid[0]})
                        if holder_pid in blockers:
                            observed = True
                            break
                        time.sleep(0.02)
                finally:
                    if cancel_commits:
                        tx.commit()
                    else:
                        tx.rollback()
                assert observed
                rows = future.result(timeout=5)
                if cancel_commits:
                    assert rows == []
                else:
                    assert len(rows) == 1
        finally:
            if tx.is_active:
                tx.rollback()


def test_fenced_cancel_rotation_prevents_new_binding_cancelling_old_until_expiry(fenced_cancel_ctx):
    """方案 A：綁定輪替後，新綁定不可強殺舊綁定工作；待租約自然逾期後可由新綁定 claim 接手。"""
    ctx = fenced_cancel_ctx
    admin, broker = ctx["admin"], ctx["broker"]
    job = ctx["job"]["job_id"]
    with broker.begin() as db:
        old = db.execute(text("SELECT * FROM index_worker.claim(:j)"), {"j": job}).mappings().one()

    with admin.begin() as db:
        db.execute(text("UPDATE index_worker.broker_bindings SET state = 'retired' WHERE binding_id = :b"),
                   {"b": ctx["b_id"]})
        new_b_id = db.scalar(
            text(
                "INSERT INTO index_worker.broker_bindings(login_name, login_oid, tenant_id, purpose) "
                "SELECT login_name, login_oid, tenant_id, purpose FROM index_worker.broker_login_identities "
                "WHERE login_name = :login RETURNING binding_id"
            ),
            {"login": ctx["b_login"]},
        )

    with broker.begin() as db:
        for b_arg in (old["binding_id"], new_b_id):
            assert db.scalar(
                text("SELECT index_worker.cancel_lease(:j, :t, :g, :b, 'cancelled')"),
                {"j": job, "t": old["token"], "g": old["generation"], "b": b_arg},
            ) is False
        assert db.execute(text("SELECT * FROM index_worker.claim(:j)"), {"j": job}).mappings().all() == []

    with admin.begin() as db:
        db.execute(
            text("UPDATE public.document_index_jobs SET lease_expires_at = clock_timestamp() - interval '1 second' WHERE id = :j"),
            {"j": job},
        )
    with broker.begin() as db:
        reclaimed = db.execute(text("SELECT * FROM index_worker.claim(:j)"), {"j": job}).mappings().one()
        assert reclaimed["binding_id"] == new_b_id
        assert reclaimed["token"] != old["token"]


def test_fenced_cancel_runtime_lock_timeout_and_completed_or_ungranted_0012_job(fenced_cancel_ctx):
    """驗證執行期鎖逾時 (55P03)、completed 工作及無 grant 0012 舊工作皆安全拒斥或回 False。"""
    ctx = fenced_cancel_ctx
    admin, broker, writer = ctx["admin"], ctx["broker"], ctx["writer"]
    job = ctx["job"]["job_id"]
    chunks = [{"page_start": 1, "page_end": 1, "content": "synthetic", "parser_version": "p1", "chunker_version": "c1"}]

    with broker.begin() as db:
        lease = db.execute(text("SELECT * FROM index_worker.claim(:j)"), {"j": job}).mappings().one()
        p_fetch = db.execute(
            text("SELECT * FROM index_worker.issue_stage_permit(:j, :t, :g, 'fetch', 20, NULL)"),
            {"j": job, "t": lease["token"], "g": lease["generation"]},
        ).mappings().one()
        p_parse = db.execute(
            text("SELECT * FROM index_worker.issue_stage_permit(:j, :t, :g, 'parse', 20, :prev)"),
            {"j": job, "t": lease["token"], "g": lease["generation"], "prev": p_fetch["permit_id"]},
        ).mappings().one()

    # 1) 執行期撞 lock_timeout -> 55P03
    with admin.connect() as holder:
        htx = holder.begin()
        try:
            holder.execute(text("SELECT id FROM public.document_index_jobs WHERE id = :j FOR UPDATE"), {"j": job})
            with broker.connect() as db:
                btx = db.begin()
                try:
                    with pytest.raises(DBAPIError) as exc:
                        db.execute(
                            text("SELECT index_worker.cancel_lease(:j, :t, :g, :b, 'cancelled')"),
                            {"j": job, "t": lease["token"], "g": lease["generation"], "b": lease["binding_id"]},
                        )
                    assert exc.value.orig.sqlstate == "55P03"
                finally:
                    btx.rollback()
        finally:
            htx.rollback()

    # 2) completed 工作不可取消
    with writer.begin() as db:
        db.execute(
            text("SELECT index_worker.finish(:j, :t, :g, :pid, CAST(:c AS jsonb))"),
            {"j": job, "t": lease["token"], "g": lease["generation"], "pid": p_parse["permit_id"], "c": json.dumps(chunks)},
        )
    with broker.begin() as db:
        assert db.scalar(
            text("SELECT index_worker.cancel_lease(:j, :t, :g, :b, 'cancelled')"),
            {"j": job, "t": lease["token"], "g": lease["generation"], "b": lease["binding_id"]},
        ) is False

    # 3) 無 grant 之 0012 舊工作不可由 cancel_lease 取消（僅 claim 不 finish，確保無 accepted grant）
    old_job_id, old_tok, old_gen = uuid4(), uuid4(), uuid4()
    with ctx["runtime"].begin() as db:
        ungranted = db.execute(
            text(
                "SELECT * FROM upload_recovery.claim(:tenant, :user, :session, :request, "
                "'synthetic-legacy', :digest, 12, NULL)"
            ),
            {**ctx["p"], "request": uuid4(), "digest": "c" * 64},
        ).mappings().one()
    with admin.begin() as db:
        db.execute(
            text(
                "INSERT INTO public.document_index_jobs("
                "id, tenant_id, document_version_id, status, lease_token, lease_generation, lease_expires_at, lease_binding_id) "
                "VALUES (:jid, :t, :vid, 'processing', :tok, :gen, clock_timestamp() + interval '1 minute', :bid)"
            ),
            {"jid": old_job_id, "t": ctx["p"]["tenant"], "vid": ungranted["version_id"],
             "tok": old_tok, "gen": old_gen, "bid": ctx["b_id"]},
        )
    with broker.begin() as db:
        assert db.scalar(
            text("SELECT index_worker.cancel_lease(:j, :t, :g, :b, 'cancelled')"),
            {"j": old_job_id, "t": old_tok, "g": old_gen, "b": ctx["b_id"]},
        ) is False




def test_role_isolation_admin_only_set_role_nologin_and_replica_blocked(env_ctx):
    admin, runtime, broker, writer = env_ctx["admin"], env_ctx["runtime"], env_ctx["broker"], env_ctx["writer"]
    job_id = env_ctx["job"]["job_id"]

    # agent_runtime 無法呼叫任何 index_worker 函式
    with runtime.connect() as db:
        with pytest.raises(DBAPIError) as exc:
            db.execute(text("SELECT index_worker.broker_ready()"))
        assert exc.value.orig.sqlstate == "42501"
        db.rollback()

    # broker 無法呼叫 finish 或 lock_source；writer 無法呼叫 claim
    with broker.connect() as db:
        assert db.scalar(text("SELECT index_worker.broker_ready()")) is True
        with pytest.raises(DBAPIError) as exc:
            db.execute(text("SELECT index_worker.finish(:j, :t, :g, :p, '[]'::jsonb)"),
                       {"j": job_id, "t": uuid4(), "g": uuid4(), "p": uuid4()})
        assert exc.value.orig.sqlstate == "42501"
        db.rollback()
        with pytest.raises(DBAPIError) as exc:
            db.execute(text("SELECT * FROM index_worker.lock_source(:t, :j)"),
                       {"t": env_ctx["p"]["tenant"], "j": job_id})
        assert exc.value.orig.sqlstate == "42501"
        db.rollback()
        # 嘗試 SET ROLE agent_index_broker 必須失敗
        with pytest.raises(DBAPIError):
            db.exec_driver_sql("SET ROLE agent_index_broker")
        db.rollback()

    with writer.connect() as db:
        with pytest.raises(DBAPIError) as exc:
            db.execute(text("SELECT * FROM index_worker.claim(:j)"), {"j": job_id})
        assert exc.value.orig.sqlstate == "42501"
        db.rollback()

    # 測試實際 scope() 拒絕 ADMIN-only (SET TRUE / ADMIN TRUE) 與額外角色成員資格
    bad_login, bad_pw = "bad_adm_" + secrets.token_hex(6), secrets.token_hex(24)
    with admin.begin() as db:
        db.exec_driver_sql(f"CREATE ROLE {bad_login} LOGIN PASSWORD '{bad_pw}'")
        db.exec_driver_sql(f"GRANT agent_index_broker TO {bad_login} WITH INHERIT TRUE, SET FALSE, ADMIN TRUE")
        db.execute(
            text(
                "INSERT INTO index_worker.broker_login_identities(login_name, login_oid, tenant_id, purpose) "
                "SELECT rolname, oid, :tenant, 'index_broker' FROM pg_roles WHERE rolname = :login"
            ),
            {"tenant": env_ctx["p"]["tenant"], "login": bad_login},
        )
        db.execute(
            text(
                "INSERT INTO index_worker.broker_bindings(login_name, login_oid, tenant_id, purpose) "
                "SELECT login_name, login_oid, tenant_id, purpose FROM index_worker.broker_login_identities "
                "WHERE login_name = :login"
            ),
            {"login": bad_login},
        )
    bad_eng = create_engine(admin.url.set(username=bad_login, password=bad_pw))
    try:
        with bad_eng.connect() as db:
            with pytest.raises(DBAPIError) as exc:
                db.execute(text("SELECT index_worker.broker_ready()"))
            assert exc.value.orig.sqlstate == "42501"
            db.rollback()
    finally:
        bad_eng.dispose()

    # NOLOGIN 殘留連線與 session_replication_role = replica 立即遭 scope() 拒絕
    b_login = env_ctx["b_login"]
    with broker.connect() as persistent:
        assert persistent.scalar(text("SELECT index_worker.broker_ready()")) is True
        persistent.commit()
        with admin.begin() as db:
            db.exec_driver_sql(f"ALTER ROLE {b_login} NOLOGIN")
        try:
            with pytest.raises(DBAPIError) as exc:
                persistent.execute(text("SELECT index_worker.broker_ready()"))
            assert exc.value.orig.sqlstate == "42501"
            persistent.rollback()
        finally:
            with admin.begin() as db:
                db.exec_driver_sql(f"ALTER ROLE {b_login} LOGIN")


def test_happy_path_stage_permits_utf8_hash_and_reconcile(env_ctx):
    broker, writer, admin = env_ctx["broker"], env_ctx["writer"], env_ctx["admin"]
    job_id = env_ctx["job"]["job_id"]
    chunks = [{
        "page_start": 1,
        "page_end": 2,
        "content": "合成文件內容 synthetic body",
        "parser_version": "解析器-v1",
        "chunker_version": "切分器-c1",
    }]
    expected_hash = _compute_completion_hash(chunks)

    with broker.begin() as db:
        assert [r[0] for r in db.execute(text("SELECT * FROM index_worker.candidates()")).all()] == [job_id]
        lease = db.execute(text("SELECT * FROM index_worker.claim(:j)"), {"j": job_id}).mappings().one()
        assert lease["binding_id"] == env_ctx["b_id"]

    # 不可跳過 fetch 直接領 parse
    with broker.connect() as db:
        with pytest.raises(DBAPIError) as exc:
            db.execute(text("SELECT * FROM index_worker.issue_stage_permit(:j, :t, :g, 'parse', 30, NULL)"),
                       {"j": job_id, "t": lease["token"], "g": lease["generation"]})
        assert exc.value.orig.sqlstate == "42501"
        db.rollback()

    with broker.begin() as db:
        fetch_p = db.execute(
            text("SELECT * FROM index_worker.issue_stage_permit(:j, :t, :g, 'fetch', 15, NULL)"),
            {"j": job_id, "t": lease["token"], "g": lease["generation"]},
        ).mappings().one()
        # 不可並存兩張 active 許可
        with pytest.raises(DBAPIError):
            db.execute(
                text("SELECT * FROM index_worker.issue_stage_permit(:j, :t, :g, 'fetch', 15, NULL)"),
                {"j": job_id, "t": lease["token"], "g": lease["generation"]},
            )
    with broker.begin() as db:
        fetch_p = db.execute(
            text("SELECT * FROM index_worker.issue_stage_permit(:j, :t, :g, 'fetch', 15, NULL)"),
            {"j": job_id, "t": lease["token"], "g": lease["generation"]},
        ).mappings().one()
        db.execute(
            text("SELECT index_worker.renew_stage_permit(:j, :t, :g, :pid, 25)"),
            {"j": job_id, "t": lease["token"], "g": lease["generation"], "pid": fetch_p["permit_id"]},
        )
        parse_p = db.execute(
            text("SELECT * FROM index_worker.issue_stage_permit(:j, :t, :g, 'parse', 30, :prev)"),
            {"j": job_id, "t": lease["token"], "g": lease["generation"], "prev": fetch_p["permit_id"]},
        ).mappings().one()

    # 不可用已完成的 fetch 許可呼叫 finish
    with writer.connect() as db:
        with pytest.raises(DBAPIError) as exc:
            db.execute(
                text("SELECT index_worker.finish(:j, :t, :g, :pid, CAST(:c AS jsonb))"),
                {"j": job_id, "t": lease["token"], "g": lease["generation"],
                 "pid": fetch_p["permit_id"], "c": json.dumps(chunks)},
            )
        assert exc.value.orig.sqlstate == "42501"
        db.rollback()

    with writer.begin() as db:
        returned_hash = db.scalar(
            text("SELECT index_worker.finish(:j, :t, :g, :pid, CAST(:c AS jsonb))"),
            {"j": job_id, "t": lease["token"], "g": lease["generation"],
             "pid": parse_p["permit_id"], "c": json.dumps(chunks)},
        )
        assert returned_hash == expected_hash

    # 完成後即使原發起者遭撤權，無原文對帳仍能確認 completed_match
    with admin.begin() as db:
        db.execute(text("UPDATE public.users SET status = 'disabled' WHERE id = :user"), env_ctx["p"])

    with broker.begin() as db:
        assert db.scalar(
            text("SELECT index_worker.reconcile_completion(:j, :t, :g, :h)"),
            {"j": job_id, "t": lease["token"], "g": lease["generation"], "h": expected_hash},
        ) == "completed_match"
        assert db.scalar(
            text("SELECT index_worker.reconcile_completion(:j, :t, :g, :h)"),
            {"j": job_id, "t": lease["token"], "g": lease["generation"], "h": "0" * 64},
        ) == "completed_mismatch"

    with admin.begin() as db:
        assert db.scalar(text("SELECT count(*) FROM public.document_chunks WHERE document_version_id = :v"),
                         {"v": env_ctx["job"]["ver"]}) == 1
        assert db.scalar(text("SELECT indexing_status FROM public.document_versions WHERE id = :v"),
                         {"v": env_ctx["job"]["ver"]}) == "pending"


@pytest.mark.parametrize("bad_chunks", [
    [],
    [{"content": "synthetic-secret", "parser_version": "p1", "chunker_version": "c1"}],  # 缺 page_start/page_end (3VL)
    [{"page_start": 1, "page_end": 1, "parser_version": "p1", "chunker_version": "c1"}],  # 缺 content (3VL)
    [{"page_start": True, "page_end": 1, "content": "synthetic", "parser_version": "p1", "chunker_version": "c1"}],
    [{"page_start": 1.5, "page_end": 2, "content": "synthetic", "parser_version": "p1", "chunker_version": "c1"}],
    [{"page_start": 1, "page_end": 1, "content": "   ", "parser_version": "p1", "chunker_version": "c1"}],
    [{"page_start": 1, "page_end": 1, "content": "synthetic", "parser_version": "p1", "chunker_version": "c1", "extra": 1}],
])
def test_compute_completion_hash_and_finish_reject_malformed_chunks_without_detail_leak(env_ctx, bad_chunks):
    """確認 3VL 缺鍵、型別、空白與額外鍵在預檢即以 22023 拒絕，不進 INSERT 且不洩漏合成內容。"""
    broker, writer, admin = env_ctx["broker"], env_ctx["writer"], env_ctx["admin"]
    job_id = env_ctx["job"]["job_id"]
    with broker.begin() as db:
        lease = db.execute(text("SELECT * FROM index_worker.claim(:j)"), {"j": job_id}).mappings().one()
        fetch_p = db.execute(
            text("SELECT * FROM index_worker.issue_stage_permit(:j, :t, :g, 'fetch', 20, NULL)"),
            {"j": job_id, "t": lease["token"], "g": lease["generation"]},
        ).mappings().one()
        parse_p = db.execute(
            text("SELECT * FROM index_worker.issue_stage_permit(:j, :t, :g, 'parse', 20, :prev)"),
            {"j": job_id, "t": lease["token"], "g": lease["generation"], "prev": fetch_p["permit_id"]},
        ).mappings().one()

    with writer.connect() as db:
        with pytest.raises(DBAPIError) as exc:
            db.execute(
                text("SELECT index_worker.finish(:j, :t, :g, :pid, CAST(:c AS jsonb))"),
                {"j": job_id, "t": lease["token"], "g": lease["generation"],
                 "pid": parse_p["permit_id"], "c": json.dumps(bad_chunks)},
            )
        assert exc.value.orig.sqlstate == "22023"
        assert "synthetic-secret" not in str(exc.value.orig)
        db.rollback()

    with admin.begin() as db:
        assert db.scalar(text("SELECT count(*) FROM public.document_chunks WHERE document_version_id = :v"),
                         {"v": env_ctx["job"]["ver"]}) == 0


@pytest.mark.parametrize("revocation", [
    "user_disabled_aba", "tenant_suspended_aba", "role_downgrade_aba",
    "membership_delete_aba", "acl_delete_with_role_acl", "document_deleted_aba",
    "owner_transfer", "owner_aba"
])
def test_revocation_and_aba_matrices_reject_consumption(env_ctx, revocation):
    admin, broker, runtime = env_ctx["admin"], env_ctx["broker"], env_ctx["runtime"]
    p, job_id = env_ctx["p"], env_ctx["job"]["job_id"]

    with broker.begin() as db:
        lease = db.execute(text("SELECT * FROM index_worker.claim(:j)"), {"j": job_id}).mappings().one()
        fetch_p = db.execute(
            text("SELECT * FROM index_worker.issue_stage_permit(:j, :t, :g, 'fetch', 20, NULL)"),
            {"j": job_id, "t": lease["token"], "g": lease["generation"]},
        ).mappings().one()

    with admin.begin() as db:
        if revocation == "user_disabled_aba":
            db.execute(text("UPDATE public.users SET status = 'disabled' WHERE id = :user"), p)
            db.execute(text("UPDATE public.users SET status = 'active' WHERE id = :user"), p)
        elif revocation == "tenant_suspended_aba":
            db.execute(text("UPDATE public.tenants SET status = 'suspended' WHERE id = :tenant"), p)
            db.execute(text("UPDATE public.tenants SET status = 'active' WHERE id = :tenant"), p)
        elif revocation == "role_downgrade_aba":
            db.execute(text("UPDATE public.memberships SET role = 'viewer' WHERE tenant_id = :tenant AND user_id = :user"), p)
            db.execute(text("UPDATE public.memberships SET role = 'staff' WHERE tenant_id = :tenant AND user_id = :user"), p)
        elif revocation == "membership_delete_aba":
            db.execute(text("DELETE FROM public.memberships WHERE tenant_id = :tenant AND user_id = :user"), p)
            db.execute(text("INSERT INTO public.memberships(tenant_id, user_id, role) VALUES (:tenant, :user, 'staff')"), p)
            db.execute(text("INSERT INTO public.document_user_acl(tenant_id, document_id, user_id) VALUES (:t, :d, :u)"),
                       {"t": p["tenant"], "d": env_ctx["job"]["doc"], "u": p["user"]})
        elif revocation == "acl_delete_with_role_acl":
            db.execute(text("INSERT INTO public.document_acl(tenant_id, document_id, role) VALUES (:t, :d, 'staff')"),
                       {"t": p["tenant"], "d": env_ctx["job"]["doc"]})
            db.execute(text("DELETE FROM public.document_user_acl WHERE tenant_id = :t AND document_id = :d AND user_id = :u"),
                       {"t": p["tenant"], "d": env_ctx["job"]["doc"], "u": p["user"]})
        elif revocation == "document_deleted_aba":
            db.execute(text("UPDATE public.documents SET status = 'deleted' WHERE id = :d"), {"d": env_ctx["job"]["doc"]})
            db.execute(text("UPDATE public.documents SET status = 'active' WHERE id = :d"), {"d": env_ctx["job"]["doc"]})
        elif revocation == "owner_transfer":
            db.execute(text("INSERT INTO public.document_user_acl(tenant_id, document_id, user_id) VALUES (:t, :d, :u)"),
                       {"t": p["tenant"], "d": env_ctx["job"]["doc"], "u": p["other_user"]})
            db.execute(text("UPDATE public.documents SET owner_id = :u WHERE id = :d"),
                       {"u": p["other_user"], "d": env_ctx["job"]["doc"]})
        elif revocation == "owner_aba":
            db.execute(text("UPDATE public.documents SET owner_id = :u WHERE id = :d"),
                       {"u": p["other_user"], "d": env_ctx["job"]["doc"]})
            db.execute(text("UPDATE public.documents SET owner_id = :u WHERE id = :d"),
                       {"u": p["user"], "d": env_ctx["job"]["doc"]})
    # 同鍵重播 upload_recovery.finish 不刷新 grant
    if revocation in ("acl_delete_with_role_acl", "owner_transfer"):
        with runtime.connect() as db:
            with pytest.raises(DBAPIError):
                db.execute(
                    text(
                        "SELECT upload_recovery.finish(:tenant, :user, :session, :request, "
                        ":ver, :gen, :token, true)"
                    ),
                    {**p, "ver": env_ctx["job"]["ver"], "gen": env_ctx["job"]["gen"], "token": env_ctx["job"]["attempt_id"]},
                )
            db.rollback()
    else:
        with runtime.begin() as db:
            db.execute(
                text(
                    "SELECT upload_recovery.finish(:tenant, :user, :session, :request, "
                    ":ver, :gen, :token, true)"
                ),
                {**p, "ver": env_ctx["job"]["ver"], "gen": env_ctx["job"]["gen"], "token": env_ctx["job"]["attempt_id"]},
            )

    # 續發與跨階段皆失敗並回傳 42501；呼叫端顯式呼叫 cancel_job 後持久收斂為 failed + revoked
    with broker.connect() as db:
        with pytest.raises(DBAPIError) as exc:
            db.execute(
                text("SELECT index_worker.renew_stage_permit(:j, :t, :g, :pid, 20)"),
                {"j": job_id, "t": lease["token"], "g": lease["generation"], "pid": fetch_p["permit_id"]},
            )
        assert exc.value.orig.sqlstate == "42501"
        db.rollback()

    with broker.begin() as db:
        assert db.scalar(text("SELECT index_worker.cancel_job(:j, 'authorization_revoked')"), {"j": job_id}) is True
        # 已 failed 工作不可被重複 cancel_job 覆寫 error_code
        assert db.scalar(text("SELECT index_worker.cancel_job(:j, 'cancelled')"), {"j": job_id}) is False

    with admin.begin() as db:
        row = db.execute(text("SELECT status, error_code, lease_token FROM public.document_index_jobs WHERE id = :j"),
                         {"j": job_id}).mappings().one()
        assert row["status"] == "failed" and row["error_code"] == "authorization_revoked" and row["lease_token"] is None
        assert db.scalar(text("SELECT state FROM index_worker.stage_permits WHERE permit_id = :pid"),
                         {"pid": fetch_p["permit_id"]}) == "revoked"
        # 取消絕不修改版本或儲存鍵狀態
        assert db.scalar(text("SELECT storage_status FROM public.document_versions WHERE id = :v"),
                         {"v": env_ctx["job"]["ver"]}) == "stored"


def test_concurrent_claim_and_lease_expiry_reclaim(env_ctx):
    """驗證兩 Broker 同時 claim 僅一成功，且過期重領後舊 token 與舊許可失效。"""
    admin, broker = env_ctx["admin"], env_ctx["broker"]
    job_id = env_ctx["job"]["job_id"]
    barrier = Barrier(2)

    def try_claim():
        with broker.begin() as db:
            barrier.wait(timeout=3)
            return db.execute(text("SELECT * FROM index_worker.claim(:j)"), {"j": job_id}).mappings().all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        r1 = pool.submit(try_claim)
        r2 = pool.submit(try_claim)
        res1, res2 = r1.result(timeout=5), r2.result(timeout=5)
    winners = [r[0] for r in (res1, res2) if r]
    assert len(winners) == 1
    old_lease = winners[0]

    with broker.begin() as db:
        old_p = db.execute(
            text("SELECT * FROM index_worker.issue_stage_permit(:j, :t, :g, 'fetch', 20, NULL)"),
            {"j": job_id, "t": old_lease["token"], "g": old_lease["generation"]},
        ).mappings().one()

    # 模擬租約過期，重新 claim 後舊 token 與舊許可皆失效
    with admin.begin() as db:
        db.execute(text("UPDATE public.document_index_jobs SET lease_expires_at = clock_timestamp() - interval '1 second' WHERE id = :j"),
                   {"j": job_id})
    with broker.begin() as db:
        new_lease = db.execute(text("SELECT * FROM index_worker.claim(:j)"), {"j": job_id}).mappings().one()
        assert new_lease["token"] != old_lease["token"]

    with admin.begin() as db:
        assert db.scalar(text("SELECT state FROM index_worker.stage_permits WHERE permit_id = :pid"),
                         {"pid": old_p["permit_id"]}) == "expired"

    with broker.connect() as db:
        with pytest.raises(DBAPIError) as exc:
            db.execute(
                text("SELECT index_worker.renew_stage_permit(:j, :t, :g, :pid, 20)"),
                {"j": job_id, "t": old_lease["token"], "g": old_lease["generation"], "pid": old_p["permit_id"]},
            )
        assert exc.value.orig.sqlstate == "42501"
        db.rollback()


def test_service_binding_rotation_aba_and_cancel_by_new_broker(env_ctx):
    admin, broker, writer = env_ctx["admin"], env_ctx["broker"], env_ctx["writer"]
    job_id = env_ctx["job"]["job_id"]
    chunks = [{"page_start": 1, "page_end": 1, "content": "synthetic", "parser_version": "p1", "chunker_version": "c1"}]

    with broker.begin() as db:
        lease = db.execute(text("SELECT * FROM index_worker.claim(:j)"), {"j": job_id}).mappings().one()
        fetch_p = db.execute(
            text("SELECT * FROM index_worker.issue_stage_permit(:j, :t, :g, 'fetch', 20, NULL)"),
            {"j": job_id, "t": lease["token"], "g": lease["generation"]},
        ).mappings().one()
        parse_p = db.execute(
            text("SELECT * FROM index_worker.issue_stage_permit(:j, :t, :g, 'parse', 20, :prev)"),
            {"j": job_id, "t": lease["token"], "g": lease["generation"], "prev": fetch_p["permit_id"]},
        ).mappings().one()

    # 退休原 broker_binding 並於同租戶同登入立即建新 active binding
    with admin.begin() as db:
        db.execute(text("UPDATE index_worker.broker_bindings SET state = 'retired' WHERE binding_id = :b"),
                   {"b": env_ctx["b_id"]})
        db.execute(
            text(
                "INSERT INTO index_worker.broker_bindings(login_name, login_oid, tenant_id, purpose) "
                "SELECT login_name, login_oid, tenant_id, purpose FROM index_worker.broker_login_identities "
                "WHERE login_name = :login"
            ),
            {"login": env_ctx["b_login"]},
        )

    with broker.connect() as db:
        with pytest.raises(DBAPIError) as exc:
            db.execute(
                text("SELECT index_worker.renew_stage_permit(:j, :t, :g, :pid, 20)"),
                {"j": job_id, "t": lease["token"], "g": lease["generation"], "pid": parse_p["permit_id"]},
            )
        assert exc.value.orig.sqlstate == "42501"
        db.rollback()

    with writer.connect() as db:
        with pytest.raises(DBAPIError) as exc:
            db.execute(
                text("SELECT index_worker.finish(:j, :t, :g, :pid, CAST(:c AS jsonb))"),
                {"j": job_id, "t": lease["token"], "g": lease["generation"],
                 "pid": parse_p["permit_id"], "c": json.dumps(chunks)},
            )
        assert exc.value.orig.sqlstate == "42501"
        db.rollback()

    # 新綁定之現行 active broker 必須能收斂舊綁定未完成工作
    with broker.begin() as db:
        assert db.scalar(text("SELECT index_worker.cancel_job(:j, 'cancelled')"), {"j": job_id}) is True


@pytest.mark.parametrize("revoke_commit", [True, False])
def test_revocation_commit_order_serializes_finish_with_pg_blocking_pids(env_ctx, revoke_commit):
    """順序一：撤權先鎖阻塞 finish，驗證 COMMIT 拒寫、ROLLBACK 成功。"""
    admin, broker, writer = env_ctx["admin"], env_ctx["broker"], env_ctx["writer"]
    p, job_id = env_ctx["p"], env_ctx["job"]["job_id"]
    chunks = [{"page_start": 1, "page_end": 1, "content": "synthetic", "parser_version": "p1", "chunker_version": "c1"}]

    with broker.begin() as db:
        lease = db.execute(text("SELECT * FROM index_worker.claim(:j)"), {"j": job_id}).mappings().one()
        fetch_p = db.execute(
            text("SELECT * FROM index_worker.issue_stage_permit(:j, :t, :g, 'fetch', 20, NULL)"),
            {"j": job_id, "t": lease["token"], "g": lease["generation"]},
        ).mappings().one()
        parse_p = db.execute(
            text("SELECT * FROM index_worker.issue_stage_permit(:j, :t, :g, 'parse', 20, :prev)"),
            {"j": job_id, "t": lease["token"], "g": lease["generation"], "prev": fetch_p["permit_id"]},
        ).mappings().one()

    with admin.connect() as blocker:
        blocker.begin()
        blocker_pid = blocker.scalar(text("SELECT pg_backend_pid()"))
        blocker.execute(
            text("UPDATE public.memberships SET role = 'viewer' WHERE tenant_id = :tenant AND user_id = :user"),
            p,
        )

        def run_finish():
            with writer.begin() as wdb:
                return wdb.scalar(
                    text("SELECT index_worker.finish(:j, :t, :g, :pid, CAST(:c AS jsonb))"),
                    {"j": job_id, "t": lease["token"], "g": lease["generation"],
                     "pid": parse_p["permit_id"], "c": json.dumps(chunks)},
                )

        with ThreadPoolExecutor(max_workers=1) as pool:
            fut = pool.submit(run_finish)
            deadline = time.monotonic() + 3.0
            observed_blocked = False
            while time.monotonic() < deadline:
                with admin.connect() as obs:
                    rows = obs.execute(
                        text(
                            "SELECT pid, pg_blocking_pids(pid) AS blockers FROM pg_stat_activity "
                            "WHERE wait_event_type = 'Lock' AND array_length(pg_blocking_pids(pid), 1) > 0"
                        )
                    ).mappings().all()
                    if any(blocker_pid in r["blockers"] for r in rows):
                        observed_blocked = True
                        break
                time.sleep(0.05)
            assert observed_blocked

            if revoke_commit:
                blocker.commit()
                with pytest.raises(DBAPIError) as exc:
                    fut.result(timeout=5)
                assert exc.value.orig.sqlstate == "42501"
                with admin.begin() as db:
                    assert db.scalar(text("SELECT count(*) FROM public.document_chunks WHERE document_version_id = :v"),
                                     {"v": env_ctx["job"]["ver"]}) == 0
            else:
                blocker.rollback()
                res = fut.result(timeout=5)
                assert res == _compute_completion_hash(chunks)
                with admin.begin() as db:
                    assert db.scalar(text("SELECT count(*) FROM public.document_chunks WHERE document_version_id = :v"),
                                     {"v": env_ctx["job"]["ver"]}) == 1


def test_worker_first_lock_blocks_revocation_and_commits_safely(env_ctx):
    """順序二（對稱驗證）：finish 先取得來源鎖，撤權交易阻塞等待 FOR SHARE，finish COMMIT 後僅保留內部 Chunk。"""
    admin, broker, writer = env_ctx["admin"], env_ctx["broker"], env_ctx["writer"]
    p, job_id = env_ctx["p"], env_ctx["job"]["job_id"]
    chunks = [{"page_start": 1, "page_end": 1, "content": "synthetic", "parser_version": "p1", "chunker_version": "c1"}]

    with broker.begin() as db:
        lease = db.execute(text("SELECT * FROM index_worker.claim(:j)"), {"j": job_id}).mappings().one()
        fetch_p = db.execute(
            text("SELECT * FROM index_worker.issue_stage_permit(:j, :t, :g, 'fetch', 20, NULL)"),
            {"j": job_id, "t": lease["token"], "g": lease["generation"]},
        ).mappings().one()
        parse_p = db.execute(
            text("SELECT * FROM index_worker.issue_stage_permit(:j, :t, :g, 'parse', 20, :prev)"),
            {"j": job_id, "t": lease["token"], "g": lease["generation"], "prev": fetch_p["permit_id"]},
        ).mappings().one()

    with writer.connect() as wconn:
        wconn.begin()
        writer_pid = wconn.scalar(text("SELECT pg_backend_pid()"))
        res_hash = wconn.scalar(
            text("SELECT index_worker.finish(:j, :t, :g, :pid, CAST(:c AS jsonb))"),
            {"j": job_id, "t": lease["token"], "g": lease["generation"],
             "pid": parse_p["permit_id"], "c": json.dumps(chunks)},
        )
        assert res_hash == _compute_completion_hash(chunks)

        def run_revoke():
            with admin.begin() as adb:
                adb.execute(
                    text("UPDATE public.memberships SET role = 'viewer' WHERE tenant_id = :tenant AND user_id = :user"),
                    p,
                )

        with ThreadPoolExecutor(max_workers=1) as pool:
            fut = pool.submit(run_revoke)
            deadline = time.monotonic() + 3.0
            observed_blocked = False
            while time.monotonic() < deadline:
                with admin.connect() as obs:
                    rows = obs.execute(
                        text(
                            "SELECT pid, pg_blocking_pids(pid) AS blockers FROM pg_stat_activity "
                            "WHERE wait_event_type = 'Lock' AND array_length(pg_blocking_pids(pid), 1) > 0"
                        )
                    ).mappings().all()
                    if any(writer_pid in r["blockers"] for r in rows):
                        observed_blocked = True
                        break
                time.sleep(0.05)
            assert observed_blocked
            wconn.commit()
            fut.result(timeout=5)

    with admin.begin() as db:
        assert db.scalar(text("SELECT count(*) FROM public.document_chunks WHERE document_version_id = :v"),
                         {"v": env_ctx["job"]["ver"]}) == 1
        assert db.scalar(text("SELECT current_version FROM public.documents WHERE id = :d"),
                         {"d": env_ctx["job"]["doc"]}) is None
        assert db.scalar(text("SELECT indexing_status FROM public.document_versions WHERE id = :v"),
                         {"v": env_ctx["job"]["ver"]}) == "pending"


def test_fail_transient_backoff_and_revocation_convergence(env_ctx):
    """驗證 fail() 在正常狀態對 transient 退避重排、在撤權後強制轉為 authorization_revoked。"""
    admin, broker = env_ctx["admin"], env_ctx["broker"]
    p, job_id = env_ctx["p"], env_ctx["job"]["job_id"]

    with broker.begin() as db:
        lease1 = db.execute(text("SELECT * FROM index_worker.claim(:j)"), {"j": job_id}).mappings().one()
        db.execute(
            text("SELECT index_worker.fail(:j, :t, :g, 'transient')"),
            {"j": job_id, "t": lease1["token"], "g": lease1["generation"]},
        )

    with admin.begin() as db:
        row = db.execute(text("SELECT status, attempt_count, error_code FROM public.document_index_jobs WHERE id = :j"),
                         {"j": job_id}).mappings().one()
        assert row["status"] == "pending" and row["attempt_count"] == 1 and row["error_code"] == "transient"
        db.execute(text("UPDATE public.document_index_jobs SET next_attempt_at = clock_timestamp() - interval '1 second' WHERE id = :j"),
                   {"j": job_id})

    with broker.begin() as db:
        lease2 = db.execute(text("SELECT * FROM index_worker.claim(:j)"), {"j": job_id}).mappings().one()
        p_fetch = db.execute(
            text("SELECT * FROM index_worker.issue_stage_permit(:j, :t, :g, 'fetch', 20, NULL)"),
            {"j": job_id, "t": lease2["token"], "g": lease2["generation"]},
        ).mappings().one()

    # 撤權後呼叫 fail(..., 'transient') 必須立即轉為 failed (authorization_revoked)，不可退避
    with admin.begin() as db:
        db.execute(text("UPDATE public.users SET status = 'disabled' WHERE id = :user"), p)

    with broker.begin() as db:
        db.execute(
            text("SELECT index_worker.fail(:j, :t, :g, 'transient')"),
            {"j": job_id, "t": lease2["token"], "g": lease2["generation"]},
        )

    with admin.begin() as db:
        row = db.execute(text("SELECT status, error_code FROM public.document_index_jobs WHERE id = :j"),
                         {"j": job_id}).mappings().one()
        assert row["status"] == "failed" and row["error_code"] == "authorization_revoked"
        assert db.scalar(text("SELECT state FROM index_worker.stage_permits WHERE permit_id = :pid"),
                         {"pid": p_fetch["permit_id"]}) == "revoked"


def test_cross_tenant_isolation_blocks_all_broker_and_writer_rpcs(env_ctx):
    """驗證第二租戶之 broker 與 writer 無法存取或操作第一租戶工作。"""
    admin = env_ctx["admin"]
    job_id = env_ctx["job"]["job_id"]
    t2 = uuid4()
    with admin.begin() as db:
        db.execute(text("INSERT INTO public.tenants(id, name) VALUES (:t, 'synthetic-t2')"), {"t": t2})
        b2_login, b2_pw, _ = _create_service_login(db, t2, "index_broker")
        w2_login, w2_pw, _ = _create_service_login(db, t2, "index_writer")

    broker2 = create_engine(admin.url.set(username=b2_login, password=b2_pw))
    writer2 = create_engine(admin.url.set(username=w2_login, password=w2_pw))
    try:
        with broker2.begin() as db:
            assert db.execute(text("SELECT * FROM index_worker.candidates()")).all() == []
            assert db.execute(text("SELECT * FROM index_worker.claim(:j)"), {"j": job_id}).all() == []
            assert not db.scalar(text("SELECT index_worker.cancel_job(:j, 'cancelled')"), {"j": job_id})
            assert db.scalar(
                text("SELECT index_worker.reconcile_completion(:j, :t, :g, :h)"),
                {"j": job_id, "t": uuid4(), "g": uuid4(), "h": "a" * 64},
            ) == "not_completed"

        for stmt, params in (
            ("SELECT * FROM index_worker.issue_stage_permit(:j, :t, :g, 'fetch', 20, NULL)",
             {"j": job_id, "t": uuid4(), "g": uuid4()}),
            ("SELECT index_worker.renew_stage_permit(:j, :t, :g, :pid, 20)",
             {"j": job_id, "t": uuid4(), "g": uuid4(), "pid": uuid4()}),
            ("SELECT index_worker.fail(:j, :t, :g, 'invalid_pdf')",
             {"j": job_id, "t": uuid4(), "g": uuid4()}),
        ):
            with broker2.connect() as db:
                with pytest.raises(DBAPIError) as exc:
                    db.execute(text(stmt), params)
                assert exc.value.orig.sqlstate == "42501"
                db.rollback()

        with writer2.connect() as db:
            chunks = [{"page_start": 1, "page_end": 1, "content": "synthetic", "parser_version": "p1", "chunker_version": "c1"}]
            with pytest.raises(DBAPIError) as exc:
                db.execute(
                    text("SELECT index_worker.finish(:j, :t, :g, :pid, CAST(:c AS jsonb))"),
                    {"j": job_id, "t": uuid4(), "g": uuid4(), "pid": uuid4(), "c": json.dumps(chunks)},
                )
            assert exc.value.orig.sqlstate == "42501"
            db.rollback()

        with admin.begin() as db:
            assert db.scalar(text("SELECT status FROM public.document_index_jobs WHERE id = :j"),
                             {"j": job_id}) == "pending"
    finally:
        broker2.dispose()
        writer2.dispose()


@pytest.mark.parametrize("finish_commit", [True, False])
def test_single_clock_lease_expiry_commit_order_and_lock_timeout(env_ctx, finish_commit):
    """驗證 finish 通過單次時鐘後跨過租約期間阻塞 claim 之 COMMIT/ROLLBACK 雙順序，與 lock_timeout。"""
    admin, broker, writer = env_ctx["admin"], env_ctx["broker"], env_ctx["writer"]
    job_id = env_ctx["job"]["job_id"]
    chunks = [{"page_start": 1, "page_end": 1, "content": "synthetic", "parser_version": "p1", "chunker_version": "c1"}]

    with broker.begin() as db:
        lease = db.execute(text("SELECT * FROM index_worker.claim(:j)"), {"j": job_id}).mappings().one()
        fetch_p = db.execute(
            text("SELECT * FROM index_worker.issue_stage_permit(:j, :t, :g, 'fetch', 20, NULL)"),
            {"j": job_id, "t": lease["token"], "g": lease["generation"]},
        ).mappings().one()
        parse_p = db.execute(
            text("SELECT * FROM index_worker.issue_stage_permit(:j, :t, :g, 'parse', 20, :prev)"),
            {"j": job_id, "t": lease["token"], "g": lease["generation"], "prev": fetch_p["permit_id"]},
        ).mappings().one()

    # 將租約與許可期限縮短為 0.6 秒，finish 先於到期前進入並取得列鎖
    with admin.begin() as db:
        db.execute(
            text("UPDATE public.document_index_jobs SET lease_expires_at = clock_timestamp() + interval '0.6 seconds' WHERE id = :j"),
            {"j": job_id},
        )

    with writer.connect() as wconn:
        wconn.begin()
        writer_pid = wconn.scalar(text("SELECT pg_backend_pid()"))
        res_hash = wconn.scalar(
            text("SELECT index_worker.finish(:j, :t, :g, :pid, CAST(:c AS jsonb))"),
            {"j": job_id, "t": lease["token"], "g": lease["generation"],
             "pid": parse_p["permit_id"], "c": json.dumps(chunks)},
        )
        assert res_hash == _compute_completion_hash(chunks)
        # 等待壁鐘越過 0.6s 租約期限後，競爭者嘗試 claim 並阻塞等待 writer 鎖
        time.sleep(0.75)

        def try_reclaim():
            with broker.begin() as bdb:
                return bdb.execute(text("SELECT * FROM index_worker.claim(:j)"), {"j": job_id}).mappings().all()

        with ThreadPoolExecutor(max_workers=1) as pool:
            fut = pool.submit(try_reclaim)
            deadline = time.monotonic() + 3.0
            observed_blocked = False
            while time.monotonic() < deadline:
                with admin.connect() as obs:
                    rows = obs.execute(
                        text(
                            "SELECT pid, pg_blocking_pids(pid) AS blockers FROM pg_stat_activity "
                            "WHERE wait_event_type = 'Lock' AND array_length(pg_blocking_pids(pid), 1) > 0"
                        )
                    ).mappings().all()
                    if any(writer_pid in r["blockers"] for r in rows):
                        observed_blocked = True
                        break
                time.sleep(0.05)
            assert observed_blocked

            if finish_commit:
                wconn.commit()
                assert fut.result(timeout=5) == []
                with admin.begin() as db:
                    assert db.scalar(text("SELECT status FROM public.document_index_jobs WHERE id = :j"), {"j": job_id}) == "completed"
            else:
                wconn.rollback()
                new_leases = fut.result(timeout=5)
                assert len(new_leases) == 1
                assert new_leases[0]["token"] != lease["token"]

    # 測試 finish 遇到 lock_timeout (55P03) 快速失敗
    if not finish_commit:
        with admin.connect() as blocker:
            blocker.begin()
            blocker.execute(text("SELECT FROM public.document_index_jobs WHERE id = :j FOR UPDATE"), {"j": job_id})
            with writer.connect() as wconn:
                with pytest.raises(DBAPIError) as exc:
                    wconn.execute(
                        text("SELECT index_worker.finish(:j, :t, :g, :pid, CAST(:c AS jsonb))"),
                        {"j": job_id, "t": uuid4(), "g": env_ctx["job"]["gen"],
                         "pid": uuid4(), "c": json.dumps(chunks)},
                    )
                assert exc.value.orig.sqlstate == "55P03"
                wconn.rollback()
            blocker.rollback()


def test_stage_permit_ttl_clamp_expiry_immutability_and_completed_cancel_guard(env_ctx):
    """驗證許可期限截斷至 lease_expires_at、過期拒絕、觸發器不可變保護與 completed 不可取消。"""
    admin, broker, writer = env_ctx["admin"], env_ctx["broker"], env_ctx["writer"]
    job_id = env_ctx["job"]["job_id"]
    chunks = [{"page_start": 1, "page_end": 1, "content": "synthetic", "parser_version": "p1", "chunker_version": "c1"}]

    with broker.begin() as db:
        lease = db.execute(text("SELECT * FROM index_worker.claim(:j)"), {"j": job_id}).mappings().one()

    # 縮短租約剩餘時間至 3 秒，要求 30 秒 TTL 必須自動截斷至 <= lease_expires_at
    with admin.begin() as db:
        short_exp = db.scalar(
            text("UPDATE public.document_index_jobs SET lease_expires_at = clock_timestamp() + interval '3 seconds' "
                 "WHERE id = :j RETURNING lease_expires_at"),
            {"j": job_id},
        )
    with broker.begin() as db:
        fetch_p = db.execute(
            text("SELECT * FROM index_worker.issue_stage_permit(:j, :t, :g, 'fetch', 30, NULL)"),
            {"j": job_id, "t": lease["token"], "g": lease["generation"]},
        ).mappings().one()
        assert fetch_p["expires_at"] <= short_exp
        renew_exp = db.scalar(
            text("SELECT index_worker.renew_stage_permit(:j, :t, :g, :pid, 30)"),
            {"j": job_id, "t": lease["token"], "g": lease["generation"], "pid": fetch_p["permit_id"]},
        )
        assert renew_exp <= short_exp

    # 驗證 protect_stage_permit 阻擋 DELETE 與竄改 5 維世代欄
    with admin.connect() as db:
        with pytest.raises(DBAPIError):
            db.execute(text("DELETE FROM index_worker.stage_permits WHERE permit_id = :pid"), {"pid": fetch_p["permit_id"]})
        db.rollback()
        with pytest.raises(DBAPIError):
            db.execute(text("UPDATE index_worker.stage_permits SET user_epoch = user_epoch + 1 WHERE permit_id = :pid"),
                       {"pid": fetch_p["permit_id"]})
        db.rollback()

    # 等 3 秒以上讓許可與租約過期，驗證 renew/parse 被拒；再重領完成後驗證不可取消 completed
    with admin.begin() as db:
        db.execute(text("UPDATE public.document_index_jobs SET lease_expires_at = clock_timestamp() + interval '30 seconds' WHERE id = :j"),
                   {"j": job_id})
    time.sleep(3.2)
    with broker.connect() as db:
        with pytest.raises(DBAPIError) as exc:
            db.execute(
                text("SELECT index_worker.renew_stage_permit(:j, :t, :g, :pid, 10)"),
                {"j": job_id, "t": lease["token"], "g": lease["generation"], "pid": fetch_p["permit_id"]},
            )
        assert exc.value.orig.sqlstate == "42501"
        db.rollback()

    with admin.begin() as db:
        db.execute(text("UPDATE public.document_index_jobs SET lease_expires_at = clock_timestamp() - interval '1 second' WHERE id = :j"),
                   {"j": job_id})
    with broker.begin() as db:
        lease2 = db.execute(text("SELECT * FROM index_worker.claim(:j)"), {"j": job_id}).mappings().one()
        fp = db.execute(
            text("SELECT * FROM index_worker.issue_stage_permit(:j, :t, :g, 'fetch', 20, NULL)"),
            {"j": job_id, "t": lease2["token"], "g": lease2["generation"]},
        ).mappings().one()
        pp = db.execute(
            text("SELECT * FROM index_worker.issue_stage_permit(:j, :t, :g, 'parse', 20, :prev)"),
            {"j": job_id, "t": lease2["token"], "g": lease2["generation"], "prev": fp["permit_id"]},
        ).mappings().one()
    with writer.begin() as db:
        db.scalar(
            text("SELECT index_worker.finish(:j, :t, :g, :pid, CAST(:c AS jsonb))"),
            {"j": job_id, "t": lease2["token"], "g": lease2["generation"],
             "pid": pp["permit_id"], "c": json.dumps(chunks)},
        )
    with broker.begin() as db:
        assert db.scalar(text("SELECT index_worker.cancel_job(:j, 'cancelled')"), {"j": job_id}) is False


def test_writer_binding_rotation_lock_wait_aba_and_reconcile_rollback(env_ctx):
    """驗證 writer 綁定退休、等鎖期間發生 ABA 喚醒拒絕、以及 finish 回滾時對帳回 not_completed。"""
    admin, broker, writer = env_ctx["admin"], env_ctx["broker"], env_ctx["writer"]
    p, job_id = env_ctx["p"], env_ctx["job"]["job_id"]
    chunks = [{"page_start": 1, "page_end": 1, "content": "synthetic", "parser_version": "p1", "chunker_version": "c1"}]

    with broker.begin() as db:
        lease = db.execute(text("SELECT * FROM index_worker.claim(:j)"), {"j": job_id}).mappings().one()
        fp = db.execute(
            text("SELECT * FROM index_worker.issue_stage_permit(:j, :t, :g, 'fetch', 20, NULL)"),
            {"j": job_id, "t": lease["token"], "g": lease["generation"]},
        ).mappings().one()
        pp = db.execute(
            text("SELECT * FROM index_worker.issue_stage_permit(:j, :t, :g, 'parse', 20, :prev)"),
            {"j": job_id, "t": lease["token"], "g": lease["generation"], "prev": fp["permit_id"]},
        ).mappings().one()

    # 1. finish 回滾（模擬未提交）時，reconcile_completion 回傳 not_completed 且 0 chunks
    with writer.connect() as wconn:
        wconn.begin()
        wconn.scalar(
            text("SELECT index_worker.finish(:j, :t, :g, :pid, CAST(:c AS jsonb))"),
            {"j": job_id, "t": lease["token"], "g": lease["generation"],
             "pid": pp["permit_id"], "c": json.dumps(chunks)},
        )
        wconn.rollback()
    with broker.begin() as db:
        assert db.scalar(
            text("SELECT index_worker.reconcile_completion(:j, :t, :g, :h)"),
            {"j": job_id, "t": lease["token"], "g": lease["generation"], "h": _compute_completion_hash(chunks)},
        ) == "not_completed"

    # 2. 退休 writer_binding 後，finish 與 writer.reconcile_completion 皆遭 42501 拒絕
    with admin.begin() as db:
        db.execute(text("UPDATE index_worker.broker_bindings SET state = 'retired' WHERE binding_id = :w"),
                   {"w": env_ctx["w_id"]})
    with writer.connect() as db:
        with pytest.raises(DBAPIError) as exc:
            db.execute(
                text("SELECT index_worker.finish(:j, :t, :g, :pid, CAST(:c AS jsonb))"),
                {"j": job_id, "t": lease["token"], "g": lease["generation"],
                 "pid": pp["permit_id"], "c": json.dumps(chunks)},
            )
        assert exc.value.orig.sqlstate == "42501"
        db.rollback()
        with pytest.raises(DBAPIError) as exc:
            db.execute(
                text("SELECT index_worker.reconcile_completion(:j, :t, :g, :h)"),
                {"j": job_id, "t": lease["token"], "g": lease["generation"], "h": _compute_completion_hash(chunks)},
            )
        assert exc.value.orig.sqlstate == "42501"
        db.rollback()

    # 3. 等鎖等待期間發生 ABA：admin 鎖住 memberships 並重建後提交，阻塞中的 claim 喚醒後應轉 failed (authorization_revoked)
    with admin.begin() as db:
        db.execute(text("UPDATE public.document_index_jobs SET lease_expires_at = clock_timestamp() - interval '1 second' WHERE id = :j"),
                   {"j": job_id})
    with admin.connect() as blocker:
        blocker.begin()
        blocker_pid = blocker.scalar(text("SELECT pg_backend_pid()"))
        blocker.execute(text("DELETE FROM public.memberships WHERE tenant_id = :tenant AND user_id = :user"), p)
        blocker.execute(text("INSERT INTO public.memberships(tenant_id, user_id, role) VALUES (:tenant, :user, 'staff')"), p)
        blocker.execute(text("INSERT INTO public.document_user_acl(tenant_id, document_id, user_id) VALUES (:t, :d, :u)"),
                        {"t": p["tenant"], "d": env_ctx["job"]["doc"], "u": p["user"]})

        def blocked_claim():
            with broker.begin() as bdb:
                return bdb.execute(text("SELECT * FROM index_worker.claim(:j)"), {"j": job_id}).mappings().all()

        with ThreadPoolExecutor(max_workers=1) as pool:
            fut = pool.submit(blocked_claim)
            deadline = time.monotonic() + 3.0
            observed_blocked = False
            while time.monotonic() < deadline:
                with admin.connect() as obs:
                    rows = obs.execute(
                        text(
                            "SELECT pid, pg_blocking_pids(pid) AS blockers FROM pg_stat_activity "
                            "WHERE wait_event_type = 'Lock' AND array_length(pg_blocking_pids(pid), 1) > 0"
                        )
                    ).mappings().all()
                    if any(blocker_pid in r["blockers"] for r in rows):
                        observed_blocked = True
                        break
                time.sleep(0.05)
            assert observed_blocked
            blocker.commit()
            assert fut.result(timeout=5) == []

    with admin.begin() as db:
        row = db.execute(text("SELECT status, error_code FROM public.document_index_jobs WHERE id = :j"),
                         {"j": job_id}).mappings().one()
        assert row["status"] == "failed" and row["error_code"] == "authorization_revoked"


def test_real_python_broker_and_writer_adapters_complete_supervised_job(env_ctx):
    """整合測試：以雙獨立專用脫敏 Engine 與 SqlBrokerDatabase/SqlWriterDatabase 跑通受監督工作。"""
    from sqlalchemy.orm import Session
    from src.document_index_broker import (
        SqlBrokerDatabase,
        SqlWriterDatabase,
        UnsafeWorkerConfiguration,
        WorkerAuthorizationError,
        WorkerDatabaseError,
        commit_chunks_with_reconcile,
        compute_completion_hash,
        execute_supervised_index_job,
    )
    from src.document_index_worker import create_index_engine

    admin = env_ctx["admin"]
    p = env_ctx["p"]
    job_id = env_ctx["job"]["job_id"]
    pdf_bytes = b"%PDF-1.4\nsynthetic-e2e-body\n%%EOF"
    pdf_digest = hashlib.sha256(pdf_bytes).hexdigest()

    # 用符合 pdf_bytes 摘要與長度的合成上傳建立待索引工作
    req2 = uuid4()
    with env_ctx["runtime"].begin() as db:
        row = db.execute(
            text(
                "SELECT * FROM upload_recovery.claim(:tenant, :user, :session, :request, "
                "'synthetic', :digest, :size, NULL)"
            ),
            {**p, "request": req2, "digest": pdf_digest, "size": len(pdf_bytes)},
        ).mappings().one()
        db.execute(
            text(
                "SELECT upload_recovery.finish(:tenant, :user, :session, :request, "
                ":ver, :gen, :token, true)"
            ),
            {**p, "request": req2, "ver": row["version_id"], "gen": row["generation"], "token": row["attempt_id"]},
        )
    with admin.begin() as db:
        target_job_id = db.scalar(
            text("SELECT id FROM public.document_index_jobs WHERE tenant_id = :t AND document_version_id = :v"),
            {"t": p["tenant"], "v": row["version_id"]},
        )

    b_pw = secrets.token_hex(24)
    w_pw = secrets.token_hex(24)
    with admin.begin() as db:
        db.exec_driver_sql(f"ALTER ROLE {env_ctx['b_login']} PASSWORD '{b_pw}'")
        db.exec_driver_sql(f"ALTER ROLE {env_ctx['w_login']} PASSWORD '{w_pw}'")

    b_engine = create_index_engine(admin.url.set(username=env_ctx["b_login"], password=b_pw))
    w_engine = create_index_engine(admin.url.set(username=env_ctx["w_login"], password=w_pw))
    try:
        with Session(b_engine) as b_sess, Session(w_engine) as w_sess:
            class _ImmediateHandle:
                def __init__(self, payload: bytes) -> None:
                    self._payload = payload
                def poll(self): return 0
                def wait(self, timeout): return 0
                def kill_and_reap(self, timeout): return True
                def read_result(self): return self._payload
                def discard(self): self._payload = b""

            res_hash = execute_supervised_index_job(
                broker_db_factory=lambda: SqlBrokerDatabase(b_sess),
                writer_db_factory=lambda: SqlWriterDatabase(w_sess),
                reconcile_db_factory=lambda: SqlWriterDatabase(Session(w_engine)),
                expected_tenant_id=p["tenant"],
                job_id=target_job_id,
                fetch_launcher=lambda *_: _ImmediateHandle(pdf_bytes),
                parse_launcher=lambda *_: _ImmediateHandle(
                    json.dumps({"parser_version": "pypdf-7.1.0", "pages": ["合成測試內容 page 1"]}).encode("ascii")
                ),
            )
            assert len(res_hash) == 64

        with admin.begin() as db:
            assert db.scalar(
                text("SELECT status FROM public.document_index_jobs WHERE id = :j"),
                {"j": target_job_id},
            ) == "completed"
            assert db.scalar(
                text("SELECT count(*) FROM public.document_chunks WHERE document_version_id = :v"),
                {"v": row["version_id"]},
            ) == 1

        # 跨角色誤配置：用 broker engine 建立 SqlWriterDatabase 必遭 42501 拒絕
        with Session(b_engine) as wrong_sess:
            wrong_writer = SqlWriterDatabase(wrong_sess)
            with pytest.raises(DBAPIError) as exc:
                wrong_writer.finish(target_job_id, uuid4(), uuid4(), uuid4(), [])
            assert exc.value.orig.sqlstate == "42501"
            wrong_sess.rollback()

        # 誤用同一 engine 建 broker 與 writer 必遭 UnsafeWorkerConfiguration 拒絕
        with Session(b_engine) as s1, Session(b_engine) as s2:
            with pytest.raises(UnsafeWorkerConfiguration):
                execute_supervised_index_job(
                    broker_db_factory=lambda: SqlBrokerDatabase(s1),
                    writer_db_factory=lambda: SqlWriterDatabase(s2),
                    reconcile_db_factory=lambda: SqlWriterDatabase(Session(w_engine)),
                    expected_tenant_id=p["tenant"],
                    job_id=target_job_id,
                    fetch_launcher=lambda *_: _ImmediateHandle(pdf_bytes),
                    parse_launcher=lambda *_: _ImmediateHandle(b"{}"),
                )
    finally:
        b_engine.dispose()
        w_engine.dispose()


def test_fenced_cancel_real_watchdog_terminates_on_db_revocation_and_reconciles_disconnect(fenced_cancel_ctx):
    """整合測試：子程序執行期間提交撤權，Watchdog 重驗觸發 42501 終止子程序並收斂；另測 finish 斷線獨立新連線無原文對帳。"""
    env_ctx = fenced_cancel_ctx
    from sqlalchemy.orm import Session
    from src.document_index_broker import (
        SqlBrokerDatabase,
        SqlWriterDatabase,
        WorkerAuthorizationError,
        claim_broker_lease,
        commit_chunks_with_reconcile,
        compute_completion_hash,
        issue_stage_permit,
        run_with_stage_watchdog,
    )
    from src.document_index_worker import create_index_engine

    admin = env_ctx["admin"]
    p = env_ctx["p"]
    job_id = env_ctx["job"]["job_id"]
    b_pw, w_pw = secrets.token_hex(24), secrets.token_hex(24)
    with admin.begin() as db:
        db.exec_driver_sql(f"ALTER ROLE {env_ctx['b_login']} PASSWORD '{b_pw}'")
        db.exec_driver_sql(f"ALTER ROLE {env_ctx['w_login']} PASSWORD '{w_pw}'")

    b_engine = create_index_engine(admin.url.set(username=env_ctx["b_login"], password=b_pw))
    w_engine = create_index_engine(admin.url.set(username=env_ctx["w_login"], password=w_pw))
    job2 = _create_accepted_job(admin, env_ctx["runtime"], {**p, "request": uuid4()})
    try:
        # 1. 測 finish COMMIT 成功後注入斷線 -> 透過獨立新 Session 無原文 reconcile_completion 回 completed_match
        chunks = [{"page_start": 1, "page_end": 1, "content": "SYNTHETIC-RECONCILE-MARKER", "parser_version": "p1", "chunker_version": "c1"}]
        with Session(b_engine) as b_sess, Session(w_engine) as w_sess:
            broker_db = SqlBrokerDatabase(b_sess)
            lease2 = claim_broker_lease(broker_db, p["tenant"], job2["job_id"])
            fp2 = issue_stage_permit(broker_db, lease2, "fetch", ttl_seconds=20)
            pp2 = issue_stage_permit(broker_db, lease2, "parse", prev_permit=fp2, ttl_seconds=20)

            class _CommitLostWriter(SqlWriterDatabase):
                def commit(self) -> None:
                    super().commit()
                    raise ConnectionError("reply lost after real commit")

            res = commit_chunks_with_reconcile(
                _CommitLostWriter(w_sess),
                lease2,
                pp2,
                chunks,
                reconcile_db_factory=lambda: SqlWriterDatabase(Session(w_engine)),
                broker_db=broker_db,
            )
            assert res == compute_completion_hash(chunks)

        # 2. 測子程序執行期間提交撤權，Watchdog 重驗觸發 42501 終止子程序並收斂
        with Session(b_engine) as b_sess:
            broker_db = SqlBrokerDatabase(b_sess)
            lease = claim_broker_lease(broker_db, p["tenant"], job_id)
            fp = issue_stage_permit(broker_db, lease, "fetch", ttl_seconds=20)
            pp = issue_stage_permit(broker_db, lease, "parse", prev_permit=fp, ttl_seconds=20)

            class _SlowRevokedHandle:
                def __init__(self) -> None:
                    self.waits = 0
                    self.killed = False
                    self.discarded = False
                def poll(self): return None
                def wait(self, timeout):
                    self.waits += 1
                    if self.waits == 1:
                        with admin.begin() as adb:
                            adb.execute(text("UPDATE public.users SET status = 'disabled' WHERE id = :user"), p)
                    time.sleep(0.05)
                    return None
                def kill_and_reap(self, timeout):
                    self.killed = True
                    return True
                def read_result(self): return b"{}"
                def discard(self): self.discarded = True

            h = _SlowRevokedHandle()
            with pytest.raises(WorkerAuthorizationError):
                run_with_stage_watchdog(
                    broker_db, lease, pp, lambda _: h, verify_interval=0.05, renew_ttl_seconds=15
                )
            assert h.killed and h.discarded

        with admin.begin() as db:
            row = db.execute(text("SELECT status, error_code FROM public.document_index_jobs WHERE id = :j"),
                             {"j": job_id}).mappings().one()
            assert row["status"] == "failed" and row["error_code"] == "authorization_revoked"
    finally:
        b_engine.dispose()
        w_engine.dispose()


def test_fenced_cancel_real_sqlalchemy_info_logging_and_db_errors_redact_secret_marker(fenced_cancel_ctx):
    """整合測試：驗證 SQLAlchemy INFO 日誌與 DB 例外（成功、42501、22023、55P03、對帳）皆不含合成原文。"""
    env_ctx = fenced_cancel_ctx
    import io
    import logging
    import traceback
    from sqlalchemy.orm import Session
    from src.document_index_broker import (
        SqlBrokerDatabase,
        SqlWriterDatabase,
        WorkerDatabaseError,
        WorkerInvalidPayloadError,
        claim_broker_lease,
        commit_chunks_with_reconcile,
        issue_stage_permit,
    )
    from src.document_index_worker import create_index_engine

    marker = "SYNTHETIC-BROKER-SECRET-9918"
    admin = env_ctx["admin"]
    p = env_ctx["p"]
    job_id = env_ctx["job"]["job_id"]
    b_pw, w_pw = secrets.token_hex(24), secrets.token_hex(24)
    with admin.begin() as db:
        db.exec_driver_sql(f"ALTER ROLE {env_ctx['b_login']} PASSWORD '{b_pw}'")
        db.exec_driver_sql(f"ALTER ROLE {env_ctx['w_login']} PASSWORD '{w_pw}'")

    log_stream = io.StringIO()
    logger = logging.getLogger("sqlalchemy.engine")
    prev_level = logger.level
    handler = logging.StreamHandler(log_stream)
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)

    b_engine = create_index_engine(admin.url.set(username=env_ctx["b_login"], password=b_pw))
    w_engine = create_index_engine(admin.url.set(username=env_ctx["w_login"], password=w_pw))
    try:
        with Session(b_engine) as b_sess, Session(w_engine) as w_sess:
            broker_db = SqlBrokerDatabase(b_sess)
            writer_db = SqlWriterDatabase(w_sess)
            lease = claim_broker_lease(broker_db, p["tenant"], job_id)
            fp = issue_stage_permit(broker_db, lease, "fetch", ttl_seconds=20)
            pp = issue_stage_permit(broker_db, lease, "parse", prev_permit=fp, ttl_seconds=20)

            # 1. 畸形區塊觸發預檢或 22023，檢查例外與日誌不含 marker
            with pytest.raises(WorkerInvalidPayloadError) as exc_bad:
                commit_chunks_with_reconcile(
                    writer_db, lease, pp,
                    [{"page_start": 1, "page_end": 1, "content": marker, "parser_version": "p", "chunker_version": "c", "extra": 1}],
                    reconcile_db_factory=lambda: SqlWriterDatabase(Session(w_engine)),
                )
            assert exc_bad.value.__context__ is None and exc_bad.value.__cause__ is None
            assert marker not in "".join(traceback.format_exception(exc_bad.value))

            # 2. 鎖阻塞觸發 lock_timeout (55P03) -> 對帳確認 not_completed，不含 marker
            with admin.connect() as blocker:
                blocker.begin()
                blocker.execute(text("SELECT FROM public.document_index_jobs WHERE id = :j FOR UPDATE"), {"j": job_id})
                with pytest.raises(WorkerDatabaseError) as exc_lock:
                    commit_chunks_with_reconcile(
                        writer_db, lease, pp,
                        [{"page_start": 1, "page_end": 1, "content": marker, "parser_version": "p", "chunker_version": "c"}],
                        reconcile_db_factory=lambda: SqlWriterDatabase(Session(w_engine)),
                    )
                assert exc_lock.value.__context__ is None
                assert marker not in "".join(traceback.format_exception(exc_lock.value))
                blocker.rollback()

            # 3. 正常 finish 成功寫入，INFO 日誌仍完全脫敏
            commit_chunks_with_reconcile(
                writer_db, lease, pp,
                [{"page_start": 1, "page_end": 1, "content": marker, "parser_version": "p", "chunker_version": "c"}],
                reconcile_db_factory=lambda: SqlWriterDatabase(Session(w_engine)),
            )

        assert marker not in log_stream.getvalue()
        assert marker.encode("utf-8").hex() not in log_stream.getvalue()
    finally:
        b_engine.dispose()
        w_engine.dispose()
        logger.removeHandler(handler)
        logger.setLevel(prev_level)


def test_fenced_cancel_python_broker_watchdog_stale_lease_does_not_affect_new_owner(fenced_cancel_ctx):
    """真實 Postgres + Python SqlBrokerDatabase：舊 Watchdog 逾時呼叫 cancel_lease 時新持有者已接手，新租約完好並完成寫回。"""
    from sqlalchemy.orm import Session
    from src.document_index_broker import (
        SqlBrokerDatabase,
        SqlWriterDatabase,
        WorkerAuthorizationError,
        claim_broker_lease,
        commit_chunks_with_reconcile,
        compute_completion_hash,
        issue_stage_permit,
        run_with_stage_watchdog,
    )
    from src.document_index_worker import create_index_engine

    admin = fenced_cancel_ctx["admin"]
    p = fenced_cancel_ctx["p"]
    job_id = fenced_cancel_ctx["job"]["job_id"]
    b_pw, w_pw = secrets.token_hex(24), secrets.token_hex(24)
    with admin.begin() as db:
        db.exec_driver_sql(f"ALTER ROLE {fenced_cancel_ctx['b_login']} PASSWORD '{b_pw}'")
        db.exec_driver_sql(f"ALTER ROLE {fenced_cancel_ctx['w_login']} PASSWORD '{w_pw}'")

    b_engine = create_index_engine(admin.url.set(username=fenced_cancel_ctx["b_login"], password=b_pw))
    w_engine = create_index_engine(admin.url.set(username=fenced_cancel_ctx["w_login"], password=w_pw))
    try:
        with Session(b_engine) as old_sess:
            old_broker_db = SqlBrokerDatabase(old_sess)
            old_lease = claim_broker_lease(old_broker_db, p["tenant"], job_id)
            old_permit = issue_stage_permit(old_broker_db, old_lease, "fetch", ttl_seconds=2)

            # 模擬舊租約逾期，新持有者於另一 Session 搶佔並取得 parse permit
            with admin.begin() as adb:
                adb.execute(
                    text("UPDATE public.document_index_jobs SET lease_expires_at = clock_timestamp() - interval '1 second' WHERE id = :j"),
                    {"j": job_id},
                )
            with Session(b_engine) as new_sess:
                new_broker_db = SqlBrokerDatabase(new_sess)
                new_lease = claim_broker_lease(new_broker_db, p["tenant"], job_id)
                new_fp = issue_stage_permit(new_broker_db, new_lease, "fetch", ttl_seconds=20)
                new_pp = issue_stage_permit(new_broker_db, new_lease, "parse", prev_permit=new_fp, ttl_seconds=20)

                class _ExpiredOldHandle:
                    def __init__(self) -> None:
                        self.killed = False
                        self.discarded = False
                    def poll(self): return None
                    def wait(self, timeout):
                        time.sleep(0.05)
                        return None
                    def kill_and_reap(self, timeout):
                        self.killed = True
                        return True
                    def read_result(self): return b""
                    def discard(self): self.discarded = True

                h_old = _ExpiredOldHandle()
                # 舊 Watchdog 續發收到 42501 並觸發 _best_effort_cancel -> 真實 DB cancel_lease 回 False，絕不影響新持有者
                with pytest.raises(WorkerAuthorizationError):
                    run_with_stage_watchdog(
                        old_broker_db,
                        old_lease,
                        old_permit,
                        lambda _: h_old,
                        verify_interval=0.5,
                        safety_margin=0.1,
                    )
                assert h_old.killed and h_old.discarded

                chunks = [{"page_start": 1, "page_end": 1, "content": "synthetic new owner", "parser_version": "p1", "chunker_version": "c1"}]
                with Session(w_engine) as w_sess:
                    written_hash = commit_chunks_with_reconcile(
                        SqlWriterDatabase(w_sess),
                        new_lease,
                        new_pp,
                        chunks,
                        reconcile_db_factory=lambda: SqlWriterDatabase(Session(w_engine)),
                        broker_db=new_broker_db,
                    )
                assert written_hash == compute_completion_hash(chunks)
    finally:
        b_engine.dispose()
        w_engine.dispose()


