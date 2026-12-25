"""Migration 0027：Worker 只有 agent_run_worker，且只能以手上執行的身分讀取文件（真實 PostgreSQL）。"""

from concurrent.futures import ThreadPoolExecutor
import json
import os
import time
from types import SimpleNamespace
import uuid

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from src import agent_flow
from src.agent_errors import LeaseLost, RunCancelled
from src.agent_flow import FlowServices
from src.agent_store import ClaimedRun, RunAuthority, RunStore
from src.agent_worker import WorkerConfigurationError, check_database_login, process
from src.document_uploads import DocumentNotFound, KnowledgeContextChanged, SessionUnauthorized
from src.erp_tools import load_erp_config
from src.knowledge_auth import ChunkAuthorizationRef, list_authorized_publications, verify_query_chunks

from m3_support import database, db, requires_postgres, sqlstate  # noqa: F401
from test_m2_04_a_postgres import _create_verified_build_fixture, m2_04_env  # noqa: F401
from test_m3_agent_language import Model

pytestmark = requires_postgres
USAGE, ONLY_SET, ONLY_ADMIN = ("INHERIT TRUE, SET FALSE, ADMIN FALSE", "INHERIT FALSE, SET TRUE, ADMIN FALSE",
                               "INHERIT FALSE, SET FALSE, ADMIN TRUE")
WORKER_FUNCTIONS = {"claim_run", "authorize_step", "append_event", "finish_run", "fail_run",
                    "list_run_publications", "verify_run_chunks"}


# ---------------------------------------------------------------- 權限

def test_worker_login_has_no_other_effective_privileges(db):  # noqa: F811
    """盤點所有非系統 Schema，而不是抽查幾張表。"""
    with db.worker.connect() as connection:
        relations = connection.execute(text("""SELECT c.oid::regclass::text FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname NOT IN ('pg_catalog', 'information_schema') AND n.nspname NOT LIKE 'pg_t%' AND (
              (c.relkind IN ('r', 'p', 'v', 'm') AND (has_table_privilege(c.oid, 'SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER')
                OR has_any_column_privilege(c.oid, 'SELECT,INSERT,UPDATE,REFERENCES')))
              OR (c.relkind = 'S' AND has_sequence_privilege(c.oid, 'USAGE,SELECT,UPDATE')))""")).scalars().all()
        functions = connection.execute(text("""SELECT n.nspname || '.' || p.proname, p.prosecdef, p.prorettype = 'trigger'::regtype
            FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
            WHERE n.nspname NOT IN ('pg_catalog', 'information_schema') AND has_schema_privilege(n.oid, 'USAGE')
              AND has_function_privilege(p.oid, 'EXECUTE')""")).all()
    assert relations == []
    assert {name for name, _, trigger in functions if not trigger} == {f"agent_ops.{name}" for name in WORKER_FUNCTIONS}
    assert not any(definer for _, definer, trigger in functions if trigger)


def test_worker_login_cannot_read_identities_or_call_api_functions(db):  # noqa: F811
    ids = dict(db.member().ids)
    statements = ["SELECT password_hash FROM users", "SELECT * FROM sessions", "SELECT * FROM documents",
                  "DELETE FROM memberships", "INSERT INTO membership_warehouse_scopes VALUES (:t,:u,'X')",
                  "SELECT * FROM document_publication.list_authorized_publications(:t,:u,:s)",
                  "SELECT * FROM document_publication.list_publications_core(:t,:u,:s)",
                  "SELECT * FROM agent_ops.list_runs(:t,:u,:s)"]
    for statement in statements:
        with db.worker.connect() as connection:
            used = {key: value for key, value in ids.items() if f":{key}" in statement}
            assert sqlstate(lambda: connection.execute(text(statement), used)) == "42501", statement


def _login(db, *grants):  # noqa: F811
    engine = create_engine(db.login())
    for role, options in grants:
        db.execute(f"GRANT {role} TO {engine.url.username} WITH {options}")
    return engine


@pytest.mark.parametrize("role,options", [("agent_runtime", USAGE), ("agent_runtime", ONLY_SET), ("agent_runtime", ONLY_ADMIN),
                                          ("indirect", USAGE), ("agent_vector_worker", USAGE), ("agent_publication_owner", USAGE)])
