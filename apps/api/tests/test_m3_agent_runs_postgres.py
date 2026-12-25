"""Migration 0026 的授權、佇列、租約與結果範圍測試（真實 PostgreSQL）。"""

from concurrent.futures import ThreadPoolExecutor
import importlib.util
from pathlib import Path
import uuid

import psycopg
import pytest
from sqlalchemy import create_engine, text

from m3_support import HASH, database, db, requires_postgres, sqlstate  # noqa: F401

pytestmark = requires_postgres
MIGRATION = Path(__file__).resolve().parents[1] / "migrations/versions/0026_agent_runs"


# ---------------------------------------------------------------- Migration 與權限

def test_reapplying_is_rejected(db):
    db.admin.dispose(); db.api.dispose(); db.worker.dispose()
    with db.admin.connect() as connection:
        with pytest.raises(psycopg.Error, match="0026"):
            connection.connection.driver_connection.execute(MIGRATION.with_suffix(".sql").read_text(encoding="utf-8"))
        connection.rollback()


def test_downgrade_is_forbidden():
    spec = importlib.util.spec_from_file_location("m0026", MIGRATION.with_suffix(".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    captured = []
    module.op.execute = captured.append
    module.downgrade()
    assert "RAISE EXCEPTION" in captured[0]


def test_runtime_roles_have_no_table_access(db):
    for engine in (db.api, db.worker):
        for table in ("agent_runs", "agent_run_events"):
            for statement in (f"SELECT * FROM agent_ops.{table}", f"DELETE FROM agent_ops.{table}"):
                with engine.connect() as connection:
                    assert sqlstate(lambda: connection.execute(text(statement))) == "42501"


def test_api_login_cannot_use_worker_or_internal_functions(db):
    for function in ("claim_run()", "sweep_runs(NULL)", "lock_lease(NULL,NULL)", "assert_member(NULL,NULL,NULL)",
                     "finish_run(NULL,NULL,NULL,NULL,NULL)", "current_warehouses(NULL,NULL,NULL)"):
        with db.api.connect() as connection:
            assert sqlstate(lambda: connection.execute(text(f"SELECT agent_ops.{function}"))) == "42501"


def test_privileged_or_role_switched_sessions_are_rejected(db):
    ctx = db.member()
    arguments = dict(**ctx.ids, run=uuid.uuid4())
    privileged = create_engine(db.login("agent_runtime", attributes="CREATEROLE"))
    owner = create_engine(db.login("agent_runtime", "agent_run_owner"))
    for engine in (db.admin, privileged, owner):
        assert sqlstate(lambda: db.call(engine, "get_run", **arguments)) == "42501"
    with db.admin.begin() as connection:
        connection.exec_driver_sql("SET LOCAL ROLE agent_runtime")
        assert sqlstate(lambda: connection.execute(
            text("SELECT * FROM agent_ops.get_run(:t,:u,:s,:run)"), arguments)) == "42501"
    serializable = db.api.execution_options(isolation_level="SERIALIZABLE")
    assert sqlstate(lambda: db.call(serializable, "get_run", **arguments)) == "42501"
    privileged.dispose(); owner.dispose()


# ---------------------------------------------------------------- 建立與冪等

def test_create_defaults_to_all_granted_warehouses_and_replays(db):
    ctx, request = db.member(2), uuid.uuid4()
    first, again = db.create(ctx, request), db.create(ctx, request)
    assert (first["run_status"], first["replayed"], again["replayed"]) == ("queued", False, True)
    assert first["run_id"] == again["run_id"]
    assert sorted(db.get(ctx, first["run_id"])["warehouse_codes"]) == ctx.warehouses
    assert sqlstate(lambda: db.create(ctx, request, digest="b" * 64)) == "P1208"


def test_concurrent_same_key_creates_one_run(db):
    ctx, request = db.member(), uuid.uuid4()
    with ThreadPoolExecutor(8) as pool:
        rows = list(pool.map(lambda _: db.create(ctx, request), range(8)))
    assert len({row["run_id"] for row in rows}) == 1
    assert sum(not row["replayed"] for row in rows) == 1


def test_active_run_limit_holds_under_concurrency(db):
    ctx = db.member()

    def attempt(_):
        try:
            db.create(ctx)
            return "ok"
        except Exception as error:
            return error.orig.sqlstate
    with ThreadPoolExecutor(6) as pool:
        assert sorted(pool.map(attempt, range(6))) == ["P1209"] * 4 + ["ok"] * 2


def test_warehouse_rules_on_create(db):
    ctx, other, many = db.member(2), db.member(), db.member(21)
    assert db.create(ctx, warehouses=[ctx.warehouses[1], ctx.warehouses[1]])
    for codes in (other.warehouses, [ctx.warehouses[0], "WH-MISSING"]):
        assert sqlstate(lambda: db.create(ctx, warehouses=codes)) == "P1204"
    assert sqlstate(lambda: db.create(many)) == "P1212"
    assert db.create(many, warehouses=many.warehouses[:20])
    assert db.create(db.member(0))["run_status"] == "queued"


@pytest.mark.parametrize("statement,expected", [
    ("UPDATE users SET status='disabled' WHERE id=:u", "P1206"),
    ("UPDATE sessions SET revoked_at=GREATEST(created_at, clock_timestamp()) WHERE id=:s", "P1206"),
    ("UPDATE tenants SET status='suspended' WHERE id=:t", "P1204"),
    ("DELETE FROM memberships WHERE tenant_id=:t AND user_id=:u", "P1204"),
])
def test_lost_membership_blocks_every_entry_point(db, statement, expected):
    ctx = db.member()
    run = db.create(ctx)["run_id"]
    job = db.claim()
    db.execute(statement, **{k: v for k, v in ctx.ids.items() if f":{k}" in statement})
    lease = {"run": run, "lease": job["lease"]}
    for call in (lambda: db.create(ctx), lambda: db.get(ctx, run), lambda: db.call(db.api, "list_runs", **ctx.ids),
                 lambda: db.call(db.api, "cancel_run", **ctx.ids, run=run),
                 lambda: db.call(db.worker, "authorize_step", **lease), lambda: db.finish(job)):
        assert sqlstate(call) == expected
    assert db.call(db.worker, "fail_run", **lease, code="AUTHORIZATION_REVOKED", warehouse=None)[0]["fail_run"] == "failed"


# ---------------------------------------------------------------- 讀取與撤權

def test_other_users_and_tenants_cannot_see_or_cancel(db):
    ctx = db.member()
    colleague, stranger = db.member(tenant=ctx.tenant, role="admin"), db.member()
    run = db.create(ctx)["run_id"]
    for other in (colleague, stranger):
        assert db.get(other, run) is None
        assert db.call(db.api, "list_runs", **other.ids) == []
        assert db.call(db.api, "cancel_run", **other.ids, run=run) == []
    # 以他人的工作階段冒用本人身分也必須失敗。
    assert sqlstate(lambda: db.call(db.api, "get_run", t=ctx.tenant, u=ctx.user, s=stranger.session, run=run)) == "P1206"


def test_revoked_warehouse_hides_result_even_when_it_is_empty(db):
    ctx, request = db.member(2), uuid.uuid4()
    run = db.create(ctx, request)["run_id"]
    assert db.finish(db.claim(), "replenishment", '{"items": []}') == "completed"
    assert db.get(ctx, run)["result"] == {"items": []}
    db.execute("DELETE FROM membership_warehouse_scopes WHERE user_id=:u AND warehouse_code=:c", u=ctx.user, c=ctx.warehouses[0])
    assert db.get(ctx, run) is None
    assert db.call(db.api, "list_runs", **ctx.ids) == []
    assert sqlstate(lambda: db.create(ctx, request)) == "P1204"


def test_knowledge_result_does_not_depend_on_warehouses(db):
    ctx = db.member()
    run = db.create(ctx)["run_id"]
    db.finish(db.claim(), "knowledge", '{"evidence_status": "grounded"}', '[{"id": 1}]')
    db.execute("DELETE FROM membership_warehouse_scopes WHERE user_id=:u", u=ctx.user)
    assert db.get(ctx, run)["intent"] == "knowledge"


def test_revocation_during_run_stops_steps_and_saving(db):
    ctx = db.member(2)
    run = db.create(ctx)["run_id"]
    job = db.claim()
    lease = {"run": run, "lease": job["lease"]}
    assert sorted(db.call(db.worker, "authorize_step", **lease)[0]["authorize_step"]) == ctx.warehouses
    db.execute("DELETE FROM membership_warehouse_scopes WHERE warehouse_code=:c", c=ctx.warehouses[0])
    assert sqlstate(lambda: db.call(db.worker, "authorize_step", **lease)) == "P1204"
    assert sqlstate(lambda: db.finish(job)) == "P1204"


# ---------------------------------------------------------------- 佇列、租約與取消

def test_two_workers_never_claim_the_same_run(db):
    runs = {db.create(db.member())["run_id"] for _ in range(6)}
    with ThreadPoolExecutor(8) as pool:
        claimed = [row["run_id"] for row in pool.map(lambda _: db.claim(), range(8)) if row]
    assert sorted(claimed) == sorted(runs)


def test_expired_lease_is_retried_once_and_old_worker_cannot_write(db):
    ctx = db.member()
    run = db.create(ctx)["run_id"]
    old = db.claim()
    db.expire(run)
    new = db.claim()
    assert (new["run_id"], new["attempt"]) == (run, 2)
    for call in (lambda: db.finish(old),
                 lambda: db.call(db.worker, "append_event", run=run, lease=old["lease"], node="classify",
                                 kind="started", duration=None, detail="{}"),
                 lambda: db.call(db.worker, "fail_run", run=run, lease=old["lease"], code="INTERNAL_ERROR", warehouse=None)):
        assert sqlstate(call) == "P1211"
    db.expire(run)
    assert db.claim() is None
    assert (db.get(ctx, run)["run_status"], db.get(ctx, run)["error_code"]) == ("failed", "WORKER_LOST")


def test_queue_timeout_frees_the_users_slots(db):
    ctx = db.member()
    old = [db.create(ctx)["run_id"] for _ in range(2)]
    db.execute("UPDATE agent_ops.agent_runs SET created_at=created_at-interval '11 minutes' WHERE user_id=:u", u=ctx.user)
    assert db.create(ctx)["run_status"] == "queued"
    assert {db.get(ctx, run)["error_code"] for run in old} == {"QUEUE_TIMEOUT"}


def test_cancel_states(db):
    ctx = db.member()
    queued = db.create(ctx)["run_id"]

    def cancel(run):
        return db.call(db.api, "cancel_run", **ctx.ids, run=run)[0]["run_status"]
    assert cancel(queued) == "cancelled"
    assert db.claim() is None

    running = db.create(ctx)["run_id"]
    job = db.claim()
    assert cancel(running) == "running"
    assert sqlstate(lambda: db.call(db.worker, "authorize_step", run=running, lease=job["lease"])) == "P1210"
    assert db.finish(job) == "cancelled"
    assert (db.get(ctx, running)["result"], cancel(running)) == (None, "cancelled")

    # Worker 在取消後中斷：不重試，直接收斂為已取消。
    lost = db.create(ctx)["run_id"]
    db.claim(); cancel(lost); db.expire(lost)
    assert db.claim() is None
    assert db.get(ctx, lost)["run_status"] == "cancelled"


# ---------------------------------------------------------------- 結果契約與事件

@pytest.mark.parametrize("intent,output,refs,state", [
    (None, "{}", "[]", "23514"), ("unknown", "{}", "[]", "23514"), ("stock_status", None, "[]", "22023"),
    ("stock_status", "{}", None, "22023"), ("knowledge", '{"evidence_status":"grounded"}', "[]", "22023"),
    ("knowledge", "{}", "[]", "22023"), ("knowledge", "{}", '{"a":1}', "22023"),
])
def test_invalid_results_are_rejected(db, intent, output, refs, state):
    db.create(db.member())
    job = db.claim()
    assert sqlstate(lambda: db.finish(job, intent, output, refs)) == state


def test_erp_result_requires_a_warehouse(db):
    db.create(db.member(0))
    assert sqlstate(lambda: db.finish(db.claim())) == "23514"


def test_failure_code_and_warehouse_are_validated(db):
    ctx = db.member()
    run = db.create(ctx)["run_id"]
    lease = {"run": run, "lease": db.claim()["lease"]}
    assert sqlstate(lambda: db.call(db.worker, "fail_run", **lease, code="SELECT 1", warehouse=None)) == "23514"
    assert sqlstate(lambda: db.call(db.worker, "fail_run", **lease, code="ERP_ERROR", warehouse="WH-X")) == "22023"
    db.call(db.worker, "fail_run", **lease, code="ERP_ERROR", warehouse=ctx.warehouses[0])
    assert db.get(ctx, run)["error_warehouse"] == ctx.warehouses[0]


def test_events_show_latest_attempt_and_are_append_only(db):
    ctx = db.member()
    run = db.create(ctx)["run_id"]
    for node in ("classify", "analyze"):
        db.call(db.worker, "append_event", run=run, lease=db.claim()["lease"], node=node, kind="completed",
                duration=5, detail="{}")
        if node == "classify":
            db.expire(run)
    assert db.get(ctx, run)["events"] == [{"name": "analyze", "type": "completed", "duration_ms": 5}]
    for statement in ("UPDATE agent_ops.agent_run_events SET node_name='x'", "DELETE FROM agent_ops.agent_run_events",
                      "TRUNCATE agent_ops.agent_run_events"):
        assert sqlstate(lambda: db.execute(statement)) == "42501"


def test_member_with_runs_can_still_be_removed(db):
    ctx = db.member()
    db.create(ctx)
    db.execute("DELETE FROM memberships WHERE tenant_id=:t AND user_id=:u", t=ctx.tenant, u=ctx.user)
    assert db.execute("SELECT count(*) AS n FROM agent_ops.agent_runs WHERE user_id=:u", u=ctx.user)[0]["n"] == 1


def test_list_is_newest_first_limited_and_without_results(db):
    ctx = db.member()
    for number in range(22):
        db.create(ctx, message=f"問題 {number}")
        db.finish(db.claim())
    rows = db.call(db.api, "list_runs", **ctx.ids)
    assert [row["message"] for row in rows] == [f"問題 {n}" for n in range(21, 1, -1)]
    assert set(rows[0]) == {"run_id", "run_status", "message", "intent", "created_at"}
    assert HASH not in str(rows)
