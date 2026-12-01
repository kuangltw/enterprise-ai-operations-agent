"""一次性 PostgreSQL 驗證 0018 受控接受。"""
import os
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, text
from test_vector_metadata_postgres import completed_source

pytestmark = pytest.mark.skipif(
    os.getenv("RUN_VECTOR_ADMISSION_ISOLATED_TESTS") != "1",
    reason="需要一次性 0017 PostgreSQL",
)


def test_initial_admission_and_replay(completed_source):
    """接受及重播應回傳同一對識別，並在同交易建立收據。"""
    engine = create_engine(os.environ["DATABASE_URL"])
    assert engine.url.host == "db" and engine.url.database == "registry_head"
    source = completed_source
    with engine.connect() as db:
        tx = db.begin()
        try:
            assert db.scalar(text("SELECT version_num FROM alembic_version")) == "0017_vector_metadata"
            sql = Path("migrations/versions/0018_vector_admission.sql").read_text(encoding="utf-8")
            db.connection.driver_connection.execute(sql)
            db.exec_driver_sql("CREATE ROLE vector_admission_probe LOGIN IN ROLE agent_runtime")
            request = uuid4()
            args = {"tenant": source["tenant_id"], "job": source["job_id"], "model": "b" * 64, "request": request}
            db.exec_driver_sql("SET LOCAL SESSION AUTHORIZATION vector_admission_probe")
            call = text("SELECT * FROM vector_index.accept_initial(:tenant,:job,:model,:request)")
            first = db.execute(call, args).one()
            second = db.execute(call, args).one()
            assert first[0:2] == second[0:2]
            assert first[2] == "accepted" and second[2] == "replay"
            assert first[3] == second[3] == "pending"
        finally:
            tx.rollback()
    engine.dispose()

@pytest.fixture
def admission_env(completed_source):
    from uuid import uuid4
    engine = create_engine(os.environ["DATABASE_URL"])
    assert engine.url.host == "db" and engine.url.database == "registry_head"
    with engine.connect() as db:
        tx = db.begin()
        try:
            assert db.scalar(text("SELECT version_num FROM alembic_version")) == "0017_vector_metadata"
            db.connection.driver_connection.execute(Path("migrations/versions/0018_vector_admission.sql").read_text(encoding="utf-8"))
            db.exec_driver_sql("CREATE ROLE vector_admission_probe LOGIN IN ROLE agent_runtime")
            session = uuid4()
            db.execute(text("INSERT INTO public.sessions(id,user_id,expires_at) VALUES (:id,:actor,clock_timestamp()+interval '1 hour')"),
                       {"id": session, "actor": completed_source["actor_id"]})
            yield db, completed_source, session
        finally:
            tx.rollback()
    engine.dispose()


def _invoke(db, source, request, kind="initial", session=None, actor=None, tenant=None, model="b" * 64):
    args = {"tenant": tenant or source["tenant_id"], "source": source["job_id"], "model": model,
            "request": request, "actor": actor or source["actor_id"], "session": session}
    if kind == "initial":
        sql = "SELECT * FROM vector_index.accept_initial(:tenant,:source,:model,:request)"
    else:
        sql = "SELECT * FROM vector_index.accept_rebuild(:tenant,:actor,:session,:source,:model,:request)"
    return db.execute(text(sql), args).one()


def _expect_denied(db, sqlstate, action):
    from sqlalchemy.exc import DBAPIError
    savepoint = db.begin_nested()
    try:
        with pytest.raises(DBAPIError) as exc:
            action()
        assert exc.value.orig.sqlstate == sqlstate
    finally:
        savepoint.rollback()


