"""M2-05-2：vector_index.list_initial_candidates 的完整 PostgreSQL 測試矩陣（設計 §8 的 P2 完整、P4～P8、W7、W8）。

只在一次性資料庫執行（由 scripts/testing/run_m2_05_postgres_isolated.py 啟動），以
RUN_M2_05_POSTGRES_TESTS=1 明確啟用；未啟用時整份跳過（跳過不代表通過）。夾具與輔助函式從
test_m2_05_candidates_postgres.py 重用，不在此重複定義。

寫法慣例：角色閉包違規一律採「差異式」——同一個登入先證明可呼叫（排除其他原因造成的拒絕），
再只加上單一違規授權並斷言 42501。Registrar 層（批次、冷卻、錯峰翻頁）屬 test_m2_05_registrar_*，不在本檔。
"""

import os
import re
import secrets
import threading
import time
import uuid
from pathlib import Path
from types import SimpleNamespace

import psycopg
import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from test_m2_05_candidates_postgres import (  # noqa: F401  (fixture 需匯入才會被 pytest 收集)
    CALL,
    HYBRID_HASH,
    SQL_0024,
    _accept,
    _add_job,
    _drop_tenant_login,
    _expect_denied,
    _list,
    _new_tenant,
    _sqlstate,
    admin,
    derive_request_key,
    logins,
    tenant,
)

pytestmark = pytest.mark.skipif(
    os.getenv("RUN_M2_05_POSTGRES_TESTS") != "1",
    reason="需要一次性隔離 PostgreSQL；以 RUN_M2_05_POSTGRES_TESTS=1 明確啟用",
)

CORE_ROLES = ["agent_runtime", "agent_vector_worker", "agent_vector_owner", "agent_upload_owner",
              "agent_auth_epoch_owner", "agent_index_owner", "agent_index_broker", "agent_index_writer",
              "agent_index_runtime", "agent_publication_owner"]

# 附錄 A.1 的 26 個受保護表／View（與 0024 的 VALUES 清單一致）。
PROTECTED_TABLES = (
    [("vector_index", t) for t in ("grants", "jobs", "admission", "worker_login_identities", "worker_bindings",
                                   "builds", "leases", "execution_blocks", "stage_permits", "manifests",
                                   "manifest_chunks", "model_registry", "operations", "candidate_heads")]
    + [("document_publication", "current_publications"), ("document_publication", "hybrid_build_evidence"),
       ("public", "document_index_jobs"), ("public", "document_chunks"), ("public", "document_storage_keys"),
       ("public", "document_upload_retired_keys"), ("index_auth_grant", "accepted"),
       ("upload_recovery", "attempts"), ("index_auth_epoch", "history"), ("index_worker", "broker_bindings"),
       ("index_worker", "broker_login_identities"), ("index_worker", "stage_permits")]
)


