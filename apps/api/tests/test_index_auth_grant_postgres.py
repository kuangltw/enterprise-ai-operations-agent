"""隔離原型：0012 完成、索引工作與授權快照同一交易。"""

import os
import secrets
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from uuid import uuid4

import pytest
import psycopg
from sqlalchemy import create_engine, text
from sqlalchemy.exc import DBAPIError

pytestmark = pytest.mark.skipif(
    os.getenv("RUN_INDEX_AUTH_GRANT_ISOLATED_TESTS") != "1",
    reason="需要一次性隔離 PostgreSQL；不得執行於正式資料庫",
)


@pytest.mark.parametrize("kind", ["owner_login", "owner_super", "owner_member", "login_owner",
    "login_admin_only", "epoch_owner_login", "default_select", "default_create", "default_execute",
    "history_extra_acl", "sequence_extra_acl", "disabled_epoch_trigger", "changed_epoch_body", "unexpected_trigger"])
def test_grant_preflight_rejects_owner_epoch_or_acl_drift(kind):
    """僅限尚未安裝 epoch/grant 的一次性 0012；每案例完整回滾。"""
    engine = create_engine(os.environ["DATABASE_URL"])
    assert engine.url.host == "db" and engine.url.database == "registry_head"
    epoch = Path("migrations/versions/0013_index_auth_epoch.sql").read_text(encoding="utf-8")
    install = Path("migrations/versions/0014_index_auth_grant.sql").read_text(encoding="utf-8")
    role = "grant_drift_" + secrets.token_hex(8)
    with engine.connect() as db:
        tx = db.begin()
        try:
            assert db.scalar(text("SELECT to_regnamespace('index_auth_epoch')")) is None
            db.connection.driver_connection.execute(epoch)
            db.exec_driver_sql(f"CREATE ROLE {role} LOGIN")
            if kind == "owner_login":
                db.exec_driver_sql("ALTER ROLE agent_upload_owner LOGIN")
            elif kind == "owner_super":
                db.exec_driver_sql("ALTER ROLE agent_upload_owner SUPERUSER")
            elif kind == "owner_member":
                db.exec_driver_sql("GRANT pg_read_all_data TO agent_upload_owner")
            elif kind == "login_owner":
                db.exec_driver_sql(f"GRANT agent_upload_owner TO {role}")
            elif kind == "login_admin_only":
                db.exec_driver_sql(f"GRANT agent_upload_owner TO {role} WITH INHERIT FALSE, SET FALSE, ADMIN TRUE")
                assert db.scalar(text("SELECT pg_has_role(:role,'agent_upload_owner','MEMBER')"), {"role": role})
                assert not db.scalar(text("SELECT pg_has_role(:role,'agent_upload_owner','SET')"), {"role": role})
            elif kind == "epoch_owner_login":
                db.exec_driver_sql(f"GRANT agent_auth_epoch_owner TO {role}")
            elif kind == "default_select":
                db.exec_driver_sql(f"ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT ON TABLES TO {role}")
            elif kind == "default_create":
                db.exec_driver_sql(f"ALTER DEFAULT PRIVILEGES GRANT CREATE ON SCHEMAS TO {role}")
            elif kind == "default_execute":
                db.exec_driver_sql(f"ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT EXECUTE ON FUNCTIONS TO {role}")
            elif kind == "history_extra_acl":
                db.exec_driver_sql(f"GRANT SELECT ON index_auth_epoch.history TO {role}")
            elif kind == "sequence_extra_acl":
                db.exec_driver_sql(f"GRANT SELECT ON SEQUENCE index_auth_epoch.values_seq TO {role}")
            elif kind == "disabled_epoch_trigger":
                db.exec_driver_sql("ALTER TABLE public.memberships DISABLE TRIGGER auth_epoch_assign")
            elif kind == "changed_epoch_body":
                db.exec_driver_sql("""CREATE OR REPLACE FUNCTION index_auth_epoch.assign_epoch() RETURNS trigger
                  LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS
                  $$ BEGIN NEW.auth_epoch := 1; RETURN NEW; END $$""")
            else:
                db.exec_driver_sql("""CREATE FUNCTION public.grant_extra_trigger() RETURNS trigger
                  LANGUAGE plpgsql AS $$ BEGIN RETURN NEW; END $$""")
                db.exec_driver_sql("""CREATE TRIGGER z_grant_extra BEFORE UPDATE ON public.users
                  FOR EACH ROW EXECUTE FUNCTION public.grant_extra_trigger()""")
            nested = db.begin_nested()
            with pytest.raises(psycopg.Error) as exc:
                db.connection.driver_connection.execute(install)
            assert ("索引 grant 原型的隔離" in str(exc.value) or
                    "索引 grant 或 epoch 實際權限" in str(exc.value))
            nested.rollback()
            assert db.scalar(text("SELECT to_regnamespace('index_auth_grant')")) is None
        finally:
            tx.rollback()
    engine.dispose()