def test_worker_login_with_any_other_role_is_rejected(db, role, options):  # noqa: F811
    if role == "indirect":
        role = f"m3_group_{uuid.uuid4().hex[:8]}"
        db.execute(f"CREATE ROLE {role} NOLOGIN")
        db.execute(f"GRANT agent_runtime TO {role} WITH {USAGE}")
    engine = _login(db, ("agent_run_worker", USAGE), (role, options))
    assert sqlstate(lambda: db.call(engine, "claim_run")) == "42501"
    with pytest.raises(WorkerConfigurationError, match=role):
        check_database_login(engine)
    if role == "agent_runtime" and options == USAGE:
        assert sqlstate(lambda: db.call(engine, "list_runs", **db.member().ids)) == "42501"
    engine.dispose()


@pytest.mark.parametrize("grant", ["SELECT ON public.users", "SELECT (email) ON public.users"])
def test_startup_rejects_direct_grants(db, grant):  # noqa: F811
    engine = _login(db, ("agent_run_worker", USAGE))
    check_database_login(engine)
    db.execute(f"GRANT {grant} TO {engine.url.username}")
    with pytest.raises(WorkerConfigurationError, match="pg_class"):
        check_database_login(engine)
    engine.dispose()


def test_startup_rejects_owned_objects(db):  # noqa: F811
    engine = _login(db, ("agent_run_worker", USAGE))
    table = f"public.owned_{uuid.uuid4().hex[:8]}"
    db.execute(f"CREATE TABLE {table} (id int)")
    db.execute(f"ALTER TABLE {table} OWNER TO {engine.url.username}")
    try:
        with pytest.raises(WorkerConfigurationError, match="pg_class"):
            check_database_login(engine)
    finally:
        db.execute(f"DROP TABLE {table}")
        engine.dispose()


@pytest.mark.parametrize("grant,kind", [
    ("SELECT ON public.users", "pg_class"), ("SELECT (email) ON public.users", "pg_class"),
    ("EXECUTE ON FUNCTION document_publication.assert_runtime_caller()", "pg_proc"),
    ("EXECUTE ON FUNCTION agent_ops.list_runs(uuid, uuid, uuid)", "list_runs"),
    ("CREATE ON SCHEMA agent_ops", "CREATE"), ("CREATE ON DATABASE {database}", "CREATE"),
])
def test_startup_rejects_grants_on_worker_role_itself(db, grant, kind):  # noqa: F811
    """授權給群組角色時，登入本身沒有任何直接授權，但同樣能使用。"""
    grant = grant.format(database=f'"{db.url.database}"')
    db.execute(f"GRANT {grant} TO agent_run_worker")
    try:
        with pytest.raises(WorkerConfigurationError, match=kind):
            check_database_login(db.worker)
    finally:
        db.execute(f"REVOKE {grant} FROM agent_run_worker")
    check_database_login(db.worker)


@pytest.mark.parametrize("grant,name", [
    ("SELECT ON public.users", "users"), ("SELECT (email) ON public.users", "users"),
    ("EXECUTE ON FUNCTION document_publication.list_publications_core(uuid, uuid, uuid)", "list_publications_core"),
])
def test_startup_rejects_grants_to_public(db, grant, name):  # noqa: F811
    """授權給 PUBLIC 不會記在任何角色名下，必須以有效權限檢查。"""
    db.execute(f"GRANT {grant} TO PUBLIC")
    db.execute("GRANT USAGE ON SCHEMA document_publication TO PUBLIC")
    try:
        with pytest.raises(WorkerConfigurationError, match=name):
            check_database_login(db.worker)
    finally:
        db.execute(f"REVOKE {grant} FROM PUBLIC")
        db.execute("REVOKE USAGE ON SCHEMA document_publication FROM PUBLIC")
    check_database_login(db.worker)


def test_startup_allows_connect_granted_to_worker_role(db):  # noqa: F811
    database = db.url.database
    db.execute(f'GRANT CONNECT ON DATABASE "{database}" TO agent_run_worker')
    try:
        check_database_login(db.worker)
    finally:
        db.execute(f'REVOKE CONNECT ON DATABASE "{database}" FROM agent_run_worker')