def _violations():
    """A.1 每一類違規的單一授權 DDL；{r} 為受測 registrar 登入名稱。"""
    cases = {}
    # 其餘 9 個核心角色：MEMBER（繼承）與 SET 兩種歸屬路徑都必須擋下。
    for role in CORE_ROLES[1:]:
        cases[f"member_of_{role}"] = f"GRANT {role} TO {{r}} WITH INHERIT TRUE, SET FALSE, ADMIN FALSE"
        cases[f"set_to_{role}"] = f"GRANT {role} TO {{r}} WITH INHERIT FALSE, SET TRUE, ADMIN FALSE"
    for role in ("pg_read_all_data", "pg_write_all_data", "pg_execute_server_program",
                 "pg_read_server_files", "pg_write_server_files"):
        cases[f"predefined_{role}"] = f"GRANT {role} TO {{r}}"
    for attr in ("SUPERUSER", "CREATEROLE", "CREATEDB", "REPLICATION", "BYPASSRLS"):
        cases[f"attribute_{attr.lower()}"] = f"ALTER ROLE {{r}} {attr}"
    cases["param_set_session_replication_role"] = "GRANT SET ON PARAMETER session_replication_role TO {r}"
    cases["param_alter_system_session_replication_role"] = \
        "GRANT ALTER SYSTEM ON PARAMETER session_replication_role TO {r}"
    for schema in ("vector_index", "document_publication", "public", "upload_recovery",
                   "index_worker", "index_auth_grant", "index_auth_epoch"):
        cases[f"schema_create_{schema}"] = f"GRANT CREATE ON SCHEMA {schema} TO {{r}}"
    for schema in ("index_worker", "index_auth_grant", "index_auth_epoch"):
        cases[f"schema_usage_{schema}"] = f"GRANT USAGE ON SCHEMA {schema} TO {{r}}"
    for schema, table in PROTECTED_TABLES:
        cases[f"table_select_{schema}.{table}"] = f"GRANT SELECT ON {schema}.{table} TO {{r}}"
    for privilege in ("INSERT", "UPDATE", "DELETE", "TRUNCATE", "TRIGGER", "REFERENCES"):
        cases[f"table_{privilege.lower()}_vector_index.jobs"] = f"GRANT {privilege} ON vector_index.jobs TO {{r}}"
    for schema, table in (("vector_index", "grants"), ("public", "document_index_jobs"),
                          ("index_auth_grant", "accepted"), ("public", "document_chunks"),
                          ("public", "document_storage_keys"), ("index_worker", "stage_permits")):
        cases[f"column_select_{schema}.{table}"] = f"GRANT SELECT (tenant_id) ON {schema}.{table} TO {{r}}"
    cases["column_update_vector_index.jobs"] = "GRANT UPDATE (tenant_id) ON vector_index.jobs TO {r}"
    cases["column_references_vector_index.admission"] = "GRANT REFERENCES (tenant_id) ON vector_index.admission TO {r}"
    for privilege in ("USAGE", "SELECT", "UPDATE"):
        cases[f"sequence_{privilege.lower()}_values_seq"] = \
            f"GRANT {privilege} ON SEQUENCE index_auth_epoch.values_seq TO {{r}}"
    for privilege in ("DELETE", "TRUNCATE", "TRIGGER", "REFERENCES", "UPDATE"):
        cases[f"versions_table_{privilege.lower()}"] = f"GRANT {privilege} ON public.document_versions TO {{r}}"
    cases["versions_outside_whitelist_update"] = "GRANT UPDATE (active_storage_key) ON public.document_versions TO {r}"
    cases["versions_outside_whitelist_references"] = \
        "GRANT REFERENCES (storage_namespace) ON public.document_versions TO {r}"
    cases["versions_whitelist_insert"] = "GRANT INSERT (tenant_id) ON public.document_versions TO {r}"
    cases["versions_whitelist_references"] = "GRANT REFERENCES (version) ON public.document_versions TO {r}"
    return cases


VIOLATIONS = _violations()


@pytest.mark.parametrize("name", sorted(VIOLATIONS))
def test_a1_closure_violation_is_denied_while_clean_registrar_passes(logins, name):
    role, engine = logins.registrar()
    assert _list(engine, tenant_id=uuid.uuid4()) == []
    logins.exec(VIOLATIONS[name].format(r=role))
    _expect_denied(engine, "42501", tenant_id=uuid.uuid4())


def test_a1_protected_table_list_has_26_distinct_entries():
    assert len(set(PROTECTED_TABLES)) == 26


def _protected_value_lists_in_0024():
    """擷取 0024 SQL 中所有「連續 10 行以上以 ('schema', 'relation') 開頭」的 VALUES 清單。"""
    sql = Path("migrations/versions/0024_vector_initial_candidates.sql").read_text(encoding="utf-8")
    pair = re.compile(r"^\s*\('(\w+)',\s*'(\w+)'\)")  # 不錨定行尾：最後一列後可能緊接 ") AS ..."
    runs, current = [], []
    for line in sql.splitlines():
        m = pair.match(line)
        if m:
            current.append(m.groups())
        else:
            if len(current) >= 10:
                runs.append(current)
            current = []
    return runs