def test_grant_preflight_rejects_old_backend_retaining_upload_owner():
    """撤銷角色和停用登入不會重設先前 SET ROLE 的既存連線。"""
    engine = create_engine(os.environ["DATABASE_URL"])
    assert engine.url.host == "db" and engine.url.database == "registry_head"
    epoch = Path("migrations/versions/0013_index_auth_epoch.sql").read_text(encoding="utf-8")
    install = Path("migrations/versions/0014_index_auth_grant.sql").read_text(encoding="utf-8")
    role, password = "old_grant_" + secrets.token_hex(8), secrets.token_hex(24)
    with engine.begin() as db:
        assert db.scalar(text("SELECT to_regnamespace('index_auth_epoch')")) is None
        db.connection.driver_connection.execute(epoch)
        db.exec_driver_sql(f"CREATE ROLE {role} LOGIN PASSWORD '{password}' IN ROLE agent_upload_owner")
    old_engine = create_engine(engine.url.set(username=role, password=password))
    try:
        with old_engine.connect() as old:
            old.exec_driver_sql("SET ROLE agent_upload_owner")
            old.commit()
            with engine.begin() as db:
                db.exec_driver_sql(f"REVOKE agent_upload_owner FROM {role}")
                db.exec_driver_sql(f"ALTER ROLE {role} NOLOGIN")
                assert not db.scalar(text("SELECT pg_has_role(:role,'agent_upload_owner','MEMBER')"), {"role": role})
            assert old.scalar(text("SELECT current_user")) == "agent_upload_owner"
            with engine.connect() as db:
                tx = db.begin()
                try:
                    with pytest.raises(psycopg.Error) as exc:
                        db.connection.driver_connection.execute(install)
                    assert "索引 grant 原型的隔離" in str(exc.value)
                finally:
                    tx.rollback()
    finally:
        old_engine.dispose()
        engine.dispose()


@pytest.fixture(scope="module")
def admin():
    engine = create_engine(os.environ["DATABASE_URL"])
    assert engine.url.host == "db" and engine.url.database == "registry_head"
    with engine.begin() as db:
        assert db.scalar(text("SELECT version_num FROM alembic_version")) == "0012_upload_recovery"
        if db.scalar(text("SELECT to_regnamespace('index_auth_epoch')")) is None:
            db.connection.driver_connection.execute(Path("migrations/versions/0013_index_auth_epoch.sql").read_text(encoding="utf-8"))
        db.connection.driver_connection.execute(Path("migrations/versions/0014_index_auth_grant.sql").read_text(encoding="utf-8"))
    yield engine
    engine.dispose()


@pytest.fixture
def attempt(admin):
    p = {"tenant": uuid4(), "user": uuid4(), "session": uuid4(), "request": uuid4()}
    p["email"] = f"{p['user']}@example.invalid"
    login, password = "grant_ci_" + secrets.token_hex(8), secrets.token_hex(24)
    with admin.begin() as db:
        db.execute(text("INSERT INTO tenants(id,name) VALUES (:tenant,'synthetic')"), p)
        db.execute(text("INSERT INTO users(id,email,password_hash) VALUES (:user,:email,'synthetic')"), p)
        db.execute(text("INSERT INTO memberships(tenant_id,user_id,role) VALUES (:tenant,:user,'staff')"), p)
        db.execute(text("INSERT INTO sessions(id,user_id,expires_at) VALUES (:session,:user,clock_timestamp()+interval '1 hour')"), p)
        db.exec_driver_sql(f"CREATE ROLE {login} LOGIN PASSWORD '{password}' IN ROLE agent_runtime")
    runtime = create_engine(admin.url.set(username=login, password=password))
    with runtime.begin() as db:
        row = db.execute(text("""SELECT * FROM upload_recovery.claim(:tenant,:user,:session,:request,
            'synthetic',:digest,12,NULL)"""), {**p, "digest": "a" * 64}).mappings().one()
    p.update({"doc": row["document_id"], "ver": row["version_id"], "gen": row["generation"],
              "key": row["storage_key"], "token": row["attempt_id"]})
    yield admin, runtime, p
    runtime.dispose()


def finish(db, p, **overrides):
    db.execute(text("""SELECT upload_recovery.finish(:tenant,:user,:session,:request,:ver,:gen,:token,:verified)"""),
               {**p, "verified": True, **overrides})