def test_member_functions_reject_login_with_other_worker_role(db):  # noqa: F811
    """API 函式改為轉呼叫內部函式後，仍須先檢查呼叫端。"""
    ids, engine = db.member().ids, _login(db, ("agent_runtime", USAGE), ("agent_vector_worker", USAGE))
    for call in ("list_authorized_publications(:t,:u,:s)", "verify_query_chunks(:t,:u,:s,NULL,NULL,NULL,NULL)"):
        with engine.connect() as connection:
            assert sqlstate(lambda: connection.execute(text(f"SELECT * FROM document_publication.{call}"), ids)) == "42501"
    engine.dispose()


def test_regular_api_logins_still_work(db):  # noqa: F811
    ctx = db.member()
    name = f"m3_{uuid.uuid4().hex[:10]}"
    db.execute(f"CREATE ROLE {name} LOGIN PASSWORD 'synthetic' IN ROLE agent_runtime")
    engine = create_engine(db.url.set(username=name, password="synthetic"))
    for candidate in (engine, db.api):
        assert db.call(candidate, "list_runs", **ctx.ids) == []
    engine.dispose()


def test_internal_functions_reject_superuser_and_owner_members(db):  # noqa: F811
    """擁有者角色日後若誤設成員，也不得任選身分讀取文件。"""
    ids = db.member().ids
    owner, publisher = _login(db, ("agent_run_owner", USAGE)), _login(db, ("agent_publication_owner", USAGE))
    for engine in (db.admin, owner, publisher):
        for call in ("list_publications_core(:t,:u,:s)", "verify_chunks_core(:t,:u,:s,NULL,NULL,NULL,NULL)"):
            with engine.connect() as connection:
                assert sqlstate(lambda: connection.execute(
                    text(f"SELECT * FROM document_publication.{call}"), ids)) == "42501"
    for engine, role in ((owner, "agent_run_owner"), (publisher, "agent_publication_owner")):
        db.execute(f"REVOKE {role} FROM {engine.url.username}")
        engine.dispose()


# ---------------------------------------------------------------- 文件授權

@pytest.fixture
def docs(db, m2_04_env):  # noqa: F811
    """兩份已發布文件；提問者為 manager，只透過角色 ACL 取得權限。"""
    env, documents = m2_04_env, []
    owner, headers, _ = env["owner"]
    for index in range(2):
        created = env["client"].post("/api/v1/documents", headers={**headers, "Idempotency-Key": str(uuid.uuid4())},
                                     data={"title": f"合成文件{index}"},
                                     files={"file": ("a.pdf", b"%PDF-1.4\n" + str(index).encode(), "application/pdf")}).json()
        document, version = uuid.UUID(created["document_id"]), uuid.UUID(created["version_id"])
        build = _create_verified_build_fixture(env["admin"], tenant_id=env["tenant_a"], doc_id=document, ver_id=version,
                                               actor_id=owner, chunk_text=f"退貨須於 {index + 7} 天內申請。")
        response = env["client"].post(f"/api/v1/documents/{document}/versions/{version}/publish", headers=headers,
                                      json={"build_id": str(build), "expected_publication_revision": 0})
        assert response.status_code == 200
        db.execute("INSERT INTO document_acl(tenant_id,document_id,role) VALUES (:t,:d,'manager')", t=env["tenant_a"], d=document)
        documents.append(ChunkAuthorizationRef(version, 0, build, 1))
    user, _, session = env["manager"]
    ctx = SimpleNamespace(tenant=env["tenant_a"], user=user, session=session,
                          ids={"t": env["tenant_a"], "u": user, "s": session})
    outsider, _, other_session = env["outsider"]
    other = SimpleNamespace(ids={"t": env["tenant_b"], "u": outsider, "s": other_session})
    return SimpleNamespace(ctx=ctx, other=other, refs=documents)


def claim(db, ctx):  # noqa: F811
    db.create(ctx, message="退貨期限？")
    return ClaimedRun(**db.claim())