def test_0024_protected_lists_are_identical_to_a1():
    """審查 M2-05-2-D02／M2-05-D03：函式閉包、Postflight 計數、Postflight 零權限三份手寫清單必須一致。

    W7 的計數斷言只能抓到物件改名或遺失，抓不到「三份清單內容不同」；只改其中一份會讓
    Postflight 或函式在沒有測試失敗的情況下悄悄變弱。
    """
    runs = _protected_value_lists_in_0024()
    assert len(runs) == 3
    for run in runs:
        assert len(run) == 26 and set(run) == set(PROTECTED_TABLES)


@pytest.mark.parametrize("grant_to_mid", [
    "ALTER ROLE {mid} CREATEROLE",
    "GRANT agent_runtime TO {mid} WITH ADMIN OPTION",
], ids=["mid_createrole", "mid_admin_option_on_agent_runtime"])
def test_violation_on_intermediate_role_in_transitive_closure_is_denied(logins, grant_to_mid):
    """審查 M2-05-D02（資安）：違規放在遞移閉包的中間角色上也必須被擋。

    角色屬性與 admin_option 不會隨繼承顯現在登入角色本身，只有展開閉包（session_user 與其
    MEMBER 角色）才能抓到；若閉包條件退化成只檢查 session_user，本測試必須轉紅。
    """
    role, engine = logins.registrar()
    assert _list(engine, tenant_id=uuid.uuid4()) == []
    mid, _ = logins.role(login=False)
    logins.exec(grant_to_mid.format(mid=mid))
    logins.exec(f"GRANT {mid} TO {role}")
    _expect_denied(engine, "42501", tenant_id=uuid.uuid4())


def test_caller_without_isolated_schema_usage_still_lists_without_false_denial(admin, logins, tenant):
    """c.oid 解析：呼叫者對隔離 Schema 沒有 USAGE 時，函式照常回傳而不是因文字解析失敗誤報。"""
    _, engine = logins.registrar()
    job_id = _add_job(admin, tenant, "completed")
    with engine.connect() as db:
        for schema in ("index_worker", "index_auth_grant", "index_auth_epoch"):
            assert db.scalar(text("SELECT has_schema_privilege(current_user, :s, 'USAGE')"), {"s": schema}) is False
        db.rollback()
    assert [row[1] for row in _list(engine, tenant_id=tenant.tenant)] == [job_id]


# ---------------------------------------------------------------- P4：hybrid_v1 與模型切換

def _register_model(admin, profile, retired=False):
    """以超級使用者登錄一筆全新（隨機雜湊）模型；retired 以合法的 active→retired 轉換產生（登錄表不可刪除）。"""
    model_hash = secrets.token_hex(32)
    with admin.begin() as db:
        db.execute(text("""INSERT INTO vector_index.model_registry
            (model_spec_hash, provider, model_id, revision, dimensions, profile_version, vocab_size, state)
            VALUES (:h, 'onnx-local', 'synthetic/model', 'rev1', 8, :p, :v, 'active')"""),
                   {"h": model_hash, "p": profile, "v": 250002 if profile == "hybrid_v1" else None})
        if retired:
            db.execute(text("UPDATE vector_index.model_registry SET state='retired' WHERE model_spec_hash=:h"),
                       {"h": model_hash})
    return model_hash


def test_active_dense_v1_model_is_denied_while_active_hybrid_passes(admin, logins):
    _, engine = logins.registrar()
    dense = _register_model(admin, "dense_v1")
    hybrid = _register_model(admin, "hybrid_v1")
    assert _list(engine, model=hybrid, tenant_id=uuid.uuid4()) == []
    _expect_denied(engine, "42501", model=dense, tenant_id=uuid.uuid4())


def test_retired_hybrid_model_is_denied(admin, logins):
    _, engine = logins.registrar()
    retired = _register_model(admin, "hybrid_v1", retired=True)
    _expect_denied(engine, "42501", model=retired, tenant_id=uuid.uuid4())