def test_rebuild_accepts_new_epoch_and_replay_does_not_refresh(admission_env):
    db, source, session = admission_env
    # 變更會員會更新 epoch，原 initial 必須失效，但重新授權可使用新的 epoch。
    db.execute(text("UPDATE public.memberships SET role=role WHERE tenant_id=:t AND user_id=:u"),
               {"t": source["tenant_id"], "u": source["actor_id"]})
    db.exec_driver_sql("SET LOCAL SESSION AUTHORIZATION vector_admission_probe")
    _expect_denied(db, "42501", lambda: _invoke(db, source, uuid4()))
    request = uuid4()
    first = _invoke(db, source, request, kind="rebuild", session=session)
    assert first[2:] == ("accepted", "pending")
    assert _invoke(db, source, request, kind="rebuild", session=session)[:2] == first[:2]
    _expect_denied(db, "42501", lambda: _invoke(db, source, uuid4(), kind="rebuild", session=session, actor=uuid4()))
    _expect_denied(db, "42501", lambda: _invoke(db, source, uuid4(), kind="rebuild", session=uuid4()))
    _expect_denied(db, "42501", lambda: _invoke(db, source, uuid4(), tenant=uuid4()))
    _expect_denied(db, "22023", lambda: _invoke(db, source, request, kind="rebuild", session=session, model="c" * 64))


def test_rollback_keeps_no_admission_and_runtime_has_no_table_access(admission_env):
    db, source, _ = admission_env
    db.exec_driver_sql("SET LOCAL SESSION AUTHORIZATION vector_admission_probe")
    _expect_denied(db, "42501", lambda: db.execute(text("SELECT * FROM vector_index.admission")))
    request = uuid4()
    savepoint = db.begin_nested()
    first = _invoke(db, source, request)
    savepoint.rollback()
    second = _invoke(db, source, request)
    assert first[:2] != second[:2] and second[2] == "accepted"


def test_static_grant_without_admission_is_not_replayed(admission_env):
    db, source, _ = admission_env
    request = uuid4()
    db.execute(text("""INSERT INTO vector_index.grants(tenant_id,request_id,kind,source_parse_job_id,version_id,
       source_completion_hash,model_spec_hash,user_epoch,tenant_epoch,membership_epoch,document_epoch,acl_epoch)
       VALUES (:tenant_id,:request,'initial',:job_id,:version_id,'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa',
       :model,:user_epoch,:tenant_epoch,:membership_epoch,:document_epoch,:acl_epoch)"""),
       {**source, "request": request, "model": "b" * 64})
    db.exec_driver_sql("SET LOCAL SESSION AUTHORIZATION vector_admission_probe")
    _expect_denied(db, "55000", lambda: _invoke(db, source, request))

@pytest.mark.skipif(os.getenv("RUN_VECTOR_ADMISSION_CONCURRENCY_TESTS") != "1",
                    reason="需要已安裝 0018 的另一座一次性資料庫")
def test_same_request_concurrently_returns_one_acceptance(completed_source):
    import secrets
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    admin = create_engine(os.environ["DATABASE_URL"])
    assert admin.url.host == "db" and admin.url.database == "registry_head"
    login = "vector_concurrent_" + secrets.token_hex(6)
    password = secrets.token_hex(24)
    with admin.begin() as db:
        assert db.scalar(text("SELECT version_num FROM alembic_version")) == "0018_vector_admission"
        db.exec_driver_sql(f"CREATE ROLE {login} LOGIN PASSWORD '{password}' IN ROLE agent_runtime")
    runtime = create_engine(admin.url.set(username=login, password=password))
    gate, request = Barrier(2), uuid4()

    def accept():
        with runtime.begin() as db:
            gate.wait(timeout=5)
            return _invoke(db, completed_source, request)

    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: accept(), range(2)))
        assert results[0][:2] == results[1][:2]
        assert {row[2] for row in results} == {"accepted", "replay"}
        with admin.connect() as db:
            assert db.scalar(text("SELECT count(*) FROM vector_index.admission WHERE tenant_id=:t AND grant_id=:g"),
                             {"t": completed_source["tenant_id"], "g": results[0][0]}) == 1
    finally:
        runtime.dispose()
        admin.dispose()

@pytest.mark.skipif(os.getenv("RUN_VECTOR_ADMISSION_CONCURRENCY_TESTS") != "1",
                    reason="需要已安裝 0018 的另一座一次性資料庫")
