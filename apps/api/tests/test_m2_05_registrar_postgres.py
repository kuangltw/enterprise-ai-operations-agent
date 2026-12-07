"""M2-05-1／2 整合：產品 VectorJobRegistrar 對真實 PostgreSQL（0024）的 verify_ready、run_once、
唯讀掃描（W4）、鎖競爭與雙 Registrar 並行（P8）、commit-after-timeout 收斂（P7）。

只在拋棄式資料庫執行（`scripts/testing/run_m2_05_postgres_isolated.py`），夾具沿用
`test_m2_05_candidates_postgres.py`；每個測試用自己的租戶並以 `tenant_id` 限定掃描範圍，
避免其他測試留下的候選影響計數。
"""
import os
import threading
import time

import pytest
from sqlalchemy import text
from sqlalchemy.exc import OperationalError

from src.vector_job_registrar import (
    RegistrarConfig,
    UnsafeWorkerConfiguration,
    VectorJobRegistrar,
    build_registrar_engine,
    derive_initial_request_key,
)
from test_m2_05_candidates_postgres import (  # noqa: F401
    HYBRID_HASH,
    _add_job,
    _job_order,
    admin,
    logins,
    tenant,
)

pytestmark = pytest.mark.skipif(
    os.getenv("RUN_M2_05_POSTGRES_TESTS") != "1",
    reason="需要一次性 0024 PostgreSQL（scripts/testing/run_m2_05_postgres_isolated.py）",
)


def _registrar(admin, name, password, tenant_id, model=HYBRID_HASH):
    url = admin.url.set(username=name, password=password).render_as_string(hide_password=False)
    config = RegistrarConfig(database_url=url, model_spec_hash=model, tenant_id=tenant_id)
    engine = build_registrar_engine(config)
    return VectorJobRegistrar(engine, config), engine


def _registrar_login(logins):
    """依設計 §7.3 建角：agent_runtime 以 INHERIT TRUE, SET FALSE, ADMIN FALSE 授予。"""
    return logins.role("GRANT agent_runtime TO {r} WITH INHERIT TRUE, SET FALSE, ADMIN FALSE")


def test_verify_ready_and_run_once_register_completed_sources_then_converge(admin, logins, tenant):
    """合法 completed 來源由產品 run_once 登錄為 accepted，第二輪不再有候選（冪等收斂）。"""
    name, password = _registrar_login(logins)
    done = [_add_job(admin, tenant, "completed") for _ in range(2)]
    _add_job(admin, tenant, "pending")
    registrar, engine = _registrar(admin, name, password, tenant.tenant)
    try:
        registrar.verify_ready()
        first = registrar.run_once()
        assert (first.accepted, first.replayed, first.early_backoff_triggered) == (2, 0, False)
        second = registrar.run_once()
        assert (second.candidates_fetched, second.accepted) == (0, 0)
    finally:
        engine.dispose()
    with admin.connect() as db:
        rows = db.execute(text(
            "SELECT g.source_parse_job_id, g.request_id, a.issuer_name FROM vector_index.grants g "
            "JOIN vector_index.admission a ON (a.tenant_id, a.grant_id) = (g.tenant_id, g.id) "
            "WHERE g.tenant_id = :t"), {"t": tenant.tenant}).all()
    assert sorted(r[0] for r in rows) == sorted(done)
    for job_id, request_id, issuer in rows:
        assert request_id == derive_initial_request_key(tenant.tenant, job_id, HYBRID_HASH)
        assert issuer == name


def test_verify_ready_fails_closed_for_unregistered_model(admin, logins, tenant):
    """未登錄或非 hybrid_v1 模型在啟動探活即被拒（42501 轉為固定訊息的設定錯誤）。"""
    name, password = _registrar_login(logins)
    registrar, engine = _registrar(admin, name, password, tenant.tenant, model="0" * 64)
    try:
        with pytest.raises(UnsafeWorkerConfiguration):
            registrar.verify_ready()
    finally:
        engine.dispose()