def test_job_with_grant_for_other_model_is_not_listed_for_hybrid(admin, logins, tenant):
    """NOT EXISTS grants 刻意不以模型限定（DEC-2）：他模型已登錄的來源，不會再以 hybrid 重列。"""
    _, engine = logins.registrar()
    other_hybrid = _register_model(admin, "hybrid_v1")
    dense = _register_model(admin, "dense_v1")
    via_hybrid, via_dense, untouched = (_add_job(admin, tenant, "completed") for _ in range(3))
    _accept(engine, tenant.tenant, via_hybrid, derive_request_key(tenant.tenant, via_hybrid, other_hybrid), other_hybrid)
    _accept(engine, tenant.tenant, via_dense, derive_request_key(tenant.tenant, via_dense, dense), dense)
    assert [row[1] for row in _list(engine, tenant_id=tenant.tenant)] == [untouched]


# ---------------------------------------------------------------- P5：五維撤權

def _add_user(admin, ctx):
    """同租戶再加一位 staff 使用者與工作階段，讓「被撤權的來源」與「後方合法來源」可並存。"""
    user, session = uuid.uuid4(), uuid.uuid4()
    with admin.begin() as db:
        db.execute(text("INSERT INTO users(id,email,password_hash) VALUES (:u,:e,'synthetic')"),
                   {"u": user, "e": f"{user}@example.invalid"})
        db.execute(text("INSERT INTO memberships(tenant_id,user_id,role) VALUES (:t,:u,'staff')"),
                   {"t": ctx.tenant, "u": user})
        db.execute(text("INSERT INTO sessions(id,user_id,expires_at) VALUES (:s,:u,clock_timestamp()+interval '1 hour')"),
                   {"s": session, "u": user})
    return SimpleNamespace(tenant=ctx.tenant, user=user, session=session, runtime=ctx.runtime, binding=ctx.binding)


def _document_of(admin, job_id):
    with admin.connect() as db:
        return db.scalar(text("SELECT document_id FROM index_auth_grant.accepted WHERE job_id=:j"), {"j": job_id})


REVOCATIONS = {
    "user_disabled": "UPDATE users SET status='disabled' WHERE id=:victim_user",
    "membership_removed": "DELETE FROM memberships WHERE tenant_id=:t AND user_id=:victim_user",
    "membership_demoted": "UPDATE memberships SET role='viewer' WHERE tenant_id=:t AND user_id=:victim_user",
    "document_deleted": "UPDATE documents SET status='deleted' WHERE tenant_id=:t AND id=:doc",
    "document_owner_changed": "UPDATE documents SET owner_id=:good_user WHERE tenant_id=:t AND id=:doc",
    "acl_revoked": "DELETE FROM document_user_acl WHERE tenant_id=:t AND document_id=:doc AND user_id=:victim_user",
}


@pytest.mark.parametrize("name", sorted(REVOCATIONS))
def test_revoked_dimension_drops_the_candidate_without_blocking_later_valid_one(admin, logins, tenant, name):
    _, engine = logins.registrar()
    victim = _add_user(admin, tenant)
    victim_job = _add_job(admin, victim, "completed")
    good_job = _add_job(admin, tenant, "completed")
    assert [row[1] for row in _list(engine, tenant_id=tenant.tenant, limit=2)] == [victim_job, good_job]
    with admin.begin() as db:
        db.execute(text(REVOCATIONS[name]),
                   {"t": tenant.tenant, "victim_user": victim.user, "good_user": tenant.user,
                    "doc": _document_of(admin, victim_job)})
    assert [row[1] for row in _list(engine, tenant_id=tenant.tenant, limit=1)] == [good_job]
    _expect_accept_denied(engine, tenant.tenant, victim_job)


def _expect_accept_denied(engine, tenant_id, job_id, sqlstate="42501"):
    with pytest.raises(DBAPIError) as exc:
        _accept(engine, tenant_id, job_id, derive_request_key(tenant_id, job_id, HYBRID_HASH))
    assert _sqlstate(exc) == sqlstate, str(exc.value.orig)