def test_rebuild_replay_checks_expiry_after_waiting_for_job_lock(completed_source):
    import secrets
    import time
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from sqlalchemy.exc import DBAPIError

    admin = create_engine(os.environ["DATABASE_URL"])
    login, password = "vector_expiry_" + secrets.token_hex(6), secrets.token_hex(24)
    session, request = uuid4(), uuid4()
    with admin.begin() as db:
        assert db.scalar(text("SELECT version_num FROM alembic_version")) == "0018_vector_admission"
        db.exec_driver_sql(f"CREATE ROLE {login} LOGIN PASSWORD '{password}' IN ROLE agent_runtime")
        db.execute(text("INSERT INTO public.sessions(id,user_id,expires_at) VALUES (:id,:actor,clock_timestamp()+interval '1 hour')"),
                   {"id": session, "actor": completed_source["actor_id"]})
    runtime = create_engine(admin.url.set(username=login, password=password))
    with runtime.begin() as db:
        first = _invoke(db, completed_source, request, kind="rebuild", session=session)
    with admin.begin() as db:
        db.execute(text("UPDATE public.sessions SET expires_at=clock_timestamp()+interval '0.8 seconds' WHERE id=:id"),
                   {"id": session})
    started, pid = Event(), []

    def replay():
        with runtime.begin() as db:
            pid.append(db.scalar(text("SELECT pg_backend_pid()")))
            started.set()
            return _invoke(db, completed_source, request, kind="rebuild", session=session)

    try:
        with admin.connect() as holder, ThreadPoolExecutor(max_workers=1) as pool:
            transaction = holder.begin()
            holder.execute(text("SELECT id FROM vector_index.jobs WHERE tenant_id=:t AND id=:j FOR UPDATE"),
                           {"t": completed_source["tenant_id"], "j": first[1]})
            future = pool.submit(replay)
            assert started.wait(5)
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                with admin.connect() as observer:
                    if observer.scalar(text("SELECT cardinality(pg_blocking_pids(:pid)) > 0"), {"pid": pid[0]}):
                        break
                time.sleep(0.05)
            else:
                pytest.fail("重播未等待 job 列鎖")
            holder.execute(text("SELECT pg_sleep(1)"))
            transaction.commit()
            with pytest.raises(DBAPIError) as exc:
                future.result(timeout=5)
            assert exc.value.orig.sqlstate == "42501"
        with admin.connect() as db:
            assert db.scalar(text("SELECT count(*) FROM vector_index.admission WHERE tenant_id=:t AND grant_id=:g"),
                             {"t": completed_source["tenant_id"], "g": first[0]}) == 1
    finally:
        runtime.dispose()
        admin.dispose()


def test_initial_replay_does_not_refresh_epoch_and_acl_aba_denies_new_initial(admission_env):
    db, source, _ = admission_env
    request = uuid4()
    db.exec_driver_sql("SET LOCAL SESSION AUTHORIZATION vector_admission_probe")
    first = _invoke(db, source, request)
    db.exec_driver_sql("RESET SESSION AUTHORIZATION")
    db.execute(text("DELETE FROM public.document_user_acl WHERE tenant_id=:t AND document_id=:d AND user_id=:u"),
               {"t": source["tenant_id"], "d": source["document_id"], "u": source["actor_id"]})
    db.exec_driver_sql("SET LOCAL SESSION AUTHORIZATION vector_admission_probe")
    _expect_denied(db, "42501", lambda: _invoke(db, source, request))
    db.exec_driver_sql("RESET SESSION AUTHORIZATION")
    db.execute(text("INSERT INTO public.document_user_acl(tenant_id,document_id,user_id) VALUES (:t,:d,:u)"),
               {"t": source["tenant_id"], "d": source["document_id"], "u": source["actor_id"]})
    db.exec_driver_sql("SET LOCAL SESSION AUTHORIZATION vector_admission_probe")
    replay = _invoke(db, source, request)
    assert replay[:2] == first[:2] and replay[2] == "replay"
    _expect_denied(db, "42501", lambda: _invoke(db, source, uuid4(), model="e" * 64))
    db.exec_driver_sql("RESET SESSION AUTHORIZATION")
    assert db.scalar(text("SELECT acl_epoch FROM vector_index.grants WHERE tenant_id=:t AND id=:g"),
                     {"t": source["tenant_id"], "g": first[0]}) == source["acl_epoch"]