def grant(db, p):
    return db.execute(text("SELECT * FROM index_auth_grant.accepted WHERE tenant_id=:tenant AND version_id=:ver"), p).mappings().one_or_none()


def test_grant_acceptance_is_atomic_and_snapshot_matches_current_source(attempt):
    admin, runtime, p = attempt
    with runtime.begin() as db:
        finish(db, p)
    with admin.connect() as db:
        actual = grant(db, p)
        assert (actual["tenant_id"],actual["document_id"],actual["version_id"],actual["actor_id"],
                actual["attempt_id"],actual["generation"],actual["storage_key"]) == (
                    p["tenant"],p["doc"],p["ver"],p["user"],p["token"],p["gen"],p["key"])
        for name, query in (
            ("user_epoch", "SELECT auth_epoch FROM users WHERE id=:user"),
            ("tenant_epoch", "SELECT auth_epoch FROM tenants WHERE id=:tenant"),
            ("membership_epoch", "SELECT auth_epoch FROM memberships WHERE (tenant_id,user_id)=(:tenant,:user)"),
            ("document_epoch", "SELECT auth_epoch FROM documents WHERE (tenant_id,id)=(:tenant,:doc)"),
            ("acl_epoch", "SELECT auth_epoch FROM document_user_acl WHERE (tenant_id,document_id,user_id)=(:tenant,:doc,:user)"),
        ):
            assert actual[name] == db.scalar(text(query), p)
        assert db.scalar(text("SELECT storage_status FROM document_versions WHERE id=:ver"), p) == "stored"
        assert db.scalar(text("SELECT count(*) FROM document_index_jobs WHERE document_version_id=:ver"), p) == 1
        assert db.scalar(text("SELECT current_version FROM documents WHERE id=:doc"), p) is None
    with pytest.raises(DBAPIError), runtime.begin() as db:
        db.execute(text("SELECT * FROM index_auth_grant.accepted"))


def test_replay_never_refreshes_grant_after_revoke_and_regrant(attempt):
    admin, runtime, p = attempt
    with runtime.begin() as db:
        finish(db, p)
    with admin.begin() as db:
        before = dict(grant(db, p))
        db.execute(text("DELETE FROM memberships WHERE (tenant_id,user_id)=(:tenant,:user)"), p)
        assert db.scalar(text("SELECT count(*) FROM document_user_acl WHERE (tenant_id,document_id,user_id)=(:tenant,:doc,:user)"), p) == 0
        assert dict(grant(db, p)) == before
        db.execute(text("INSERT INTO memberships(tenant_id,user_id,role) VALUES (:tenant,:user,'staff')"), p)
        db.execute(text("INSERT INTO document_user_acl(tenant_id,document_id,user_id) VALUES (:tenant,:doc,:user)"), p)
    with runtime.begin() as db:
        finish(db, p)
    with admin.connect() as db:
        assert dict(grant(db, p)) == before
        assert before["membership_epoch"] != db.scalar(text("SELECT auth_epoch FROM memberships WHERE (tenant_id,user_id)=(:tenant,:user)"), p)
        assert before["acl_epoch"] != db.scalar(text("SELECT auth_epoch FROM document_user_acl WHERE (tenant_id,document_id,user_id)=(:tenant,:doc,:user)"), p)


def test_logout_before_finish_rejects_and_logout_after_does_not_erase_grant(attempt):
    admin, runtime, p = attempt
    with admin.begin() as db:
        db.execute(text("UPDATE sessions SET revoked_at=clock_timestamp() WHERE id=:session"), p)
    with pytest.raises(DBAPIError) as exc, runtime.begin() as db:
        finish(db, p)
    assert exc.value.orig.sqlstate == "P1201"
    with admin.connect() as db:
        assert grant(db, p) is None


def test_logout_after_acceptance_preserves_snapshot(attempt):
    admin, runtime, p = attempt
    with runtime.begin() as db:
        finish(db, p)
    with admin.begin() as db:
        before = dict(grant(db, p))
        db.execute(text("UPDATE sessions SET revoked_at=clock_timestamp() WHERE id=:session"), p)
        assert dict(grant(db, p)) == before


def test_rollback_discards_job_stored_and_grant_together(attempt):
    admin, runtime, p = attempt
    with runtime.connect() as db:
        tx = db.begin()
        finish(db, p)
        tx.rollback()
    with admin.connect() as db:
        assert grant(db, p) is None
        assert db.scalar(text("SELECT count(*) FROM document_index_jobs WHERE document_version_id=:ver"), p) == 0
        assert db.scalar(text("SELECT storage_status FROM document_versions WHERE id=:ver"), p) == "pending_upload"
        assert db.scalar(text("SELECT state FROM upload_recovery.attempts WHERE id=:token"), p) == "armed"