def test_suspended_tenant_drops_its_candidates_but_not_other_tenants(admin, logins, tenant):
    _, engine = logins.registrar()
    other = _new_tenant(admin)
    try:
        victim_job, good_job = _add_job(admin, tenant, "completed"), _add_job(admin, other, "completed")
        with admin.begin() as db:
            db.execute(text("UPDATE tenants SET status='suspended' WHERE id=:t"), {"t": tenant.tenant})
        scanned = [row[1] for row in _list(engine, limit=200)]
        assert good_job in scanned and victim_job not in scanned
        assert _list(engine, tenant_id=tenant.tenant) == []
        _expect_accept_denied(engine, tenant.tenant, victim_job)
    finally:
        _drop_tenant_login(admin, other)


# ---------------------------------------------------------------- P6：跨租戶

def test_global_scan_rows_belong_to_their_own_tenant_and_scoped_scan_hides_others(admin, logins, tenant):
    _, engine = logins.registrar()
    other = _new_tenant(admin)
    try:
        job_a, job_b = _add_job(admin, tenant, "completed"), _add_job(admin, other, "completed")
        scanned = {(row[0], row[1]) for row in _list(engine, limit=200)}
        assert (tenant.tenant, job_a) in scanned and (other.tenant, job_b) in scanned
        assert (tenant.tenant, job_b) not in scanned and (other.tenant, job_a) not in scanned
        assert [(row[0], row[1]) for row in _list(engine, tenant_id=tenant.tenant)] == [(tenant.tenant, job_a)]
        assert [(row[0], row[1]) for row in _list(engine, tenant_id=other.tenant)] == [(other.tenant, job_b)]
        # 偽造：A 的租戶搭配 B 的工作（反向亦同）一律 42501，且不產生任何向量授權。
        _expect_accept_denied(engine, tenant.tenant, job_b)
        _expect_accept_denied(engine, other.tenant, job_a)
        with admin.connect() as db:
            assert db.scalar(text("SELECT count(*) FROM vector_index.grants WHERE source_parse_job_id = ANY(:ids)"),
                             {"ids": [job_a, job_b]}) == 0
    finally:
        _drop_tenant_login(admin, other)


# ---------------------------------------------------------------- P7：冪等與復原

def test_same_deterministic_key_replays_without_new_rows(admin, logins, tenant):
    _, engine = logins.registrar()
    job_id = _add_job(admin, tenant, "completed")
    key = derive_request_key(tenant.tenant, job_id, HYBRID_HASH)
    first, second = _accept(engine, tenant.tenant, job_id, key), _accept(engine, tenant.tenant, job_id, key)
    assert (first[2], second[2]) == ("accepted", "replay") and first[:2] == second[:2]
    assert _counts(admin, tenant.tenant, job_id) == (1, 1, 1)


def _counts(admin, tenant_id, job_id):
    with admin.connect() as db:
        return tuple(db.scalar(text(sql), {"t": tenant_id, "j": job_id}) for sql in (
            "SELECT count(*) FROM vector_index.grants WHERE tenant_id=:t AND source_parse_job_id=:j",
            "SELECT count(*) FROM vector_index.jobs vj JOIN vector_index.grants g ON (g.tenant_id,g.id)=(vj.tenant_id,vj.grant_id) "
            "WHERE g.tenant_id=:t AND g.source_parse_job_id=:j",
            "SELECT count(*) FROM vector_index.admission a JOIN vector_index.grants g ON (g.tenant_id,g.id)=(a.tenant_id,a.grant_id) "
            "WHERE g.tenant_id=:t AND g.source_parse_job_id=:j"))