def outcome(call):
    try:
        return call()
    except (SessionUnauthorized, DocumentNotFound, KnowledgeContextChanged) as error:
        return type(error)


def as_member(db, ctx, refs, strict):  # noqa: F811
    ids = (ctx.tenant, ctx.user, ctx.session)
    with Session(db.api) as session:
        return (outcome(lambda: list_authorized_publications(session, *ids)),
                outcome(lambda: verify_query_chunks(session, *ids, refs, strict_all=strict)))


def as_run(db, run, refs, strict):  # noqa: F811
    authority = RunAuthority(run)
    with Session(db.worker) as session:
        return (outcome(lambda: authority.list_publications(session)),
                outcome(lambda: authority.verify_chunks(session, refs, strict_all=strict)))


def test_run_functions_match_member_functions(db, docs):  # noqa: F811
    run = claim(db, docs.ctx)
    points = [ChunkAuthorizationRef(r.version_id, 0, r.build_id, 1, chunk.point_id)
              for r, chunk in zip(docs.refs, as_run(db, run, docs.refs, True)[1])]
    first = docs.refs[0]
    stale = [ChunkAuthorizationRef(first.version_id, 0, first.build_id, 2)]
    missing = [first, ChunkAuthorizationRef(first.version_id, 9, first.build_id, 1)]
    for refs in (docs.refs, docs.refs[::-1], points, stale, missing):
        for strict in (True, False):
            assert as_run(db, run, refs, strict) == as_member(db, docs.ctx, refs, strict)
    publications, chunks = as_run(db, run, docs.refs, True)
    assert len(publications) == 2 and [c.content for c in chunks] == ["退貨須於 7 天內申請。", "退貨須於 8 天內申請。"]
    assert as_run(db, run, stale, True)[1] is KnowledgeContextChanged


def one_call(db, run, refs, name):  # noqa: F811
    """只執行一個函式，確保等待鎖的就是被斷言的那次呼叫。"""
    authority = RunAuthority(run)
    with Session(db.worker) as session:
        if name == "list":
            return outcome(lambda: authority.list_publications(session))
        return outcome(lambda: authority.verify_chunks(session, refs, strict_all=name == "strict"))


CALLS = ("list", "candidates", "strict")

def test_wrong_point_and_strict_mode_are_enforced_by_the_database(db, docs):  # noqa: F811
    run, first = claim(db, docs.ctx), docs.refs[0]
    wrong = [ChunkAuthorizationRef(first.version_id, 0, first.build_id, 1, uuid.uuid4())]
    assert as_run(db, run, wrong, False)[1] == []
    assert as_run(db, run, wrong, True)[1] is KnowledgeContextChanged
    # 直接呼叫 SQL：嚴格模式不得只靠 Python 端的筆數檢查。
    with db.worker.connect() as connection:
        assert sqlstate(lambda: connection.execute(text("""SELECT * FROM agent_ops.verify_run_chunks(
            :r, :l, ARRAY[CAST(:v AS uuid)], ARRAY[9], ARRAY[CAST(:b AS uuid)], ARRAY[1::bigint], true, NULL)"""),
            {"r": run.run_id, "l": run.lease, "v": first.version_id, "b": first.build_id})) == "P1207"


REVOCATIONS = {
    "停用使用者": ("UPDATE users SET status='disabled' WHERE id=:u", SessionUnauthorized),
    "登出": ("UPDATE sessions SET revoked_at=GREATEST(created_at, clock_timestamp()) WHERE id=:s", SessionUnauthorized),
    "移除成員": ("DELETE FROM memberships WHERE (tenant_id,user_id)=(:t,:u)", DocumentNotFound),
    "撤銷文件授權": ("DELETE FROM document_acl WHERE tenant_id=:t AND role='manager'", KnowledgeContextChanged),
}


def _bind(statement, ids):
    return {key: value for key, value in ids.items() if f":{key}" in statement}


@pytest.mark.parametrize("name", REVOCATIONS)
def test_revocations_apply_equally_to_run_functions(db, docs, name):  # noqa: F811
    statement, expected = REVOCATIONS[name]
    run = claim(db, docs.ctx)
    db.execute(statement, **_bind(statement, docs.ctx.ids))
    assert as_run(db, run, docs.refs, True) == as_member(db, docs.ctx, docs.refs, True)
    assert as_run(db, run, docs.refs, True)[1] is expected