def test_unverified_attempt_does_not_create_job_or_grant_and_can_recover(attempt):
    admin, runtime, p = attempt
    with runtime.begin() as db:
        finish(db, p, verified=False)
    with admin.connect() as db:
        assert grant(db, p) is None
        assert db.scalar(text("SELECT count(*) FROM document_index_jobs WHERE document_version_id=:ver"), p) == 0
        assert db.scalar(text("SELECT state FROM upload_recovery.attempts WHERE id=:token"), p) == "uncertain"
        assert db.scalar(text("SELECT storage_status FROM document_versions WHERE id=:ver"), p) == "failed"
    with runtime.begin() as db:
        finish(db, p)
    with admin.connect() as db:
        assert grant(db, p) is not None


def test_concurrent_same_attempt_creates_exactly_one_grant(attempt):
    admin, runtime, p = attempt
    barrier = Barrier(2)
    def run():
        barrier.wait(timeout=5)
        with runtime.begin() as db:
            finish(db, p)
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(lambda _: run(), range(2)))
    with admin.connect() as db:
        assert db.scalar(text("SELECT count(*) FROM document_index_jobs WHERE document_version_id=:ver"), p) == 1
        assert db.scalar(text("SELECT count(*) FROM index_auth_grant.accepted WHERE version_id=:ver"), p) == 1


def test_injected_lost_commit_response_reconciles_without_new_grant(attempt, monkeypatch):
    """於真實 COMMIT 成功後注入呼叫端例外；未模擬網路切斷或 failover。"""
    admin, runtime, p = attempt
    with runtime.connect() as db:
        tx = db.begin()
        finish(db, p)
        transaction_type = type(tx)
        real_commit = transaction_type.commit
        def commit_then_lose_reply(current):
            real_commit(current)
            if current is tx:
                raise ConnectionError("synthetic lost commit response")
        with monkeypatch.context() as patch:
            patch.setattr(transaction_type, "commit", commit_then_lose_reply)
            with pytest.raises(ConnectionError, match="synthetic lost commit response"):
                tx.commit()
    with admin.connect() as db:
        before = dict(grant(db, p))
    # 受限 runtime 沿用同一使用者、Session 與冪等鍵查詢，結果僅允許對帳。
    with runtime.begin() as db:
        result = db.execute(text("""SELECT * FROM upload_recovery.claim(:tenant,:user,:session,:request,
          'synthetic',:digest,12,NULL)"""), {**p,"digest":"a"*64}).mappings().one()
        assert result["action"] == "verify" and result["attempt_id"] == p["token"]
        assert result["storage_key"] == p["key"] and result["generation"] == p["gen"]
    with admin.connect() as db:
        assert dict(grant(db, p)) == before
    with runtime.begin() as db:
        finish(db, p)
    with admin.connect() as db:
        assert dict(grant(db, p)) == before
        assert db.scalar(text("SELECT count(*) FROM document_index_jobs WHERE document_version_id=:ver"), p) == 1


def test_existing_other_tenant_user_session_and_attempt_cannot_be_mixed(attempt):
    """混搭的每個身分均實際存在，仍不可跨租戶或跨工作接受 grant。"""
    admin, runtime, original = attempt
    other = {"tenant":uuid4(), "user":uuid4(), "session":uuid4(), "request":uuid4()}
    other["email"] = f"{other['user']}@example.invalid"
    with admin.begin() as db:
        db.execute(text("INSERT INTO tenants(id,name) VALUES (:tenant,'other synthetic')"),other)
        db.execute(text("INSERT INTO users(id,email,password_hash) VALUES (:user,:email,'synthetic')"),other)
        db.execute(text("INSERT INTO memberships(tenant_id,user_id,role) VALUES (:tenant,:user,'staff')"),other)
        db.execute(text("INSERT INTO sessions(id,user_id,expires_at) VALUES (:session,:user,clock_timestamp()+interval '1 hour')"),other)
    with runtime.begin() as db:
        result = db.execute(text("""SELECT * FROM upload_recovery.claim(:tenant,:user,:session,:request,
          'synthetic',:digest,12,NULL)"""), {**other,"digest":"b"*64}).mappings().one()
    other.update({"doc":result["document_id"],"ver":result["version_id"],"gen":result["generation"],
                  "key":result["storage_key"],"token":result["attempt_id"]})
    combinations = (
        ({"tenant":other["tenant"]}, "P1201"), ({"user":other["user"]}, "P1201"),
        ({"session":other["session"]}, "P1201"), ({"request":other["request"]}, "P1202"),
        ({"ver":other["ver"]}, "P1202"), ({"gen":other["gen"]}, "P1202"),
        ({"token":other["token"]}, "P1202"),
        ({"tenant":other["tenant"],"user":other["user"],"session":other["session"]}, "P1202"),
        ({"request":other["request"],"ver":other["ver"],"gen":other["gen"],"token":other["token"]}, "P1202"),
    )
    for mixed, expected_sqlstate in combinations:
        with pytest.raises(DBAPIError) as exc, runtime.begin() as db:
            finish(db,original,**mixed)
        assert exc.value.orig.sqlstate == expected_sqlstate
    with admin.connect() as db:
        for item in (original,other):
            assert grant(db,item) is None
            assert db.scalar(text("SELECT count(*) FROM document_index_jobs WHERE document_version_id=:ver"),item) == 0
            assert db.scalar(text("SELECT state FROM upload_recovery.attempts WHERE id=:token"),item) == "armed"