def test_two_connections_racing_on_same_key_yield_one_accepted_and_one_replay(admin, logins, tenant):
    name, engine = logins.registrar()
    job_id = _add_job(admin, tenant, "completed")
    key = derive_request_key(tenant.tenant, job_id, HYBRID_HASH)
    sql = text("SELECT * FROM vector_index.accept_initial(:t,:j,:m,:k)")
    params = {"t": tenant.tenant, "j": job_id, "m": HYBRID_HASH, "k": key}
    results, errors = [], []

    def second_caller():
        try:
            with engine.begin() as db:
                results.append(db.execute(sql, params).one())
        except Exception as exc:  # noqa: BLE001  在主執行緒斷言
            errors.append(exc)

    first = engine.connect()
    try:
        results.append(first.execute(sql, params).one())  # 先持有來源列的 FOR UPDATE，尚未提交
        thread = threading.Thread(target=second_caller)
        thread.start()
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            with admin.connect() as db:
                waiting = db.scalar(text("SELECT count(*) FROM pg_stat_activity WHERE usename=:n AND wait_event_type='Lock'"),
                                    {"n": name})
            if waiting:
                break
            time.sleep(0.05)
        assert waiting, "第二條連線沒有在來源列鎖上等待，競態未成立"
        first.commit()
        thread.join(15)
    finally:
        first.close()
    assert not errors and not thread.is_alive()
    assert sorted(row[2] for row in results) == ["accepted", "replay"]
    assert len({row[0] for row in results}) == 1 and len({row[1] for row in results}) == 1
    assert _counts(admin, tenant.tenant, job_id) == (1, 1, 1)


def test_revoking_acl_after_scan_makes_accept_fail_closed(admin, logins, tenant):
    _, engine = logins.registrar()
    job_id = _add_job(admin, tenant, "completed")
    assert [row[1] for row in _list(engine, tenant_id=tenant.tenant)] == [job_id]
    with admin.begin() as db:
        db.execute(text("DELETE FROM document_user_acl WHERE tenant_id=:t AND document_id=:d AND user_id=:u"),
                   {"t": tenant.tenant, "d": _document_of(admin, job_id), "u": tenant.user})
    _expect_accept_denied(engine, tenant.tenant, job_id)
    assert _counts(admin, tenant.tenant, job_id) == (0, 0, 0)


def test_deterministic_key_after_different_key_registration_is_rejected_with_22023(admin, logins, tenant):
    _, engine = logins.registrar()
    job_id = _add_job(admin, tenant, "completed")
    assert _accept(engine, tenant.tenant, job_id, uuid.uuid4())[2] == "accepted"
    _expect_accept_denied(engine, tenant.tenant, job_id, sqlstate="22023")
    assert _counts(admin, tenant.tenant, job_id) == (1, 1, 1)


# ---------------------------------------------------------------- P8（SQL 層）：外部鎖

def test_external_row_lock_makes_accept_fail_with_55p03_within_three_seconds(admin, logins, tenant):
    _, engine = logins.registrar()
    job_id = _add_job(admin, tenant, "completed")
    blocker = admin.connect()
    try:
        blocker.execute(text("SELECT 1 FROM public.document_index_jobs WHERE id=:j FOR UPDATE"), {"j": job_id})
        started = time.monotonic()
        with engine.connect() as db:
            db.exec_driver_sql("SET LOCAL lock_timeout='2000ms'")
            with pytest.raises(DBAPIError) as exc:
                db.execute(text("SELECT * FROM vector_index.accept_initial(:t,:j,:m,:k)"),
                           {"t": tenant.tenant, "j": job_id, "m": HYBRID_HASH,
                            "k": derive_request_key(tenant.tenant, job_id, HYBRID_HASH)})
            db.rollback()
        elapsed = time.monotonic() - started
        assert _sqlstate(exc) == "55P03", str(exc.value.orig)
        assert 1.5 <= elapsed <= 3.0, elapsed
    finally:
        blocker.rollback()
        blocker.close()
    assert _accept(engine, tenant.tenant, job_id, derive_request_key(tenant.tenant, job_id, HYBRID_HASH))[2] == "accepted"


# ---------------------------------------------------------------- W8：共享 advisory lock 取得時點