@pytest.mark.parametrize("call", CALLS)
@pytest.mark.parametrize("name", REVOCATIONS)
def test_revocation_committed_while_waiting_is_honoured(db, docs, name, call):  # noqa: F811
    statement, expected = REVOCATIONS[name]
    if expected is KnowledgeContextChanged and call != "strict":
        expected = []  # 清單與候選核對只回傳仍有權限的內容。
    run = claim(db, docs.ctx)
    with ThreadPoolExecutor(1) as pool, db.admin.connect() as admin:
        transaction = admin.begin()
        admin.execute(text(statement), _bind(statement, docs.ctx.ids))
        waiting = pool.submit(one_call, db, run, docs.refs, call)
        time.sleep(0.5)
        assert not waiting.done()
        transaction.commit()
        assert waiting.result(10) == expected


@pytest.mark.parametrize("call", CALLS)
def test_cancel_committed_while_waiting_is_honoured(db, docs, call):  # noqa: F811
    run = claim(db, docs.ctx)
    with ThreadPoolExecutor(1) as pool, db.admin.connect() as admin:
        transaction = admin.begin()
        admin.execute(text("UPDATE agent_ops.agent_runs SET cancel_requested=true WHERE id=:r"), {"r": run.run_id})
        waiting = pool.submit(one_call, db, run, docs.refs, call)
        time.sleep(0.5)
        assert not waiting.done()
        transaction.commit()
        with pytest.raises(RunCancelled):
            waiting.result(10)


def test_lease_decides_identity_and_must_be_current(db, docs):  # noqa: F811
    run, other = claim(db, docs.ctx), claim(db, docs.other)
    # 有效租約也不能讀取其他租戶的文件。
    assert as_run(db, other, docs.refs, False) == ([], [])
    assert as_run(db, other, docs.refs, True)[1] is KnowledgeContextChanged

    def rejected(candidate):
        for call in (lambda a, s: a.list_publications(s), lambda a, s: a.verify_chunks(s, docs.refs, strict_all=True)):
            with Session(db.worker) as session, pytest.raises(LeaseLost):
                call(RunAuthority(candidate), session)
    swapped = ClaimedRun(**{**run.__dict__, "lease": other.lease})
    rejected(swapped)
    db.expire(run.run_id)
    rejected(run)
    again = ClaimedRun(**db.claim())  # 由另一個 Worker 接手後，舊租約仍無效。
    assert again.run_id == run.run_id
    rejected(run)
    assert len(as_run(db, again, docs.refs, True)[1]) == 2
    db.finish({"run_id": again.run_id, "lease": again.lease}, intent="unsupported")
    rejected(again)


@pytest.mark.parametrize("call", CALLS)
def test_busy_maintenance_lock_fails_quickly(db, docs, call):  # noqa: F811
    run = claim(db, docs.ctx)
    with ThreadPoolExecutor(1) as pool, db.admin.connect() as admin:
        admin.execute(text("SELECT pg_advisory_lock(1201201)"))
        try:
            waiting = pool.submit(sqlstate, lambda: one_call(db, run, docs.refs, call))
            assert waiting.result(4) == "55P03"
        finally:  # 逾時設定若遺失，仍須釋放鎖讓測試失敗而不是卡住。
            admin.execute(text("SELECT pg_advisory_unlock(1201201)"))


# ---------------------------------------------------------------- 完整流程

class Asker(Model):
    """分類後先以英文作答，再以中文重答，使流程經過全部五個驗權時點。"""

    config = SimpleNamespace(model="synthetic", model_digest="0" * 64, num_ctx=16384, max_output_tokens=512)

    def __init__(self):
        super().__init__("")
        self.questions = 0

    def chat(self, *, system, user, **options):
        if "sources" not in json.loads(user):
            self.content = '{"intent": "knowledge", "skus": []}'
        else:
            self.questions += 1
            answer = "Return within 7 days." if self.questions == 1 else "須於 7 天內申請退貨。"
            self.content = json.dumps({"evidence_status": "supported", "answer": answer, "citations": ["S1"]})
        return super().chat(system=system, user=user, **options)