@pytest.mark.parametrize("field", ["tenant", "user", "session", "request", "ver", "gen", "token"])
def test_each_mismatched_request_identity_cannot_accept(attempt, field):
    admin, runtime, p = attempt
    with pytest.raises(DBAPIError), runtime.begin() as db:
        finish(db, p, **{field: uuid4()})
    with admin.connect() as db:
        assert grant(db, p) is None
        assert db.scalar(text("SELECT count(*) FROM document_index_jobs WHERE document_version_id=:ver"), p) == 0


@pytest.mark.parametrize("first,commit_first", [("finish",True),("finish",False),("revoke",True),("revoke",False)])
def test_finish_and_revocation_serialize_with_commit_or_rollback(attempt, first, commit_first):
    """以 pg_blocking_pids 證明等待指定交易，不推測實際等待的單一資料列。"""
    admin, runtime, p = attempt
    first_engine = runtime if first == "finish" else admin
    second_engine = admin if first == "finish" else runtime
    conn = first_engine.connect()
    tx = conn.begin()
    try:
        pid = conn.scalar(text("SELECT pg_backend_pid()"))
        if first == "finish":
            finish(conn, p)
        else:
            conn.execute(text("DELETE FROM memberships WHERE (tenant_id,user_id)=(:tenant,:user)"), p)
        def second():
            with second_engine.begin() as db:
                db.exec_driver_sql("SET LOCAL application_name='grant_finish_revoke_race'")
                if first == "finish":
                    db.execute(text("DELETE FROM memberships WHERE (tenant_id,user_id)=(:tenant,:user)"), p)
                else:
                    finish(db, p)
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(second)
            try:
                deadline, waiting = time.monotonic()+5, False
                while time.monotonic()<deadline:
                    with admin.connect() as observer:
                        waiting = bool(observer.scalar(text("""SELECT count(*) FROM pg_stat_activity
                          WHERE application_name='grant_finish_revoke_race' AND wait_event_type='Lock'
                            AND :pid=ANY(pg_blocking_pids(pid))"""), {"pid": pid}))
                    if waiting:
                        break
                    time.sleep(0.02)
                assert waiting and not future.done()
            finally:
                if tx.is_active:
                    tx.commit() if commit_first else tx.rollback()
            if first == "revoke" and commit_first:
                with pytest.raises(DBAPIError):
                    future.result(timeout=5)
            else:
                future.result(timeout=5)
    finally:
        if tx.is_active:
            tx.rollback()
        conn.close()
    with admin.connect() as db:
        accepted = grant(db, p)
        assert (accepted is not None) == (commit_first if first == "finish" else not commit_first)
        member = db.scalar(text("SELECT count(*) FROM memberships WHERE (tenant_id,user_id)=(:tenant,:user)"), p)
        assert bool(member) == (first == "revoke" and not commit_first)


def test_grant_insert_failure_rolls_back_already_executed_updates(attempt):
    """在 accepted INSERT 階段強制失敗，確認先前 UPDATE 與 job INSERT 同筆回滾。"""
    admin, runtime, p = attempt
    with admin.begin() as db:
        db.exec_driver_sql("""CREATE FUNCTION index_auth_grant.reject_insert_test() RETURNS trigger
          LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'synthetic grant insert failure'; END $$""")
        db.exec_driver_sql("""CREATE TRIGGER reject_insert_test BEFORE INSERT ON index_auth_grant.accepted
          FOR EACH ROW EXECUTE FUNCTION index_auth_grant.reject_insert_test()""")
    try:
        with pytest.raises(DBAPIError) as exc, runtime.begin() as db:
            finish(db, p)
        assert "synthetic grant insert failure" in str(exc.value.orig)
        with admin.connect() as db:
            assert grant(db, p) is None
            assert db.scalar(text("SELECT count(*) FROM document_index_jobs WHERE document_version_id=:ver"), p) == 0
            assert db.scalar(text("SELECT storage_status FROM document_versions WHERE id=:ver"), p) == "pending_upload"
            assert db.scalar(text("SELECT state FROM upload_recovery.attempts WHERE id=:token"), p) == "armed"
    finally:
        with admin.begin() as db:
            db.exec_driver_sql("DROP TRIGGER reject_insert_test ON index_auth_grant.accepted")
            db.exec_driver_sql("DROP FUNCTION index_auth_grant.reject_insert_test()")