def test_runtime_rejects_cross_role_and_noninherited_column_privilege(admission_env):
    db, source, _ = admission_env
    db.exec_driver_sql("CREATE ROLE vector_unsafe NOLOGIN")
    db.exec_driver_sql("GRANT SELECT (id) ON vector_index.jobs TO vector_unsafe")
    db.exec_driver_sql("GRANT vector_unsafe TO vector_admission_probe WITH INHERIT FALSE, SET FALSE, ADMIN TRUE")
    db.exec_driver_sql("SET LOCAL SESSION AUTHORIZATION vector_admission_probe")
    _expect_denied(db, "42501", lambda: _invoke(db, source, uuid4()))
    db.exec_driver_sql("RESET SESSION AUTHORIZATION")
    db.exec_driver_sql("REVOKE vector_unsafe FROM vector_admission_probe")
    db.exec_driver_sql("GRANT agent_index_broker TO vector_admission_probe")
    db.exec_driver_sql("SET LOCAL SESSION AUTHORIZATION vector_admission_probe")
    _expect_denied(db, "42501", lambda: _invoke(db, source, uuid4()))
    db.exec_driver_sql("RESET SESSION AUTHORIZATION")
    db.exec_driver_sql("REVOKE agent_index_broker FROM vector_admission_probe")
    db.exec_driver_sql("SET LOCAL SESSION AUTHORIZATION vector_admission_probe")
    db.exec_driver_sql("SET LOCAL ROLE agent_runtime")
    _expect_denied(db, "42501", lambda: _invoke(db, source, uuid4()))

@pytest.mark.parametrize("inherit", [True, False])
def test_runtime_rejects_auth_epoch_owner_membership(admission_env, inherit):
    db, source, _ = admission_env
    options = "INHERIT TRUE, SET TRUE, ADMIN FALSE" if inherit else "INHERIT FALSE, SET FALSE, ADMIN TRUE"
    db.exec_driver_sql(f"GRANT agent_auth_epoch_owner TO vector_admission_probe WITH {options}")
    db.exec_driver_sql("SET LOCAL SESSION AUTHORIZATION vector_admission_probe")
    _expect_denied(db, "42501", lambda: _invoke(db, source, uuid4()))


def test_initial_ignores_original_session_and_revoked_replay_stays_revoked(admission_env):
    db, source, new_session = admission_env
    db.execute(text("UPDATE public.sessions SET created_at=created_at-interval '2 hours', revoked_at=clock_timestamp(), expires_at=clock_timestamp()-interval '1 second' "
                    "WHERE user_id=:u AND id<>:new_session"), {"u": source["actor_id"], "new_session": new_session})
    request = uuid4()
    db.exec_driver_sql("SET LOCAL SESSION AUTHORIZATION vector_admission_probe")
    first = _invoke(db, source, request)
    db.exec_driver_sql("RESET SESSION AUTHORIZATION")
    db.execute(text("UPDATE vector_index.jobs SET status='revoked',revoked_at=clock_timestamp(),revoke_reason='cancelled' "
                    "WHERE tenant_id=:t AND id=:j"), {"t": source["tenant_id"], "j": first[1]})
    db.exec_driver_sql("SET LOCAL SESSION AUTHORIZATION vector_admission_probe")
    replay = _invoke(db, source, request)
    assert replay[:2] == first[:2] and replay[2:] == ("replay", "revoked")
    _expect_denied(db, "22023", lambda: _invoke(db, source, uuid4()))


@pytest.mark.parametrize("change", ["user_disabled", "tenant_suspended", "viewer", "owner_changed", "source_processing"])
def test_initial_rejects_inactive_source_and_auth_state(admission_env, change):
    db, source, _ = admission_env
    args = {"t": source["tenant_id"], "u": source["actor_id"], "d": source["document_id"], "j": source["job_id"]}
    if change == "user_disabled":
        db.execute(text("UPDATE public.users SET status='disabled' WHERE id=:u"), args)
    elif change == "tenant_suspended":
        db.execute(text("UPDATE public.tenants SET status='suspended' WHERE id=:t"), args)
    elif change == "viewer":
        db.execute(text("UPDATE public.memberships SET role='viewer' WHERE tenant_id=:t AND user_id=:u"), args)
    elif change == "owner_changed":
        args["other"] = uuid4()
        db.execute(text("INSERT INTO public.users(id,email,password_hash) VALUES (:other,:email,'synthetic')"),
                   {**args, "email": f"{args['other']}@example.invalid"})
        db.execute(text("UPDATE public.documents SET owner_id=:other WHERE tenant_id=:t AND id=:d"), args)
    else:
        db.execute(text("UPDATE public.document_index_jobs SET status='processing',completion_hash=NULL WHERE id=:j"), args)
    db.exec_driver_sql("SET LOCAL SESSION AUTHORIZATION vector_admission_probe")
    _expect_denied(db, "42501", lambda: _invoke(db, source, uuid4()))