def test_verify_ready_fails_closed_for_superuser_login(admin, tenant):
    """以超級使用者連線（誤用 DATABASE_URL 的情境）必須被角色閉包拒絕，不得啟動。"""
    url = admin.url.render_as_string(hide_password=False)
    config = RegistrarConfig(database_url=url, model_spec_hash=HYBRID_HASH, tenant_id=tenant.tenant)
    engine = build_registrar_engine(config)
    try:
        with pytest.raises(UnsafeWorkerConfiguration):
            VectorJobRegistrar(engine, config).verify_ready()
    finally:
        engine.dispose()


# ---------------------------------------------------------------- W4：掃描交易唯讀（縱深防禦）


class _ScanProbe(VectorJobRegistrar):
    """在掃描交易內順手記錄 transaction_read_only，驗證 _scan 實際開出的交易語意。"""

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.scan_read_only = []

    def _call_list_candidates(self, db, limit, after_created_at, after_job_id):
        self.scan_read_only.append(db.exec_driver_sql("SHOW transaction_read_only").scalar())
        return super()._call_list_candidates(db, limit, after_created_at, after_job_id)


def test_scan_transaction_is_read_only_but_registration_transaction_is_writable(admin, logins, tenant):
    """掃描為唯讀（advisory lock 於唯讀交易內仍可執行），登錄仍可寫入；兩者不可混淆。"""
    name, password = _registrar_login(logins)
    job = _add_job(admin, tenant, "completed")
    url = admin.url.set(username=name, password=password).render_as_string(hide_password=False)
    config = RegistrarConfig(database_url=url, model_spec_hash=HYBRID_HASH, tenant_id=tenant.tenant)
    engine = build_registrar_engine(config)
    try:
        registrar = _ScanProbe(engine, config)
        rep = registrar.run_once()
    finally:
        engine.dispose()
    assert registrar.scan_read_only and set(registrar.scan_read_only) == {"on"}
    assert rep.accepted == 1
    with admin.connect() as db:
        assert db.execute(text("SELECT count(*) FROM vector_index.grants WHERE source_parse_job_id=:j"),
                          {"j": job}).scalar() == 1


# ---------------------------------------------------------------- P8：鎖競爭與並行


def test_external_row_lock_gives_55p03_within_3s_and_later_candidates_still_register(admin, logins, tenant):
    """外部交易對最前面一筆 document_index_jobs 持 FOR UPDATE：該筆 ≤3 秒得 55P03 並進冷卻，後方照常登錄。"""
    name, password = _registrar_login(logins)
    jobs = [_add_job(admin, tenant, "completed") for _ in range(3)]
    first = _job_order(admin, jobs)[0][0]
    registrar, engine = _registrar(admin, name, password, tenant.tenant)
    holder = admin.connect()
    try:
        holder.execute(text("BEGIN"))
        holder.execute(text("SELECT id FROM public.document_index_jobs WHERE id=:j FOR UPDATE"), {"j": first})
        started = time.monotonic()
        rep = registrar.run_once()
        elapsed = time.monotonic() - started
    finally:
        holder.rollback()
        holder.close()
        engine.dispose()
    assert elapsed <= 3.0, elapsed
    assert (rep.skipped_transient, rep.accepted, rep.early_backoff_triggered) == (1, 2, False)
    assert (tenant.tenant, first) in registrar._cooldowns
    with admin.connect() as db:
        done = {r[0] for r in db.execute(text("SELECT source_parse_job_id FROM vector_index.grants WHERE tenant_id=:t"),
                                         {"t": tenant.tenant})}
    assert done == set(jobs) - {first}