def test_runtime_cannot_forge_job_or_accepted_grant_directly(attempt):
    """使用真實 runtime 嘗試完整偽造入口，拒絕後不得留下任何 job 或 grant。"""
    admin, runtime, p = attempt
    with pytest.raises(DBAPIError) as role_error, runtime.begin() as db:
        db.exec_driver_sql("SET ROLE agent_upload_owner")
    assert role_error.value.orig.sqlstate == "42501"
    with pytest.raises(DBAPIError) as job_error, runtime.begin() as db:
        db.execute(text("INSERT INTO document_index_jobs(tenant_id,document_version_id) VALUES (:tenant,:ver)"), p)
    assert job_error.value.orig.sqlstate == "42501"
    with pytest.raises(DBAPIError) as grant_error, runtime.begin() as db:
        db.execute(text("""INSERT INTO index_auth_grant.accepted(job_id,namespace,tenant_id,document_id,version_id,
          actor_id,attempt_id,generation,storage_key,user_epoch,tenant_epoch,membership_epoch,document_epoch,acl_epoch)
          VALUES (:job,'documents',:tenant,:doc,:ver,:user,:token,:gen,:key,1,1,1,1,1)"""), {**p,"job": uuid4()})
    assert grant_error.value.orig.sqlstate == "42501"
    with admin.connect() as db:
        assert grant(db, p) is None
        assert db.scalar(text("SELECT count(*) FROM document_index_jobs WHERE document_version_id=:ver"), p) == 0


def test_wrong_attempt_generation_and_revoked_acl_do_not_accept(attempt):
    admin, runtime, p = attempt
    for overrides in ({"token": uuid4()}, {"gen": uuid4()}):
        with pytest.raises(DBAPIError) as exc, runtime.begin() as db:
            finish(db, p, **overrides)
        assert exc.value.orig.sqlstate == "P1202"
    with admin.begin() as db:
        db.execute(text("DELETE FROM document_user_acl WHERE (tenant_id,document_id,user_id)=(:tenant,:doc,:user)"), p)
    with pytest.raises(DBAPIError), runtime.begin() as db:
        finish(db, p)
    with admin.connect() as db:
        assert grant(db, p) is None
        assert db.scalar(text("SELECT count(*) FROM document_index_jobs WHERE document_version_id=:ver"), p) == 0


def test_session_expires_while_waiting_for_attempt_lock(attempt):
    admin, runtime, p = attempt
    with admin.begin() as db:
        expiry = db.scalar(text("UPDATE sessions SET expires_at=clock_timestamp()+interval '3 seconds' WHERE id=:session RETURNING expires_at"), p)
    blocker = admin.connect()
    tx = blocker.begin()
    try:
        blocker.execute(text("SELECT id FROM upload_recovery.attempts WHERE id=:token FOR UPDATE"), p)
        blocker_pid = blocker.scalar(text("SELECT pg_backend_pid()"))
        def run_finish():
            with runtime.begin() as db:
                finish(db, p)
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(run_finish)
            try:
                deadline, waiting = time.monotonic()+5, False
                while time.monotonic()<deadline:
                    with admin.connect() as db:
                        waiting = bool(db.scalar(text("""SELECT count(*) FROM pg_stat_activity
                          WHERE usename=:name AND wait_event_type='Lock' AND :blocker=ANY(pg_blocking_pids(pid))"""),
                          {"name": runtime.url.username, "blocker": blocker_pid}))
                    if waiting:
                        break
                    time.sleep(0.02)
                assert waiting
                deadline, expired = time.monotonic()+8, False
                while time.monotonic()<deadline:
                    with admin.connect() as db:
                        expired = db.scalar(text("SELECT clock_timestamp()>=:expiry"), {"expiry": expiry})
                    if expired:
                        break
                    time.sleep(0.02)
                assert expired
            finally:
                tx.rollback()
            with pytest.raises(DBAPIError) as exc:
                future.result(timeout=5)
            assert exc.value.orig.sqlstate == "P1201"
    finally:
        if tx.is_active:
            tx.rollback()
        blocker.close()
    with admin.connect() as db:
        assert grant(db, p) is None
        assert db.scalar(text("SELECT state FROM upload_recovery.attempts WHERE id=:token"), p) == "armed"


