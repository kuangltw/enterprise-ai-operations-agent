"""M2-05-1 整合：產品 VectorJobRegistrar 對真實 PostgreSQL（0024）的 verify_ready 與 run_once。

只在拋棄式資料庫執行（`scripts/testing/run_m2_05_postgres_isolated.py`），夾具沿用
`test_m2_05_candidates_postgres.py`；每個測試用自己的租戶並以 `tenant_id` 限定掃描範圍，
避免其他測試留下的候選影響計數。
"""
import os

import pytest
from sqlalchemy import text

from src.vector_job_registrar import (
    RegistrarConfig,
    UnsafeWorkerConfiguration,
    VectorJobRegistrar,
    build_registrar_engine,
    derive_initial_request_key,
)
from test_m2_05_candidates_postgres import HYBRID_HASH, _add_job, admin, logins, tenant  # noqa: F401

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