def test_two_registrars_running_concurrently_register_each_source_exactly_once_without_deadlock(admin, logins, tenant):
    """兩個 Registrar（兩個 Engine）同時處理同一批：每個來源恰好 1 組 grant、job、admission，且 0 死鎖。"""
    n = 8
    jobs = [_add_job(admin, tenant, "completed") for _ in range(n)]
    pairs = [_registrar(admin, *_registrar_login(logins), tenant.tenant) for _ in range(2)]
    with admin.connect() as db:
        dead_before = db.execute(text("SELECT deadlocks FROM pg_stat_database WHERE datname=current_database()")).scalar()
    barrier, reports, errors = threading.Barrier(2), [], []

    def work(registrar):
        try:
            barrier.wait(timeout=10)
            reports.append(registrar.run_once())
        except BaseException as exc:  # noqa: BLE001 - 收集後由主執行緒斷言
            errors.append(exc)

    threads = [threading.Thread(target=work, args=(r,)) for r, _ in pairs]
    try:
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=60)
    finally:
        for _, engine in pairs:
            engine.dispose()
    assert not errors and len(reports) == 2 and not any(t.is_alive() for t in threads)
    assert sum(r.accepted for r in reports) == n  # 每個來源只有一個 Registrar 拿到 accepted
    assert sum(r.skipped_transient + r.skipped_conflict + r.skipped_anomaly for r in reports) == 0
    with admin.connect() as db:
        rows = db.execute(text(
            "SELECT g.source_parse_job_id, count(DISTINCT g.id), count(DISTINCT j.id), count(DISTINCT a.grant_id) "
            "FROM vector_index.grants g JOIN vector_index.jobs j ON (j.tenant_id,j.grant_id)=(g.tenant_id,g.id) "
            "JOIN vector_index.admission a ON (a.tenant_id,a.grant_id)=(g.tenant_id,g.id) "
            "WHERE g.tenant_id=:t GROUP BY g.source_parse_job_id"), {"t": tenant.tenant}).all()
        dead_after = db.execute(text("SELECT deadlocks FROM pg_stat_database WHERE datname=current_database()")).scalar()
    assert sorted(r[0] for r in rows) == sorted(jobs) and {r[1:] for r in rows} == {(1, 1, 1)}
    assert dead_after == dead_before


# ---------------------------------------------------------------- P7：commit-after-timeout 收斂


class _CommitThenDrop(VectorJobRegistrar):
    """真實提交後才讓用戶端看到連線錯誤，模擬 commit-after-timeout（伺服端已提交、用戶端不知情）。

    與只拋例外的假物件不同：資料庫端的 grant／job／admission 確實已寫入，才能驗證下一輪收斂。
    """

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.dropped = 0

    def _register_one(self, tenant_id, source_job_id):
        status = super()._register_one(tenant_id, source_job_id)
        if not self.dropped:
            self.dropped += 1
            raise OperationalError("COMMIT", {}, ConnectionResetError("synthetic"))
        return status


def test_commit_after_timeout_converges_without_duplicates(admin, logins, tenant):
    name, password = _registrar_login(logins)
    jobs = [_add_job(admin, tenant, "completed") for _ in range(2)]
    url = admin.url.set(username=name, password=password).render_as_string(hide_password=False)
    config = RegistrarConfig(database_url=url, model_spec_hash=HYBRID_HASH, tenant_id=tenant.tenant)
    engine = build_registrar_engine(config)
    try:
        registrar = _CommitThenDrop(engine, config)
        first = registrar.run_once()
        assert first.early_backoff_triggered and first.transient_errors == 1 and first.accepted == 0
        second = registrar.run_once()  # 前次已提交的來源被排除；其餘正常登錄
        assert second.early_backoff_triggered is False and second.accepted == 1
        # 同一個決定性 request_key 直接重送：資料庫回 replay，而非 22023 衝突或重複列。
        committed = _job_order(admin, jobs)[0][0]
        assert registrar._register_one(tenant.tenant, committed) == "replay"
    finally:
        engine.dispose()
    with admin.connect() as db:
        counts = db.execute(text(
            "SELECT (SELECT count(*) FROM vector_index.grants WHERE tenant_id=:t), "
            "(SELECT count(*) FROM vector_index.jobs WHERE tenant_id=:t), "
            "(SELECT count(*) FROM vector_index.admission WHERE tenant_id=:t)"), {"t": tenant.tenant}).one()
    assert tuple(counts) == (2, 2, 2)