def test_grant_cannot_be_deleted_updated_or_truncated(attempt):
    admin, runtime, p = attempt
    with runtime.begin() as db:
        finish(db, p)
    for sql in ("DELETE FROM index_auth_grant.accepted WHERE version_id=:ver",
                "UPDATE index_auth_grant.accepted SET user_epoch=user_epoch WHERE version_id=:ver",
                "TRUNCATE index_auth_grant.accepted"):
        with pytest.raises(DBAPIError), admin.begin() as db:
            db.execute(text(sql), p)


def test_legacy_stored_job_is_not_granted_or_refreshed(attempt):
    admin, runtime, p = attempt
    legacy = {**p, "doc": uuid4(), "ver": uuid4(), "gen": uuid4(), "request": uuid4(), "token": None}
    legacy["key"] = f"{legacy['tenant']}/{legacy['doc']}/{legacy['ver']}/{legacy['gen']}.pdf"
    with admin.begin() as db:
        db.execute(text("INSERT INTO documents(id,tenant_id,title,owner_id) VALUES (:doc,:tenant,'legacy synthetic',:user)"), legacy)
        db.execute(text("INSERT INTO document_user_acl(tenant_id,document_id,user_id) VALUES (:tenant,:doc,:user)"), legacy)
        db.execute(text("""INSERT INTO document_versions(id,tenant_id,document_id,version,active_storage_key,
          sha256,idempotency_key,storage_status,recovery_managed)
          VALUES(:ver,:tenant,:doc,1,:key,:digest,:request,'stored',false)"""), {**legacy,"digest": "b"*64})
        db.execute(text("INSERT INTO document_index_jobs(tenant_id,document_version_id) VALUES(:tenant,:ver)"), legacy)
    with runtime.begin() as db:
        finish(db, legacy)
    with admin.connect() as db:
        assert grant(db, legacy) is None
        assert db.scalar(text("SELECT count(*) FROM document_index_jobs WHERE document_version_id=:ver"), legacy) == 1


def test_managed_stored_job_without_grant_is_not_retroactively_accepted(attempt):
    """模擬受管工作早於本原型入隊；僅測合成資料庫狀態。"""
    admin, runtime, p = attempt
    with admin.begin() as db:
        db.exec_driver_sql("SET LOCAL ROLE agent_upload_owner")
        db.execute(text("UPDATE upload_recovery.attempts SET state='stored' WHERE id=:token"), p)
        db.execute(text("UPDATE document_versions SET storage_status='stored' WHERE id=:ver"), p)
        db.execute(text("INSERT INTO document_index_jobs(tenant_id,document_version_id) VALUES(:tenant,:ver)"), p)
    with runtime.begin() as db:
        finish(db, p)
    with admin.connect() as db:
        assert grant(db, p) is None
        assert db.scalar(text("SELECT count(*) FROM document_index_jobs WHERE document_version_id=:ver"), p) == 1


def test_runtime_and_upload_owner_have_only_intended_grant_privileges(attempt):
    admin, runtime, p = attempt
    with admin.connect() as db:
        assert not db.scalar(text("SELECT has_table_privilege(:name,'index_auth_grant.accepted','SELECT,INSERT,UPDATE,DELETE,TRUNCATE')"),
                             {"name": runtime.url.username})
        assert db.scalar(text("SELECT has_table_privilege('agent_upload_owner','index_auth_grant.accepted','SELECT')"))
        assert db.scalar(text("SELECT has_table_privilege('agent_upload_owner','index_auth_grant.accepted','INSERT')"))
        assert not db.scalar(text("SELECT has_table_privilege('agent_upload_owner','index_auth_grant.accepted','UPDATE,DELETE,TRUNCATE')"))
        assert db.scalar(text("""SELECT pg_get_userbyid(proowner) FROM pg_proc WHERE
          oid='upload_recovery.finish(uuid,uuid,uuid,uuid,uuid,uuid,uuid,boolean)'::regprocedure AND prosecdef""")) == "agent_upload_owner"
    with pytest.raises(DBAPIError), runtime.begin() as db:
        db.execute(text("INSERT INTO index_auth_grant.accepted(job_id) VALUES (:id)"), {"id": uuid4()})