def _call_while_maintenance_lock_is_held(admin, engine, tenant_id):
    """另一連線持有 1201201 的獨占 advisory lock（模擬 Migration 維護視窗）時呼叫候選函式。

    回傳 (SQLSTATE, 耗時秒)。交易一旦因錯誤中止，PostgreSQL 會立刻釋放其鎖，因此「被拒後仍持鎖」無法觀察；
    可觀察的是「被拒的呼叫者是否曾去排隊等這把鎖」。
    """
    blocker = admin.connect()
    try:
        blocker.execute(text("SELECT pg_advisory_xact_lock(1201201)"))
        started = time.monotonic()
        with engine.connect() as db:
            with pytest.raises(DBAPIError) as exc:
                db.execute(CALL, {"m": HYBRID_HASH, "l": 1, "t": tenant_id, "a": None, "j": None})
            db.rollback()
        return _sqlstate(exc), time.monotonic() - started
    finally:
        blocker.rollback()
        blocker.close()


def test_permitted_caller_waits_on_maintenance_lock_and_times_out_with_55p03(admin, logins):
    """對照組：合法呼叫者確實會被維護視窗的鎖擋住（函式內 lock_timeout 2 秒），證明下方測試的量測有效。"""
    _, engine = logins.registrar()
    state, elapsed = _call_while_maintenance_lock_is_held(admin, engine, uuid.uuid4())
    assert state == "55P03" and 1.5 <= elapsed <= 4.0, (state, elapsed)


def test_denied_caller_is_rejected_immediately_without_queuing_on_maintenance_lock(admin, logins):
    """W8：閉包檢查未過的呼叫者必須在取得共享 advisory lock 之前就被 42501 拒絕，不得排隊等鎖。"""
    name, engine = logins.registrar()
    logins.exec(f"GRANT CREATE ON SCHEMA upload_recovery TO {name}")
    state, elapsed = _call_while_maintenance_lock_is_held(admin, engine, uuid.uuid4())
    assert state == "42501" and elapsed < 1.0, (state, elapsed)


# ---------------------------------------------------------------- W7：Postflight 受保護物件數量斷言

def _postflight_sql():
    sql = SQL_0024.read_text(encoding="utf-8")
    marker = "-- ========== Postflight =========="
    assert sql.count(marker) == 1
    return sql.split(marker)[1]


def _run_postflight(admin, prepare=None):
    """在回滾的交易內單獨執行 0024 的 Postflight；成功回傳 None，失敗回傳資料庫錯誤訊息。"""
    with admin.connect() as db:
        tx = db.begin()
        try:
            db.exec_driver_sql("SET LOCAL search_path = pg_catalog, public, pg_temp")
            if prepare:
                db.exec_driver_sql(prepare)
            try:
                db.connection.driver_connection.execute(_postflight_sql())
            except psycopg.Error as exc:
                return str(exc)
            return None
        finally:
            tx.rollback()


def test_postflight_passes_on_the_intact_schema(admin):
    assert _run_postflight(admin) is None


@pytest.mark.parametrize("schema,table", [("vector_index", "operations"), ("public", "document_chunks"),
                                          ("index_worker", "stage_permits"), ("public", "document_upload_retired_keys")])
def test_postflight_fails_when_a_protected_object_was_renamed(admin, schema, table):
    prepare = (f"ALTER {'VIEW' if table.endswith('retired_keys') else 'TABLE'} {schema}.{table} RENAME TO {table}_renamed")
    message = _run_postflight(admin, prepare)
    assert message is not None and "受保護物件" in message, message


@pytest.mark.parametrize("prepare", [
    "ALTER SEQUENCE index_auth_epoch.values_seq RENAME TO values_seq_renamed",
    "ALTER TABLE public.document_versions RENAME TO document_versions_renamed",
])
def test_postflight_fails_when_sequence_or_versions_table_was_renamed(admin, prepare):
    message = _run_postflight(admin, prepare)
    assert message is not None and "受保護物件" in message, message