def test_private_helper_roles_and_admission_immutability(admission_env):
    db, source, _ = admission_env
    request = uuid4()
    db.exec_driver_sql("SET LOCAL SESSION AUTHORIZATION vector_admission_probe")
    first = _invoke(db, source, request)
    _expect_denied(db, "42501", lambda: db.execute(text("SELECT * FROM vector_index.accept_internal(:t,NULL,NULL,:j,:m,:r,'initial')"),
        {"t": source["tenant_id"], "j": source["job_id"], "m": "b" * 64, "r": uuid4()}))
    db.exec_driver_sql("RESET SESSION AUTHORIZATION")
    for role in ("agent_index_broker", "agent_index_writer"):
        assert not db.scalar(text("SELECT has_function_privilege(:role,'vector_index.accept_initial(uuid,uuid,text,uuid)','EXECUTE')"), {"role": role})
    db.exec_driver_sql("SET LOCAL session_replication_role = replica")
    _expect_denied(db, "P0001", lambda: db.execute(text("UPDATE vector_index.admission SET issuer_name=issuer_name WHERE tenant_id=:t AND grant_id=:g"),
                                                    {"t": source["tenant_id"], "g": first[0]}))
    _expect_denied(db, "P0001", lambda: db.execute(text("DELETE FROM vector_index.admission WHERE tenant_id=:t AND grant_id=:g"),
                                                    {"t": source["tenant_id"], "g": first[0]}))
    _expect_denied(db, "P0001", lambda: db.execute(text("TRUNCATE vector_index.admission")))


def _live_runtime(source):
    import secrets
    admin = create_engine(os.environ["DATABASE_URL"])
    assert admin.url.host == "db" and admin.url.database == "registry_head"
    login, password = "vector_race_" + secrets.token_hex(6), secrets.token_hex(24)
    with admin.begin() as db:
        assert db.scalar(text("SELECT version_num FROM alembic_version")) == "0018_vector_admission"
        db.exec_driver_sql(f"CREATE ROLE {login} LOGIN PASSWORD '{password}' IN ROLE agent_runtime")
    return admin, create_engine(admin.url.set(username=login, password=password))


def _wait_for_block(admin, pid):
    import time
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        with admin.connect() as observer:
            if observer.scalar(text("SELECT cardinality(pg_blocking_pids(:pid)) > 0"), {"pid": pid}):
                return
        time.sleep(0.05)
    pytest.fail("預期的交易鎖等待未發生")


@pytest.mark.skipif(os.getenv("RUN_VECTOR_ADMISSION_CONCURRENCY_TESTS") != "1", reason="需要一次性 0018 資料庫")
def test_different_requests_same_initial_concurrently_only_one_accepts(completed_source):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from sqlalchemy.exc import DBAPIError

    admin, runtime = _live_runtime(completed_source)
    gate = Barrier(2)
    def accept(_):
        try:
            with runtime.begin() as db:
                gate.wait(timeout=5)
                return _invoke(db, completed_source, uuid4())[2]
        except DBAPIError as exc:
            return exc.orig.sqlstate
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            assert sorted(pool.map(accept, range(2))) == ["22023", "accepted"]
        with admin.connect() as db:
            assert db.scalar(text("SELECT count(*) FROM vector_index.grants WHERE tenant_id=:t AND source_parse_job_id=:j AND kind='initial'"),
                             {"t": completed_source["tenant_id"], "j": completed_source["job_id"]}) == 1
    finally:
        runtime.dispose()
        admin.dispose()