class Embedder:
    def count_tokens(self, _):
        return 5

    def embed_query(self, _, *, expected_model_spec_hash):
        return SimpleNamespace(dense=[0.0], sparse=SimpleNamespace(indices=[1], values=[1.0]))


@pytest.fixture
def ask(db, docs, monkeypatch):  # noqa: F811
    """執行知識問題；`before(n)` 在第 n 次驗權前觸發，用來模擬途中變更。"""
    def run(before=lambda number, run: None):
        calls, model = [], Asker()

        class Observed(RunAuthority):
            def __init__(self, claimed):
                super().__init__(claimed)
                self.claimed = claimed

            def list_publications(self, session):
                calls.append("list")
                before(len(calls), self.claimed)
                return super().list_publications(session)

            def verify_chunks(self, session, refs, *, strict_all):
                calls.append("strict" if strict_all else "candidates")
                before(len(calls), self.claimed)
                return super().verify_chunks(session, refs, strict_all=strict_all)
        monkeypatch.setattr(agent_flow, "RunAuthority", Observed)

        def hits(**_):
            rows = db.execute("""SELECT cp.document_id, cp.version_id, cp.build_id, mc.point_id
                FROM document_publication.current_publications cp JOIN vector_index.manifest_chunks mc
                  ON (mc.tenant_id, mc.build_id) = (cp.tenant_id, cp.build_id) WHERE cp.tenant_id=:t""", t=docs.ctx.tenant)
            return [{"id": str(r["point_id"]), "score": 1.0, "payload": {
                "tenant_id": str(docs.ctx.tenant), "chunk_index": 0,
                **{key: str(r[key]) for key in ("document_id", "version_id", "build_id")}}} for r in rows]
        store = SimpleNamespace(query_hybrid=hits)
        services = FlowServices(db.worker, RunStore(db.worker), load_erp_config(os.environ), lambda: model, Embedder, lambda *_: store)
        created = db.create(docs.ctx, message="退貨期限？")["run_id"]
        status = process(services, services.store.claim())
        row = db.execute("SELECT status, error_code, result FROM agent_ops.agent_runs WHERE id=:r", r=created)[0]
        return SimpleNamespace(status=status, row=row, calls=calls, asked=model.questions)
    return run


def test_every_check_of_a_knowledge_run_uses_the_lease(ask):
    done = ask()
    assert (done.status, done.calls) == ("completed", ["list", "candidates", "strict", "strict", "strict"])
    assert done.row["result"]["explanation"] == "須於 7 天內申請退貨。" and done.asked == 2


# 第 n 次驗權前發生變更時，模型最多已收到幾次請求。
RECEIVED = {1: 0, 2: 0, 3: 0, 4: 1, 5: 2}


@pytest.mark.parametrize("number", RECEIVED)
def test_cancel_and_lost_lease_are_not_reported_as_service_failure(db, ask, number):  # noqa: F811
    for change, status in (("cancel_requested=true", "cancelled"), ("lease_token=gen_random_uuid()", "lease_lost")):
        done = ask(lambda current, run: db.execute(
            f"UPDATE agent_ops.agent_runs SET {change} WHERE id=:r", r=run.run_id) if current == number else None)
        assert (done.status, done.row["error_code"], done.row["result"], done.asked) == (status, None, None, RECEIVED[number])
        db.clear()


@pytest.mark.parametrize("number", RECEIVED)
def test_revoked_document_never_reaches_the_answer(db, docs, ask, number):  # noqa: F811
    done = ask(lambda current, _: db.execute(
        "DELETE FROM document_acl WHERE tenant_id=:t", t=docs.ctx.tenant) if current == number else None)
    assert done.asked == RECEIVED[number]
    if number <= 2:  # 尚未取得任何文件，等同沒有可查的資料。
        assert (done.status, done.row["result"]["evidence_status"]) == ("completed", "insufficient")
    else:
        assert (done.status, done.row["error_code"], done.row["result"]) == ("failed", "KNOWLEDGE_CONTEXT_CHANGED", None)
