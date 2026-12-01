"""一次性 PostgreSQL 驗證 0019 單租戶向量 Worker 領用、租約、重試與取消。"""
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
from threading import Barrier, Event
import time
from uuid import uuid4

import psycopg
import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import DBAPIError
from test_vector_metadata_postgres import completed_source

pytestmark = pytest.mark.skipif(
    os.getenv("RUN_VECTOR_WORKER_CLAIM_ISOLATED_TESTS") != "1",
    reason="需要一次性 0018/0019 PostgreSQL",
)

SQL_0019 = Path("migrations/versions/0019_vector_worker_claim.sql").read_text(encoding="utf-8")


def _engine():
    engine = create_engine(os.environ["DATABASE_URL"])
    assert engine.url.host == "db" and engine.url.database == "registry_head"
    return engine


def _role_engine(role: str):
    base = create_engine(os.environ["DATABASE_URL"])
    url = base.url.set(username=role, password="probe-password")
    base.dispose()
    return create_engine(url)


def _register_worker(db, role_name: str, tenant_id, *, create_role: bool = True):
    if create_role:
        db.exec_driver_sql(
            f"CREATE ROLE {role_name} LOGIN PASSWORD 'probe-password'"
        )
        db.exec_driver_sql(
            f"GRANT agent_vector_worker TO {role_name} WITH INHERIT TRUE, SET FALSE, ADMIN FALSE"
        )
    oid = db.scalar(text("SELECT oid FROM pg_roles WHERE rolname=:r"), {"r": role_name})
    db.execute(
        text(
            "INSERT INTO vector_index.worker_login_identities(login_name, login_oid, tenant_id, purpose) "
            "VALUES (:n, :o, :t, 'vector_worker')"
        ),
        {"n": role_name, "o": oid, "t": tenant_id},
    )
    binding_id = db.scalar(
        text(
            "INSERT INTO vector_index.worker_bindings(login_name, login_oid, tenant_id, purpose) "
            "VALUES (:n, :o, :t, 'vector_worker') RETURNING binding_id"
        ),
        {"n": role_name, "o": oid, "t": tenant_id},
    )
    return binding_id


def _accept_job(db, runtime_role: str, source: dict, *, kind: str = "initial", model_hash: str = "b" * 64, session=None):
    db.execute(text(f"SET LOCAL SESSION AUTHORIZATION {runtime_role}"))
    if kind == "initial":
        row = db.execute(
            text("SELECT * FROM vector_index.accept_initial(:t, :j, :m, :r)"),
            {"t": source["tenant_id"], "j": source["job_id"], "m": model_hash, "r": uuid4()},
        ).one()
    else:
        row = db.execute(
            text("SELECT * FROM vector_index.accept_rebuild(:t, :a, :s, :j, :m, :r)"),
            {
                "t": source["tenant_id"],
                "a": source["actor_id"],
                "s": session,
                "j": source["job_id"],
                "m": model_hash,
                "r": uuid4(),
            },
        ).one()
    db.exec_driver_sql("RESET SESSION AUTHORIZATION")
    return row


def _expect_sqlstate(fn, expected: str):
    with pytest.raises(DBAPIError) as exc:
        fn()
    assert exc.value.orig.sqlstate == expected


def _wait_for_block(admin, blocked_pid: int):
    deadline = time.monotonic() + 5.0
    with admin.connect() as db:
        while time.monotonic() < deadline:
            if db.scalar(text("SELECT cardinality(pg_blocking_pids(:p)) > 0"), {"p": blocked_pid}):
                return
            time.sleep(0.02)
    raise AssertionError(f"backend {blocked_pid} did not block in time")


def _wait_for_no_other_clients(db):
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        others = db.scalar(
            text("SELECT count(*) FROM pg_stat_activity WHERE backend_type = 'client backend' AND pid <> pg_backend_pid()")
        )
        if others == 0:
            return
        time.sleep(0.02)


@pytest.fixture
def claim_env(completed_source):
    engine = _engine()
    with engine.connect() as db:
        _wait_for_no_other_clients(db)
        db.rollback()
        tx = db.begin()
        try:
            assert db.scalar(text("SELECT version_num FROM alembic_version")) == "0018_vector_admission"
            db.connection.driver_connection.execute(SQL_0019)
            db.exec_driver_sql("CREATE ROLE rt_probe LOGIN IN ROLE agent_runtime")
            binding_a = _register_worker(db, "vw_tenant_a", completed_source["tenant_id"])
            tenant_b = uuid4()
            db.execute(text("INSERT INTO public.tenants(id, name, status) VALUES (:id, :n, 'active')"),
                       {"id": tenant_b, "n": f"tenant-b-{tenant_b}"})
            binding_b = _register_worker(db, "vw_tenant_b", tenant_b)
            grant_id, job_id, _, _ = _accept_job(db, "rt_probe", completed_source)
            yield db, completed_source, {
                "grant_id": grant_id,
                "job_id": job_id,
                "binding_a": binding_a,
                "tenant_b": tenant_b,
                "binding_b": binding_b,
            }
        finally:
            tx.rollback()
    engine.dispose()