@pytest.mark.skipif(os.getenv("RUN_VECTOR_ADMISSION_CONCURRENCY_TESTS") != "1", reason="需要一次性 0018 資料庫")
def test_new_rebuild_epoch_fk_wait_then_expiry_rolls_back_all_three_tables(completed_source):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from sqlalchemy.exc import DBAPIError

    admin, runtime = _live_runtime(completed_source)
    session, request = uuid4(), uuid4()
    with admin.begin() as db:
        db.execute(text("INSERT INTO public.sessions(id,user_id,expires_at) VALUES (:id,:u,clock_timestamp()+interval '0.8 seconds')"),
                   {"id": session, "u": completed_source["actor_id"]})
    started, pid = Event(), []
    def accept():
        with runtime.begin() as db:
            pid.append(db.scalar(text("SELECT pg_backend_pid()")))
            started.set()
            return _invoke(db, completed_source, request, kind="rebuild", session=session)
    try:
        with admin.connect() as holder, ThreadPoolExecutor(max_workers=1) as pool:
            transaction = holder.begin()
            holder.execute(text("SELECT value FROM index_auth_epoch.history WHERE value=:epoch FOR UPDATE"),
                           {"epoch": completed_source["user_epoch"]})
            future = pool.submit(accept)
            assert started.wait(5)
            _wait_for_block(admin, pid[0])
            holder.execute(text("SELECT pg_sleep(1)"))
            transaction.commit()
            with pytest.raises(DBAPIError) as exc:
                future.result(timeout=5)
            assert exc.value.orig.sqlstate == "42501"
        with admin.connect() as db:
            params = {"t": completed_source["tenant_id"], "request": request}
            assert db.scalar(text("SELECT count(*) FROM vector_index.grants WHERE tenant_id=:t AND request_id=:request"), params) == 0
            assert db.scalar(text("SELECT count(*) FROM vector_index.jobs WHERE tenant_id=:t"), params) == 0
            assert db.scalar(text("SELECT count(*) FROM vector_index.admission WHERE tenant_id=:t"), params) == 0
    finally:
        runtime.dispose()
        admin.dispose()


@pytest.mark.skipif(os.getenv("RUN_VECTOR_ADMISSION_CONCURRENCY_TESTS") != "1", reason="需要一次性 0018 資料庫")
@pytest.mark.parametrize("accept_first", [True, False])
def test_acceptance_and_membership_revocation_serialize(completed_source, accept_first):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from sqlalchemy.exc import DBAPIError

    admin, runtime = _live_runtime(completed_source)
    started, pid = Event(), []
    params = {"t": completed_source["tenant_id"], "u": completed_source["actor_id"]}
    def revoke():
        with admin.begin() as db:
            pid.append(db.scalar(text("SELECT pg_backend_pid()")))
            started.set()
            db.execute(text("UPDATE public.memberships SET role='viewer' WHERE tenant_id=:t AND user_id=:u"), params)
    def accept():
        with runtime.begin() as db:
            pid.append(db.scalar(text("SELECT pg_backend_pid()")))
            started.set()
            return _invoke(db, completed_source, uuid4())
    try:
        holder_engine = runtime if accept_first else admin
        with holder_engine.connect() as holder, ThreadPoolExecutor(max_workers=1) as pool:
            transaction = holder.begin()
            if accept_first:
                assert _invoke(holder, completed_source, uuid4())[2] == "accepted"
                future = pool.submit(revoke)
            else:
                holder.execute(text("UPDATE public.memberships SET role='viewer' WHERE tenant_id=:t AND user_id=:u"), params)
                future = pool.submit(accept)
            assert started.wait(5)
            _wait_for_block(admin, pid[0])
            transaction.commit()
            if accept_first:
                future.result(timeout=5)
            else:
                with pytest.raises(DBAPIError) as exc:
                    future.result(timeout=5)
                assert exc.value.orig.sqlstate == "42501"
        with runtime.connect() as db:
            _expect_denied(db, "42501", lambda: _invoke(db, completed_source, uuid4(), model="c" * 64))
    finally:
        runtime.dispose()
        admin.dispose()