def test_preexisting_0012_stored_jobs_are_not_backfilled():
    """此案例須單獨在全新 0012 資料庫執行；verified 僅為合成 DB 狀態。"""
    engine = create_engine(os.environ["DATABASE_URL"])
    assert engine.url.host == "db" and engine.url.database == "registry_head"
    p = {"tenant":uuid4(), "user":uuid4(), "session":uuid4(), "request":uuid4()}
    p["email"] = f"{p['user']}@example.invalid"
    role, password = "old_job_"+secrets.token_hex(8), secrets.token_hex(24)
    with engine.begin() as db:
        assert db.scalar(text("SELECT to_regnamespace('index_auth_epoch')")) is None
        db.execute(text("INSERT INTO tenants(id,name) VALUES (:tenant,'synthetic')"), p)
        db.execute(text("INSERT INTO users(id,email,password_hash) VALUES (:user,:email,'synthetic')"), p)
        db.execute(text("INSERT INTO memberships(tenant_id,user_id,role) VALUES (:tenant,:user,'staff')"), p)
        db.execute(text("INSERT INTO sessions(id,user_id,expires_at) VALUES (:session,:user,clock_timestamp()+interval '1 hour')"), p)
        db.exec_driver_sql(f"CREATE ROLE {role} LOGIN PASSWORD '{password}' IN ROLE agent_runtime")
    runtime = create_engine(engine.url.set(username=role,password=password))
    with runtime.begin() as db:
        row = db.execute(text("""SELECT * FROM upload_recovery.claim(:tenant,:user,:session,:request,
          'synthetic',:digest,12,NULL)"""), {**p,"digest":"a"*64}).mappings().one()
        p.update({"doc":row["document_id"],"ver":row["version_id"],"gen":row["generation"],
                  "key":row["storage_key"],"token":row["attempt_id"]})
        finish(db,p)
    runtime.dispose()
    legacy = {**p,"doc":uuid4(),"ver":uuid4(),"gen":uuid4(),"request":uuid4(),"token":None}
    legacy["key"] = f"{legacy['tenant']}/{legacy['doc']}/{legacy['ver']}/{legacy['gen']}.pdf"
    with engine.begin() as db:
        db.execute(text("INSERT INTO documents(id,tenant_id,title,owner_id) VALUES (:doc,:tenant,'legacy',:user)"),legacy)
        db.execute(text("INSERT INTO document_user_acl(tenant_id,document_id,user_id) VALUES (:tenant,:doc,:user)"),legacy)
        db.execute(text("""INSERT INTO document_versions(id,tenant_id,document_id,version,active_storage_key,
          sha256,idempotency_key,storage_status,recovery_managed)
          VALUES(:ver,:tenant,:doc,1,:key,:digest,:request,'stored',false)"""),{**legacy,"digest":"b"*64})
        db.execute(text("INSERT INTO document_index_jobs(tenant_id,document_version_id) VALUES(:tenant,:ver)"),legacy)
        assert db.scalar(text("SELECT count(*) FROM document_index_jobs WHERE tenant_id=:tenant"),p) == 2
        for name in ("0013_index_auth_epoch.sql", "0014_index_auth_grant.sql"):
            db.connection.driver_connection.execute(Path("migrations/versions",name).read_text(encoding="utf-8"))
        assert db.scalar(text("SELECT count(*) FROM index_auth_grant.accepted")) == 0
    runtime = create_engine(engine.url.set(username=role,password=password))
    try:
        for item in (p,legacy):
            with runtime.begin() as db:
                finish(db,item)
        with engine.connect() as db:
            assert db.scalar(text("SELECT count(*) FROM index_auth_grant.accepted")) == 0
            assert db.scalar(text("SELECT count(*) FROM document_index_jobs WHERE tenant_id=:tenant"),p) == 2
    finally:
        runtime.dispose()
        engine.dispose()


def test_epoch_grant_then_0015_consume_install_keeps_worker_closed(attempt):
    """僅在交易中套用正式 0015_index_auth_consume；回滾後不保留角色或 schema。"""
    admin, runtime, p = attempt
    with runtime.begin() as db:
        finish(db,p)
    runtime.dispose()
    sql = Path("migrations/versions/0015_index_auth_consume.sql").read_text(encoding="utf-8")
    with admin.connect() as db:
        tx = db.begin()
        try:
            db.connection.driver_connection.execute(sql)
            assert db.scalar(text("SELECT to_regprocedure('index_worker.claim(uuid)') IS NOT NULL"))
            assert not db.scalar(text("SELECT has_function_privilege(:name,'index_worker.claim(uuid)','EXECUTE')"),
                                 {"name":runtime.url.username})
            assert db.scalar(text("SELECT count(*) FROM index_auth_grant.accepted WHERE version_id=:ver"),p) == 1
        finally:
            tx.rollback()