@pytest.mark.parametrize(
    "drift",
    [
        "default_acl_superuser",
        "default_acl_owner",
        "pg_read_all_data",
        "pg_write_all_data",
        "cross_core_role",
        "non_read_committed",
        "replica_role",
    ],
)
def test_0019_preflight_rejects_privilege_and_session_drift(completed_source, drift):
    engine = _engine()
    with engine.connect() as db:
        _wait_for_no_other_clients(db)
        db.rollback()
        tx = db.begin()
        try:
            if drift == "non_read_committed":
                db.exec_driver_sql("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            assert db.scalar(text("SELECT version_num FROM alembic_version")) == "0018_vector_admission"
            if drift != "non_read_committed":
                db.exec_driver_sql("CREATE ROLE drift_probe NOLOGIN")
            if drift == "default_acl_superuser":
                db.exec_driver_sql("ALTER DEFAULT PRIVILEGES GRANT SELECT ON TABLES TO drift_probe")
            elif drift == "default_acl_owner":
                db.exec_driver_sql("SET LOCAL ROLE agent_vector_owner")
                db.exec_driver_sql("ALTER DEFAULT PRIVILEGES GRANT SELECT ON TABLES TO drift_probe")
                db.exec_driver_sql("RESET ROLE")
            elif drift == "pg_read_all_data":
                db.exec_driver_sql("GRANT pg_read_all_data TO drift_probe")
            elif drift == "pg_write_all_data":
                db.exec_driver_sql("GRANT pg_write_all_data TO drift_probe")
            elif drift == "cross_core_role":
                db.exec_driver_sql("GRANT agent_runtime TO agent_index_broker")
            elif drift == "replica_role":
                db.exec_driver_sql("SET LOCAL session_replication_role = replica")
            nested = db.begin_nested()
            try:
                with pytest.raises(psycopg.Error):
                    db.connection.driver_connection.execute(SQL_0019)
            finally:
                nested.rollback()
            assert db.scalar(text("SELECT to_regclass('vector_index.leases')")) is None
        finally:
            tx.rollback()
    engine.dispose()


def test_role_closure_mutual_exclusion_and_zero_table_access(claim_env):
    db, source, info = claim_env
    job_id = info["job_id"]

    # agent_vector_worker 無法直接存取敏感表或 accept_*，也無法 SET ROLE
    db.exec_driver_sql("SET LOCAL SESSION AUTHORIZATION vw_tenant_a")
    assert db.scalar(text("SELECT vector_index.worker_ready()")) is True
    for table in (
        "public.document_chunks",
        "public.document_storage_keys",
        "public.document_versions",
        "public.document_index_jobs",
        "index_auth_grant.accepted",
        "index_auth_epoch.history",
        "vector_index.grants",
        "vector_index.jobs",
        "vector_index.admission",
        "vector_index.worker_login_identities",
        "vector_index.worker_bindings",
        "vector_index.builds",
        "vector_index.leases",
    ):
        nested = db.begin_nested()
        try:
            _expect_sqlstate(lambda t=table: db.execute(text(f"SELECT 1 FROM {t} LIMIT 1")), "42501")
        finally:
            nested.rollback()

    for stmt in (
        "SELECT * FROM vector_index.accept_initial(gen_random_uuid(), gen_random_uuid(), repeat('a', 64), gen_random_uuid())",
        "SELECT * FROM vector_index.lock_source(gen_random_uuid(), gen_random_uuid())",
        "SELECT * FROM vector_index.scope('vector_worker')",
    ):
        nested = db.begin_nested()
        try:
            _expect_sqlstate(lambda s=stmt: db.execute(text(s)), "42501")
        finally:
            nested.rollback()

    nested = db.begin_nested()
    try:
        _expect_sqlstate(lambda: db.exec_driver_sql("SET LOCAL ROLE agent_vector_worker"), "42501")
    finally:
        nested.rollback()
    db.exec_driver_sql("RESET SESSION AUTHORIZATION")

    # agent_runtime 不可執行 worker RPC
    db.exec_driver_sql("SET LOCAL SESSION AUTHORIZATION rt_probe")
    for stmt in (
        "SELECT vector_index.worker_ready()",
        "SELECT * FROM vector_index.candidates()",
        f"SELECT * FROM vector_index.claim('{job_id}', gen_random_uuid(), 60)",
    ):
        nested = db.begin_nested()
        try:
            _expect_sqlstate(lambda s=stmt: db.execute(text(s)), "42501")
        finally:
            nested.rollback()
    db.exec_driver_sql("RESET SESSION AUTHORIZATION")

    # 授予額外角色（包含 INHERIT FALSE, SET FALSE, ADMIN TRUE）或雙向混授即遭 42501
    for grant_sql in (
        "GRANT agent_runtime TO vw_tenant_a WITH INHERIT FALSE, SET FALSE, ADMIN TRUE",
        "GRANT pg_read_all_data TO vw_tenant_a",
        "GRANT pg_write_all_data TO vw_tenant_a",
        "GRANT agent_auth_epoch_owner TO vw_tenant_a",
    ):
        nested = db.begin_nested()
        try:
            db.exec_driver_sql(grant_sql)
            db.exec_driver_sql("SET LOCAL SESSION AUTHORIZATION vw_tenant_a")
            _expect_sqlstate(lambda: db.execute(text("SELECT vector_index.worker_ready()")), "42501")
        finally:
            nested.rollback()

    # 反向混授：agent_runtime 登入獲授 agent_vector_worker（含 INHERIT FALSE, SET FALSE, ADMIN TRUE）或 0019 表權限後呼叫 accept_initial 遭 42501
    for bad_rt_sql in (
        "GRANT agent_vector_worker TO rt_probe WITH INHERIT FALSE, SET FALSE, ADMIN TRUE",
        "GRANT SELECT ON vector_index.leases TO rt_probe",
        "GRANT SELECT ON vector_index.worker_bindings TO rt_probe",
    ):
        nested = db.begin_nested()
        try:
            db.exec_driver_sql(bad_rt_sql)
            db.exec_driver_sql("SET LOCAL SESSION AUTHORIZATION rt_probe")
            _expect_sqlstate(
                lambda: db.execute(
                    text("SELECT * FROM vector_index.accept_initial(:t, :j, :m, :r)"),
                    {"t": source["tenant_id"], "j": source["job_id"], "m": "e" * 64, "r": uuid4()},
                ),
                "42501",
            )
        finally:
            nested.rollback()


def test_oid_pinning_and_binding_retirement_rotation(claim_env):
    db, source, info = claim_env
    job_id = info["job_id"]
    binding_1 = info["binding_a"]

    # 1. vw_tenant_a 先領用建立租約
    db.exec_driver_sql("SET LOCAL SESSION AUTHORIZATION vw_tenant_a")
    claimed = db.execute(
        text("SELECT * FROM vector_index.claim(:j, :n, 60)"),
        {"j": job_id, "n": uuid4()},
    ).one()
    db.exec_driver_sql("RESET SESSION AUTHORIZATION")

    # 2. 退休 binding_1 並建立 binding_2（同一登入）
    db.execute(
        text("UPDATE vector_index.worker_bindings SET state='retired', retired_at=clock_timestamp() WHERE binding_id=:b"),
        {"b": binding_1},
    )
    oid_a = db.scalar(text("SELECT oid FROM pg_roles WHERE rolname='vw_tenant_a'"))
    binding_2 = db.scalar(
        text(
            "INSERT INTO vector_index.worker_bindings(login_name, login_oid, tenant_id, purpose) "
            "VALUES ('vw_tenant_a', :o, :t, 'vector_worker') RETURNING binding_id"
        ),
        {"o": oid_a, "t": source["tenant_id"]},
    )
    assert binding_2 != binding_1

    # 3. binding_2 不可取消或重試 binding_1 的未過期租約
    db.exec_driver_sql("SET LOCAL SESSION AUTHORIZATION vw_tenant_a")
    assert db.scalar(
        text("SELECT vector_index.cancel_lease(:j, :tok, :bld, :gen, :b, 'cancelled')"),
        {
            "j": job_id,
            "tok": claimed.lease_token,
            "bld": claimed.build_id,
            "gen": claimed.source_generation,
            "b": binding_1,
        },
    ) is False
    assert db.scalar(
        text("SELECT vector_index.cancel_lease(:j, :tok, :bld, :gen, :b, 'cancelled')"),
        {
            "j": job_id,
            "tok": claimed.lease_token,
            "bld": claimed.build_id,
            "gen": claimed.source_generation,
            "b": binding_2,
        },
    ) is False
    nested = db.begin_nested()
    try:
        _expect_sqlstate(
            lambda: db.execute(
                text("SELECT * FROM vector_index.retry_job(:j, :tok, :bld, :gen, 'transient_error')"),
                {"j": job_id, "tok": claimed.lease_token, "bld": claimed.build_id, "gen": claimed.source_generation},
            ),
            "42501",
        )
    finally:
        nested.rollback()
    db.exec_driver_sql("RESET SESSION AUTHORIZATION")

    # 4. 刪除後重建同名角色（OID 變更）立即被拒絕
    db.exec_driver_sql("REVOKE agent_vector_worker FROM vw_tenant_a")
    db.exec_driver_sql("DROP ROLE vw_tenant_a")
    db.exec_driver_sql("CREATE ROLE vw_tenant_a LOGIN")
    db.exec_driver_sql("GRANT agent_vector_worker TO vw_tenant_a WITH INHERIT TRUE, SET FALSE, ADMIN FALSE")
    db.exec_driver_sql("SET LOCAL SESSION AUTHORIZATION vw_tenant_a")
    nested = db.begin_nested()
    try:
        _expect_sqlstate(lambda: db.execute(text("SELECT vector_index.worker_ready()")), "42501")
    finally:
        nested.rollback()
    db.exec_driver_sql("RESET SESSION AUTHORIZATION")


def test_static_orphan_without_admission_and_cross_tenant_isolation(claim_env):
    db, source, info = claim_env

    # 插入缺 admission 的 0017 靜態列
    orphan_grant = db.scalar(
        text(
            "INSERT INTO vector_index.grants (tenant_id, request_id, kind, source_parse_job_id, version_id, "
            "source_completion_hash, model_spec_hash, user_epoch, tenant_epoch, membership_epoch, document_epoch, acl_epoch) "
            "VALUES (:t, :r, 'rebuild', :sj, :v, :ch, :mh, :ue, :te, :me, :de, :ae) RETURNING id"
        ),
        {
            "t": source["tenant_id"],
            "r": uuid4(),
            "sj": source["job_id"],
            "v": source["version_id"],
            "ch": "a" * 64,
            "mh": "c" * 64,
            "ue": source["user_epoch"],
            "te": source["tenant_epoch"],
            "me": source["membership_epoch"],
            "de": source["document_epoch"],
            "ae": source["acl_epoch"],
        },
    )
    orphan_job = db.scalar(
        text("INSERT INTO vector_index.jobs(tenant_id, grant_id) VALUES (:t, :g) RETURNING id"),
        {"t": source["tenant_id"], "g": orphan_grant},
    )

    # Tenant A 只看見有 admission 的 job_id，看不見 orphan_job
    db.exec_driver_sql("SET LOCAL SESSION AUTHORIZATION vw_tenant_a")
    assert db.scalars(text("SELECT job_id FROM vector_index.candidates()")).all() == [info["job_id"]]
    assert db.execute(text("SELECT * FROM vector_index.claim(:j, :n, 60)"), {"j": orphan_job, "n": uuid4()}).all() == []
    assert db.scalar(
        text("SELECT vector_index.cancel_lease(:j, :tok, :bld, :gen, :b, 'cancelled')"),
        {"j": orphan_job, "tok": uuid4(), "bld": uuid4(), "gen": source["generation"], "b": info["binding_a"]},
    ) is False
    db.exec_driver_sql("RESET SESSION AUTHORIZATION")
    assert db.scalar(text("SELECT status FROM vector_index.jobs WHERE id=:j"), {"j": orphan_job}) == "pending"

    # Tenant B 無法看見或操作 Tenant A 工作
    db.exec_driver_sql("SET LOCAL SESSION AUTHORIZATION vw_tenant_b")
    assert db.scalars(text("SELECT job_id FROM vector_index.candidates()")).all() == []
    assert db.execute(text("SELECT * FROM vector_index.claim(:j, :n, 60)"), {"j": info["job_id"], "n": uuid4()}).all() == []
    assert db.scalar(
        text("SELECT vector_index.cancel_lease(:j, :tok, :bld, :gen, :b, 'cancelled')"),
        {"j": info["job_id"], "tok": uuid4(), "bld": uuid4(), "gen": source["generation"], "b": info["binding_b"]},
    ) is False
    rec = db.execute(
        text("SELECT * FROM vector_index.reconcile_lease(:j, :tok, :bld, :gen)"),
        {"j": info["job_id"], "tok": uuid4(), "bld": uuid4(), "gen": source["generation"]},
    ).one()
    assert rec.lease_found is False
    db.exec_driver_sql("RESET SESSION AUTHORIZATION")


def test_rebuild_uses_new_grant_epochs_and_ignores_expired_session(claim_env):
    db, source, info = claim_env

    # 先將原本 initial 工作取消或改以新 model_hash 測試：模擬會員角色降為 viewer 再恢復（新 membership_epoch），並建立已過期 session
    db.execute(
        text("UPDATE public.memberships SET role='viewer' WHERE tenant_id=:t AND user_id=:u"),
        {"t": source["tenant_id"], "u": source["actor_id"]},
    )
    db.execute(
        text("UPDATE public.memberships SET role='manager' WHERE tenant_id=:t AND user_id=:u"),
        {"t": source["tenant_id"], "u": source["actor_id"]},
    )
    sess = uuid4()
    db.execute(
        text("INSERT INTO public.sessions(id, user_id, expires_at) VALUES (:s, :u, clock_timestamp() + interval '1 hour')"),
        {"s": sess, "u": source["actor_id"]},
    )
    _, rebuild_job_id, outcome, _ = _accept_job(
        db, "rt_probe", source, kind="rebuild", model_hash="d" * 64, session=sess
    )
    assert outcome == "accepted"

    # 讓原 Session 立即過期，不應影響已接受的 rebuild 工作領用與重試
    db.execute(
        text(
            "UPDATE public.sessions SET created_at = clock_timestamp() - interval '2 hours', "
            "expires_at = clock_timestamp() - interval '1 second' WHERE id=:s"
        ),
        {"s": sess},
    )

    db.exec_driver_sql("SET LOCAL SESSION AUTHORIZATION vw_tenant_a")
    claimed = db.execute(
        text("SELECT * FROM vector_index.claim(:j, :n, 60)"),
        {"j": rebuild_job_id, "n": uuid4()},
    ).one()
    assert claimed.claim_outcome == "claimed"
    assert claimed.attempt_count == 1
    retried = db.execute(
        text("SELECT * FROM vector_index.retry_job(:j, :tok, :bld, :gen, 'transient_error')"),
        {"j": rebuild_job_id, "tok": claimed.lease_token, "bld": claimed.build_id, "gen": claimed.source_generation},
    ).one()
    assert retried.job_status == "retry_wait"
    db.exec_driver_sql("RESET SESSION AUTHORIZATION")


@pytest.mark.parametrize("dimension", ["user", "tenant", "membership", "document_owner", "document_acl"])
def test_five_epoch_revocation_and_aba_converges_to_revoked(claim_env, dimension):
    db, source, info = claim_env
    job_id = info["job_id"]

    # 先由 worker 領用，隨後於租約期間觸發各維度撤權 + ABA 重建
    db.exec_driver_sql("SET LOCAL SESSION AUTHORIZATION vw_tenant_a")
    claimed = db.execute(text("SELECT * FROM vector_index.claim(:j, :n, 60)"), {"j": job_id, "n": uuid4()}).one()
    db.exec_driver_sql("RESET SESSION AUTHORIZATION")

    if dimension == "user":
        db.execute(text("UPDATE public.users SET status='disabled' WHERE id=:u"), {"u": source["actor_id"]})
        db.execute(text("UPDATE public.users SET status='active' WHERE id=:u"), {"u": source["actor_id"]})
    elif dimension == "tenant":
        db.execute(text("UPDATE public.tenants SET status='suspended' WHERE id=:t"), {"t": source["tenant_id"]})
        db.execute(text("UPDATE public.tenants SET status='active' WHERE id=:t"), {"t": source["tenant_id"]})
    elif dimension == "membership":
        db.execute(text("DELETE FROM public.memberships WHERE tenant_id=:t AND user_id=:u"),
                   {"t": source["tenant_id"], "u": source["actor_id"]})
        db.execute(text("INSERT INTO public.memberships(tenant_id, user_id, role) VALUES (:t, :u, 'admin')"),
                   {"t": source["tenant_id"], "u": source["actor_id"]})
    elif dimension == "document_owner":
        other = uuid4()
        db.execute(text("INSERT INTO public.users(id, email, password_hash, status) VALUES (:id, :e, 'h', 'active')"),
                   {"id": other, "e": f"other-{other}@example.com"})
        db.execute(text("UPDATE public.documents SET owner_id=:o WHERE id=:d"), {"o": other, "d": source["document_id"]})
        db.execute(text("UPDATE public.documents SET owner_id=:o WHERE id=:d"), {"o": source["actor_id"], "d": source["document_id"]})
    elif dimension == "document_acl":
        # 即使存在角色級 document_acl，刪除直接 document_user_acl 後仍必拒，且重建 ABA 亦必拒
        db.execute(text("INSERT INTO public.document_acl(tenant_id, document_id, role) VALUES (:t, :d, 'admin')"),
                   {"t": source["tenant_id"], "d": source["document_id"]})
        db.execute(text("DELETE FROM public.document_user_acl WHERE tenant_id=:t AND document_id=:d AND user_id=:u"),
                   {"t": source["tenant_id"], "d": source["document_id"], "u": source["actor_id"]})
        db.execute(text("INSERT INTO public.document_user_acl(tenant_id, document_id, user_id) VALUES (:t, :d, :u)"),
                   {"t": source["tenant_id"], "d": source["document_id"], "u": source["actor_id"]})

    # 持有租約呼叫 retry_job 必須忽略 transient_error 並強制收斂為 revoked
    db.exec_driver_sql("SET LOCAL SESSION AUTHORIZATION vw_tenant_a")
    res = db.execute(
        text("SELECT * FROM vector_index.retry_job(:j, :tok, :bld, :gen, 'transient_error')"),
        {"j": job_id, "tok": claimed.lease_token, "bld": claimed.build_id, "gen": claimed.source_generation},
    ).one()
    assert res.job_status == "revoked"
    assert res.outcome_code == "authorization_revoked"
    db.exec_driver_sql("RESET SESSION AUTHORIZATION")


def test_claim_nonce_idempotency_retry_limits_and_always_triggers(claim_env):
    db, source, info = claim_env
    job_id = info["job_id"]
    nonce_1 = uuid4()

    db.exec_driver_sql("SET LOCAL SESSION AUTHORIZATION vw_tenant_a")
    first = db.execute(text("SELECT * FROM vector_index.claim(:j, :n, 60)"), {"j": job_id, "n": nonce_1}).one()
    replay = db.execute(text("SELECT * FROM vector_index.claim(:j, :n, 60)"), {"j": job_id, "n": nonce_1}).one()
    assert (first.lease_id, first.lease_token, first.build_id, first.expires_at, first.attempt_count) == (
        replay.lease_id, replay.lease_token, replay.build_id, replay.expires_at, replay.attempt_count
    )
    assert first.claim_outcome == "claimed" and replay.claim_outcome == "replayed"

    # 不同工作不可重用同一 claim_nonce
    nested = db.begin_nested()
    try:
        _expect_sqlstate(
            lambda: db.execute(text("SELECT * FROM vector_index.claim(:j, :n, 60)"), {"j": uuid4(), "n": nonce_1}),
            "22023",
        )
    finally:
        nested.rollback()

    # 無效錯誤碼或取消原因遭 22023 拒絕
    for bad_stmt in (
        f"SELECT * FROM vector_index.retry_job('{job_id}', '{first.lease_token}', '{first.build_id}', '{first.source_generation}', 'bad_reason')",
        f"SELECT vector_index.cancel_lease('{job_id}', '{first.lease_token}', '{first.build_id}', '{first.source_generation}', '{info['binding_a']}', 'bad_reason')",
    ):
        nested = db.begin_nested()
        try:
            _expect_sqlstate(lambda s=bad_stmt: db.execute(text(s)), "22023")
        finally:
            nested.rollback()

    # 第 1 次 transient_error -> retry_wait (+5s)
    r1 = db.execute(
        text("SELECT * FROM vector_index.retry_job(:j, :tok, :bld, :gen, 'transient_error')"),
        {"j": job_id, "tok": first.lease_token, "bld": first.build_id, "gen": first.source_generation},
    ).one()
    assert r1.job_status == "retry_wait" and r1.attempt_count == 1
    # 已釋放的 nonce_1 不可復活，且處於 backoff 期間新 nonce 也領不到
    assert db.execute(text("SELECT * FROM vector_index.claim(:j, :n, 60)"), {"j": job_id, "n": nonce_1}).all() == []
    assert db.execute(text("SELECT * FROM vector_index.claim(:j, :n, 60)"), {"j": job_id, "n": uuid4()}).all() == []
    db.exec_driver_sql("RESET SESSION AUTHORIZATION")

    # 測試 ENABLE ALWAYS TRIGGER 在 replica 模式下依然阻擋延長 expires_at、逆轉終態及篡改 builds / worker_*
    db.exec_driver_sql("SET LOCAL session_replication_role = replica")
    for bad_update in (
        ("UPDATE vector_index.leases SET expires_at = expires_at + interval '1 hour' WHERE lease_id=:l", {"l": first.lease_id}),
        ("UPDATE vector_index.builds SET state = 'abandoned', abandoned_at = clock_timestamp(), abandon_reason = 'cancelled' WHERE id=:b", {"b": first.build_id}),
        ("UPDATE vector_index.worker_bindings SET tenant_id = gen_random_uuid() WHERE binding_id=:b", {"b": info["binding_a"]}),
        ("DELETE FROM vector_index.worker_login_identities WHERE login_name = 'vw_tenant_a'", {}),
    ):
        nested = db.begin_nested()
        try:
            with pytest.raises(DBAPIError):
                db.execute(text(bad_update[0]), bad_update[1])
        finally:
            nested.rollback()
    db.exec_driver_sql("SET LOCAL session_replication_role = origin")

    # 跨 binding 重用 claim_nonce 必遭 42501，且新 binding 無法透過 reconcile_lease 查到舊 binding 租約
    db.execute(
        text("UPDATE vector_index.worker_bindings SET state='retired', retired_at=clock_timestamp() WHERE binding_id=:b"),
        {"b": info["binding_a"]},
    )
    # 退休且無新 active binding 時 worker_ready 遭 42501
    db.exec_driver_sql("SET LOCAL SESSION AUTHORIZATION vw_tenant_a")
    nested = db.begin_nested()
    try:
        _expect_sqlstate(lambda: db.execute(text("SELECT vector_index.worker_ready()")), "42501")
    finally:
        nested.rollback()
    db.exec_driver_sql("RESET SESSION AUTHORIZATION")

    oid_a = db.scalar(text("SELECT oid FROM pg_roles WHERE rolname='vw_tenant_a'"))
    db.execute(
        text("INSERT INTO vector_index.worker_bindings(login_name, login_oid, tenant_id, purpose) VALUES ('vw_tenant_a', :o, :t, 'vector_worker')"),
        {"o": oid_a, "t": source["tenant_id"]},
    )
    db.exec_driver_sql("SET LOCAL SESSION AUTHORIZATION vw_tenant_a")
    nested = db.begin_nested()
    try:
        _expect_sqlstate(lambda: db.execute(text("SELECT * FROM vector_index.claim(:j, :n, 60)"), {"j": job_id, "n": nonce_1}), "42501")
    finally:
        nested.rollback()
    rec_cross_bind = db.execute(
        text("SELECT * FROM vector_index.reconcile_lease(:j, :tok, :bld, :gen)"),
        {"j": job_id, "tok": first.lease_token, "bld": first.build_id, "gen": first.source_generation},
    ).one()
    assert rec_cross_bind.lease_found is False
    db.exec_driver_sql("RESET SESSION AUTHORIZATION")


def test_nonempty_0018_upgrade_and_cancel_lease_reasons_and_retry_exhaustion(completed_source):
    """驗證非空 0018 庫升級 0019、cancel_lease 三種原因正向收斂，以及 retry_exhausted / permanent_error。"""
    engine = _engine()
    with engine.connect() as db:
        _wait_for_no_other_clients(db)
        db.rollback()
        tx = db.begin()
        try:
            assert db.scalar(text("SELECT version_num FROM alembic_version")) == "0018_vector_admission"
            db.exec_driver_sql("CREATE ROLE rt_upg LOGIN IN ROLE agent_runtime")

            # 在 0018 建立有收據與無收據之 pending 與 revoked 資料列
            _, j_adm_pending, _, _ = _accept_job(db, "rt_upg", completed_source, model_hash="1" * 64)
            _, j_adm_revoked, _, _ = _accept_job(db, "rt_upg", completed_source, model_hash="2" * 64)
            db.execute(
                text("UPDATE vector_index.jobs SET status='revoked', revoked_at=clock_timestamp(), revoke_reason='cancelled' WHERE id=:j"),
                {"j": j_adm_revoked},
            )
            orphan_g = db.scalar(
                text(
                    "INSERT INTO vector_index.grants (tenant_id, request_id, kind, source_parse_job_id, version_id, "
                    "source_completion_hash, model_spec_hash, user_epoch, tenant_epoch, membership_epoch, document_epoch, acl_epoch) "
                    "VALUES (:t, :r, 'rebuild', :sj, :v, :ch, :mh, :ue, :te, :me, :de, :ae) RETURNING id"
                ),
                {
                    "t": completed_source["tenant_id"], "r": uuid4(), "sj": completed_source["job_id"],
                    "v": completed_source["version_id"], "ch": "a" * 64, "mh": "3" * 64,
                    "ue": completed_source["user_epoch"], "te": completed_source["tenant_epoch"],
                    "me": completed_source["membership_epoch"], "de": completed_source["document_epoch"],
                    "ae": completed_source["acl_epoch"],
                },
            )
            j_orphan = db.scalar(
                text("INSERT INTO vector_index.jobs(tenant_id, grant_id) VALUES (:t, :g) RETURNING id"),
                {"t": completed_source["tenant_id"], "g": orphan_g},
            )

            # 含既有 pending/revoked 列的 0018 庫必須成功升級至 0019，且 protect_jobs_row 維持 ENABLE ALWAYS
            db.connection.driver_connection.execute(SQL_0019)
            assert db.scalar(text(
                "SELECT tgenabled FROM pg_trigger WHERE tgrelid='vector_index.jobs'::regclass AND tgname='protect_jobs_row'"
            )) == "A"

            binding = _register_worker(db, "vw_upg", completed_source["tenant_id"])

            # 1. cancel_lease('cancelled') 與 cancel_lease('authorization_revoked') 正向收斂 + 重播 false + reconcile_lease
            _, j_cancel, _, _ = _accept_job(db, "rt_upg", completed_source, model_hash="4" * 64)
            _, j_auth_rev, _, _ = _accept_job(db, "rt_upg", completed_source, model_hash="5" * 64)
            db.exec_driver_sql("SET LOCAL SESSION AUTHORIZATION vw_upg")
            c1 = db.execute(text("SELECT * FROM vector_index.claim(:j, :n, 60)"), {"j": j_cancel, "n": uuid4()}).one()
            assert db.scalar(
                text("SELECT vector_index.cancel_lease(:j, :tok, :bld, :gen, :b, 'cancelled')"),
                {"j": j_cancel, "tok": c1.lease_token, "bld": c1.build_id, "gen": c1.source_generation, "b": binding},
            ) is True
            assert db.scalar(
                text("SELECT vector_index.cancel_lease(:j, :tok, :bld, :gen, :b, 'cancelled')"),
                {"j": j_cancel, "tok": c1.lease_token, "bld": c1.build_id, "gen": c1.source_generation, "b": binding},
            ) is False
            rec1 = db.execute(
                text("SELECT * FROM vector_index.reconcile_lease(:j, :tok, :bld, :gen)"),
                {"j": j_cancel, "tok": c1.lease_token, "bld": c1.build_id, "gen": c1.source_generation},
            ).one()
            assert rec1.lease_state == "cancelled" and rec1.job_status == "revoked" and rec1.revoke_reason == "cancelled"

            c2 = db.execute(text("SELECT * FROM vector_index.claim(:j, :n, 60)"), {"j": j_auth_rev, "n": uuid4()}).one()
            assert db.scalar(
                text("SELECT vector_index.cancel_lease(:j, :tok, :bld, :gen, :b, 'authorization_revoked')"),
                {"j": j_auth_rev, "tok": c2.lease_token, "bld": c2.build_id, "gen": c2.source_generation, "b": binding},
            ) is True
            rec2 = db.execute(
                text("SELECT * FROM vector_index.reconcile_lease(:j, :tok, :bld, :gen)"),
                {"j": j_auth_rev, "tok": c2.lease_token, "bld": c2.build_id, "gen": c2.source_generation},
            ).one()
            assert rec2.lease_state == "revoked" and rec2.end_reason == "authorization_revoked" and rec2.job_status == "revoked"

            # 2. permanent_error 首次即轉 failed
            _, j_perm, _, _ = _accept_job(db, "rt_upg", completed_source, model_hash="6" * 64)
            db.exec_driver_sql("SET LOCAL SESSION AUTHORIZATION vw_upg")
            cp = db.execute(text("SELECT * FROM vector_index.claim(:j, :n, 60)"), {"j": j_perm, "n": uuid4()}).one()
            rp = db.execute(
                text("SELECT * FROM vector_index.retry_job(:j, :tok, :bld, :gen, 'permanent_error')"),
                {"j": j_perm, "tok": cp.lease_token, "bld": cp.build_id, "gen": cp.source_generation},
            ).one()
            assert rp.job_status == "failed" and rp.outcome_code == "permanent_error"
            db.exec_driver_sql("RESET SESSION AUTHORIZATION")

            # 3. 完整 3 次重試上限（利用 1s TTL 逾期模擬退避後再領與第 3 次 retry_exhausted）
            _, j_exh, _, _ = _accept_job(db, "rt_upg", completed_source, model_hash="7" * 64)
            db.exec_driver_sql("SET LOCAL SESSION AUTHORIZATION vw_upg")
            t1 = db.execute(text("SELECT * FROM vector_index.claim(:j, :n, 1)"), {"j": j_exh, "n": uuid4()}).one()
            time.sleep(1.1)
            t2 = db.execute(text("SELECT * FROM vector_index.claim(:j, :n, 1)"), {"j": j_exh, "n": uuid4()}).one()
            assert t2.attempt_count == 2
            time.sleep(1.1)
            t3 = db.execute(text("SELECT * FROM vector_index.claim(:j, :n, 60)"), {"j": j_exh, "n": uuid4()}).one()
            assert t3.attempt_count == 3
            r3 = db.execute(
                text("SELECT * FROM vector_index.retry_job(:j, :tok, :bld, :gen, 'transient_error')"),
                {"j": j_exh, "tok": t3.lease_token, "bld": t3.build_id, "gen": t3.source_generation},
            ).one()
            assert r3.job_status == "failed" and r3.attempt_count == 3 and r3.outcome_code == "retry_exhausted"

            # 4. 既有無收據 orphan 仍不可領，既有 admitted pending 可領且撤權後 claim() 收斂為 revoked
            assert db.execute(text("SELECT * FROM vector_index.claim(:j, :n, 60)"), {"j": j_orphan, "n": uuid4()}).all() == []
            db.exec_driver_sql("RESET SESSION AUTHORIZATION")
            db.execute(text("UPDATE public.memberships SET role='viewer' WHERE tenant_id=:t AND user_id=:u"),
                       {"t": completed_source["tenant_id"], "u": completed_source["actor_id"]})
            db.exec_driver_sql("SET LOCAL SESSION AUTHORIZATION vw_upg")
            assert db.execute(text("SELECT * FROM vector_index.claim(:j, :n, 60)"), {"j": j_adm_pending, "n": uuid4()}).all() == []
            db.exec_driver_sql("RESET SESSION AUTHORIZATION")
            assert db.scalar(text("SELECT status FROM vector_index.jobs WHERE id=:j"), {"j": j_adm_pending}) == "revoked"
        finally:
            tx.rollback()
    engine.dispose()


@pytest.fixture
def live_0019_env(completed_source):
    """建立已提交至 0019 的獨立測試環境，供多連線並發測試使用。"""
    import secrets

    suffix = secrets.token_hex(4)
    rt_role = f"rt_conc_{suffix}"
    w1_role = f"vw_conc_1_{suffix}"
    w2_role = f"vw_conc_2_{suffix}"
    engine = _engine()
    with engine.connect() as db:
        _wait_for_no_other_clients(db)
        db.rollback()
    with engine.begin() as db:
        if db.scalar(text("SELECT to_regclass('vector_index.leases')")) is None:
            assert db.scalar(text("SELECT version_num FROM alembic_version")) == "0018_vector_admission"
            db.connection.driver_connection.execute(SQL_0019)
        db.exec_driver_sql(f"CREATE ROLE {rt_role} LOGIN IN ROLE agent_runtime")
        b1 = _register_worker(db, w1_role, completed_source["tenant_id"])
        oid_1 = db.scalar(text("SELECT oid FROM pg_roles WHERE rolname=:r"), {"r": w1_role})
        b2_user = _register_worker(db, w2_role, completed_source["tenant_id"])
        _, job_id, _, _ = _accept_job(db, rt_role, completed_source)
    w1 = _role_engine(w1_role)
    w2 = _role_engine(w2_role)
    yield engine, w1, w2, completed_source, {"job_id": job_id, "b1": b1, "b2": b2_user, "oid_1": oid_1}
    w1.dispose()
    w2.dispose()
    engine.dispose()


@pytest.mark.skipif(os.getenv("RUN_VECTOR_WORKER_CLAIM_CONCURRENCY_TESTS") != "1", reason="需要一次性 0019 並發資料庫")
def test_concurrent_dual_claim_and_expiry_takeover_fencing(live_0019_env):
    admin, w1, w2, source, info = live_0019_env
    job_id = info["job_id"]
    gate = Barrier(2)

    def try_claim(eng, ttl: int):
        with eng.begin() as db:
            gate.wait(timeout=5)
            rows = db.execute(text("SELECT * FROM vector_index.claim(:j, :n, :ttl)"),
                              {"j": job_id, "n": uuid4(), "ttl": ttl}).all()
            return rows[0] if rows else None

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(try_claim, w1, 1)
        f2 = pool.submit(try_claim, w2, 1)
        r1, r2 = f1.result(timeout=5), f2.result(timeout=5)
    winners = [r for r in (r1, r2) if r is not None]
    assert len(winners) == 1
    first = winners[0]
    winner_eng = w1 if r1 is not None else w2
    other_eng = w2 if r1 is not None else w1
    first_nonce_check = first.lease_token

    # 未過期前不得搶佔
    with other_eng.begin() as db:
        assert db.execute(text("SELECT * FROM vector_index.claim(:j, :n, 60)"), {"j": job_id, "n": uuid4()}).all() == []

    # 等待 TTL=1s 過期後由另一位接手
    time.sleep(1.5)
    with other_eng.begin() as db:
        takeover = db.execute(text("SELECT * FROM vector_index.claim(:j, :n, 60)"), {"j": job_id, "n": uuid4()}).one()
    assert takeover.attempt_count == 2
    assert takeover.lease_token != first_nonce_check
    assert takeover.build_id != first.build_id

    # 舊持有人呼叫 retry_job 遭 42501，呼叫 cancel_lease 回 false 且不傷及 takeover，reconcile_lease 只見 expired
    with winner_eng.begin() as db:
        _expect_sqlstate(
            lambda: db.execute(
                text("SELECT * FROM vector_index.retry_job(:j, :tok, :bld, :gen, 'transient_error')"),
                {"j": job_id, "tok": first.lease_token, "bld": first.build_id, "gen": first.source_generation},
            ),
            "42501",
        )
    with winner_eng.begin() as db:
        assert db.scalar(
            text("SELECT vector_index.cancel_lease(:j, :tok, :bld, :gen, :b, 'cancelled')"),
            {"j": job_id, "tok": first.lease_token, "bld": first.build_id, "gen": first.source_generation, "b": first.binding_id},
        ) is False
        rec = db.execute(
            text("SELECT * FROM vector_index.reconcile_lease(:j, :tok, :bld, :gen)"),
            {"j": job_id, "tok": first.lease_token, "bld": first.build_id, "gen": first.source_generation},
        ).one()
        assert rec.lease_found is True and rec.lease_state == "expired" and rec.end_reason == "lease_expired"

    # 接手者取消與重播冪等 + 斷線對帳
    with other_eng.begin() as db:
        assert db.scalar(
            text("SELECT vector_index.cancel_lease(:j, :tok, :bld, :gen, :b, 'watchdog_timeout')"),
            {"j": job_id, "tok": takeover.lease_token, "bld": takeover.build_id, "gen": takeover.source_generation, "b": takeover.binding_id},
        ) is True
        assert db.scalar(
            text("SELECT vector_index.cancel_lease(:j, :tok, :bld, :gen, :b, 'watchdog_timeout')"),
            {"j": job_id, "tok": takeover.lease_token, "bld": takeover.build_id, "gen": takeover.source_generation, "b": takeover.binding_id},
        ) is False
        rec2 = db.execute(
            text("SELECT * FROM vector_index.reconcile_lease(:j, :tok, :bld, :gen)"),
            {"j": job_id, "tok": takeover.lease_token, "bld": takeover.build_id, "gen": takeover.source_generation},
        ).one()
        assert rec2.lease_state == "failed" and rec2.job_status == "failed" and rec2.error_code == "watchdog_timeout"


@pytest.mark.skipif(os.getenv("RUN_VECTOR_WORKER_CLAIM_CONCURRENCY_TESTS") != "1", reason="需要一次性 0019 並發資料庫")
@pytest.mark.parametrize("revoke_first", [True, False])
def test_claim_and_revocation_serialize_with_lock_wait(live_0019_env, revoke_first):
    admin, w1, _, source, info = live_0019_env
    job_id = info["job_id"]
    started, pid = Event(), []

    def do_revoke():
        with admin.begin() as db:
            pid.append(db.scalar(text("SELECT pg_backend_pid()")))
            started.set()
            db.execute(text("UPDATE public.memberships SET role='viewer' WHERE tenant_id=:t AND user_id=:u"),
                       {"t": source["tenant_id"], "u": source["actor_id"]})

    def do_claim():
        with w1.begin() as db:
            pid.append(db.scalar(text("SELECT pg_backend_pid()")))
            started.set()
            return db.execute(text("SELECT * FROM vector_index.claim(:j, :n, 60)"), {"j": job_id, "n": uuid4()}).all()

    holder_eng = admin if revoke_first else w1
    with holder_eng.connect() as holder, ThreadPoolExecutor(max_workers=1) as pool:
        tx = holder.begin()
        if revoke_first:
            holder.execute(text("UPDATE public.memberships SET role='viewer' WHERE tenant_id=:t AND user_id=:u"),
                           {"t": source["tenant_id"], "u": source["actor_id"]})
            fut = pool.submit(do_claim)
        else:
            res = holder.execute(text("SELECT * FROM vector_index.claim(:j, :n, 60)"), {"j": job_id, "n": uuid4()}).one()
            assert res.claim_outcome == "claimed"
            fut = pool.submit(do_revoke)
        assert started.wait(5)
        _wait_for_block(admin, pid[0])
        tx.commit()
        result = fut.result(timeout=5)
        if revoke_first:
            assert result == []
            with admin.connect() as db:
                assert db.scalar(text("SELECT status FROM vector_index.jobs WHERE id=:j"), {"j": job_id}) == "revoked"
        else:
            with w1.begin() as db:
                rev = db.execute(
                    text("SELECT * FROM vector_index.retry_job(:j, :tok, :bld, :gen, 'transient_error')"),
                    {"j": job_id, "tok": res.lease_token, "bld": res.build_id, "gen": res.source_generation},
                ).one()
                assert rev.job_status == "revoked" and rev.outcome_code == "authorization_revoked"
