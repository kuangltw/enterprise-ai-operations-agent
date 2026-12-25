"""Agent API：真實 PostgreSQL 與真實登入權杖。"""

import json
import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from src import agent_runs
from src.auth import get_db
from src.document_uploads import KnowledgeContextChanged, SessionUnauthorized
from src.main import app
from src.settings import settings
from src.tokens import issue_access_token

from m3_support import database, db, requires_postgres  # noqa: F401

pytestmark = requires_postgres
URL = "/api/v1/agent/runs"


@pytest.fixture
def api(db, monkeypatch):  # noqa: F811
    def session():
        with Session(db.api) as value:
            yield value
    monkeypatch.setattr(agent_runs, "_login_checked", False)
    app.dependency_overrides[get_db] = session
    yield TestClient(app)
    app.dependency_overrides.clear()


def headers(ctx, **extra):
    token = issue_access_token(ctx.user, ctx.session, settings.jwt_signing_key).token
    return {"Authorization": f"Bearer {token}", "X-Tenant-ID": str(ctx.tenant), **extra}


def create(api, ctx, message="庫存狀況", key=None, **context):
    return api.post(URL, json={"message": message, **({"context": context} if context else {})},
                    headers=headers(ctx, **{"Idempotency-Key": str(key or uuid.uuid4())}))


def test_create_read_list_and_complete(api, db):  # noqa: F811
    ctx = db.member()
    accepted = create(api, ctx, "  哪些商品要補貨？ ")
    assert accepted.status_code == 202 and accepted.json()["status"] == "queued"
    run = accepted.json()["run_id"]
    job = db.claim()
    db.call(db.worker, "append_event", run=run, lease=job["lease"], node="classify", kind="started", duration=None, detail="{}")
    running = api.get(f"{URL}/{run}", headers=headers(ctx))
    assert running.json()["steps"] == [{"name": "classify", "status": "running", "duration_ms": None}]
    assert running.headers["Cache-Control"] == "no-store"
    item = {"warehouse_code": ctx.warehouses[0], "sku": "S", "name": "<b>x</b>", "unit": "PCS", "suggested_quantity": "96.000", "decision": "replenish"}
    db.finish(job, "replenishment", json.dumps({"explanation": "說明", "explanation_source": "template", "as_of": "2026-12-24T10:00:00.000Z",
                                                "items": [item], "missing_skus": []}))
    body = api.get(f"{URL}/{run}", headers=headers(ctx)).json()
    assert (body["status"], body["message"], body["intent"], body["items"][0]["suggested_quantity"]) == \
        ("completed", "哪些商品要補貨？", "replenishment", "96.000")
    listed = api.get(URL, headers=headers(ctx)).json()["items"]
    assert [row["run_id"] for row in listed] == [run] and "items" not in listed[0] and "explanation" not in listed[0]


def test_idempotency(api, db):  # noqa: F811
    ctx, key = db.member(2), uuid.uuid4()
    first = create(api, ctx, key=key, warehouse_codes=ctx.warehouses)
    same = create(api, ctx, key=key, warehouse_codes=[*reversed(ctx.warehouses), ctx.warehouses[0]])
    assert first.json() == same.json()
    for changed in (create(api, ctx, "其他問題", key=key, warehouse_codes=ctx.warehouses), create(api, ctx, key=key),
                    create(api, ctx, key=key, warehouse_codes=ctx.warehouses, period_days=31)):
        assert (changed.status_code, changed.json()["error"]["code"]) == (409, "IDEMPOTENCY_CONFLICT")


def test_active_limit_and_cancel(api, db):  # noqa: F811
    ctx = db.member()
    run = create(api, ctx).json()["run_id"]
    create(api, ctx)
    assert create(api, ctx).status_code == 429
    assert api.post(f"{URL}/{run}/cancel", headers=headers(ctx)).json()["status"] == "cancelled"
    assert create(api, ctx).status_code == 202


@pytest.mark.parametrize("body", [
    {}, {"message": ""}, {"message": "   "}, {"message": "x" * 1001}, {"message": "a\x00b"}, {"message": "x", "tools": []},
    {"message": "x", "context": {"warehouse_codes": []}}, {"message": "x", "context": {"warehouse_codes": ["W"] * 21}},
    {"message": "x", "context": {"period_days": 6}}, {"message": "x", "context": {"period_days": 91}},
    {"message": "x", "context": {"period_days": "30"}}, {"message": "x", "context": {"tenant_id": "y"}},
])
def test_invalid_requests(api, db, body):  # noqa: F811
    assert api.post(URL, json=body, headers=headers(db.member(), **{"Idempotency-Key": str(uuid.uuid4())})).status_code == 422


def test_length_is_checked_after_normalization(api, db):  # noqa: F811
    # U+0958 正規化後變成兩個字；若只在正規化前檢查，會撞上資料庫約束並把問題內容寫進資料庫日誌。
    assert create(api, db.member(), "\u0958" * 600).status_code == 422


def test_unpaired_surrogate_and_missing_key_are_rejected(api, db):  # noqa: F811
    ctx = db.member()
    raw = api.post(URL, content=b'{"message":"\\ud800"}', headers=headers(ctx, **{"Idempotency-Key": str(uuid.uuid4()), "Content-Type": "application/json"}))
    assert raw.status_code == 422
    assert api.post(URL, json={"message": "x"}, headers=headers(ctx)).status_code == 422


def test_access_boundaries(api, db):  # noqa: F811
    ctx = db.member()
    run = create(api, ctx).json()["run_id"]
    colleague, stranger = db.member(tenant=ctx.tenant, role="admin"), db.member()
    responses = []
    for other in (colleague, stranger):
        for call in (api.get(f"{URL}/{run}", headers=headers(other)), api.post(f"{URL}/{run}/cancel", headers=headers(other)),
                     create(api, other, warehouse_codes=ctx.warehouses)):
            assert call.status_code == 404
            responses.append(call.json()["error"]["message"])
    assert len(set(responses)) == 1
    wrong_tenant = {**headers(stranger), "X-Tenant-ID": str(ctx.tenant)}
    assert api.get(f"{URL}/{run}", headers=wrong_tenant).status_code == 404
    assert api.get(f"{URL}/{uuid.uuid4()}", headers=headers(ctx)).status_code == 404
    assert api.get(URL).status_code == 401 or api.get(URL).status_code == 422


def test_revocations_take_effect_on_read(api, db):  # noqa: F811
    ctx = db.member()
    run = create(api, ctx).json()["run_id"]
    db.finish(db.claim(), "stock_status", '{"items": [], "explanation": "x", "explanation_source": "template"}')
    assert api.get(f"{URL}/{run}", headers=headers(ctx)).status_code == 200
    db.execute("DELETE FROM membership_warehouse_scopes WHERE user_id=:u", u=ctx.user)
    assert api.get(f"{URL}/{run}", headers=headers(ctx)).status_code == 404
    db.execute("UPDATE sessions SET revoked_at=GREATEST(created_at, clock_timestamp()) WHERE id=:s", s=ctx.session)
    assert api.get(f"{URL}/{run}", headers=headers(ctx)).status_code == 401


def test_knowledge_sources_are_reverified_on_every_read(api, db, monkeypatch):  # noqa: F811
    ctx = db.member()
    run = create(api, ctx).json()["run_id"]
    ref = {"version_id": str(uuid.uuid4()), "chunk_index": 3, "build_id": str(uuid.uuid4()), "publication_revision": 2, "point_id": str(uuid.uuid4())}
    result = {"explanation": "答案", "explanation_source": "knowledge", "evidence_status": "supported", "language_mismatch": True, "items": [], "citations": []}
    db.finish(db.claim(), "knowledge", json.dumps(result), json.dumps([ref]))
    # 不存在的來源：真實重驗函式必須讓結果無法讀取。
    assert api.get(f"{URL}/{run}", headers=headers(ctx)).status_code == 404
    seen = []
    monkeypatch.setattr(agent_runs, "verify_query_chunks", lambda *arguments, **options: seen.append((arguments[1:], options)))
    body = api.get(f"{URL}/{run}", headers=headers(ctx)).json()
    assert body["language_mismatch"] is True and body["explanation"] == "答案"
    (tenant, user, session, refs), options = seen[0]
    assert (tenant, user, session, options) == (ctx.tenant, ctx.user, ctx.session, {"strict_all": True})
    assert (str(refs[0].version_id), refs[0].chunk_index, refs[0].publication_revision) == (ref["version_id"], 3, 2)

    def fail(error):
        def call(*_, **__):
            raise error("x")
        monkeypatch.setattr(agent_runs, "verify_query_chunks", call)
        return api.get(f"{URL}/{run}", headers=headers(ctx)).status_code
    assert (fail(KnowledgeContextChanged), fail(SessionUnauthorized)) == (404, 401)


def test_failure_message_is_fixed(api, db):  # noqa: F811
    ctx = db.member()
    run = create(api, ctx).json()["run_id"]
    db.call(db.worker, "fail_run", run=run, lease=db.claim()["lease"], code="ERP_WAREHOUSE_UNAVAILABLE", warehouse=ctx.warehouses[0])
    error = api.get(f"{URL}/{run}", headers=headers(ctx)).json()["error"]
    assert error["warehouse_code"] == ctx.warehouses[0] and "聯絡管理者" in error["message"]


def test_api_login_with_worker_role_disables_feature(api, db):  # noqa: F811
    both = create_engine(db.login("agent_runtime", "agent_run_worker"))

    def session():
        with Session(both) as value:
            yield value
    app.dependency_overrides[get_db] = session
    response = api.get(URL, headers=headers(db.member()))
    assert (response.status_code, response.json()["error"]["code"]) == (503, "AGENT_UNAVAILABLE")


def test_database_failure_returns_generic_error(api, db):  # noqa: F811
    broken = create_engine("postgresql+psycopg://x:y@127.0.0.1:1/z")

    def session():
        with Session(broken) as value:
            yield value
    app.dependency_overrides[get_db] = session
    response = api.get(URL, headers=headers(db.member()))
    assert response.status_code == 503 and "127.0.0.1" not in response.text


def test_openapi_lists_agent_endpoints(api):
    paths = api.get("/openapi.json").json()["paths"]
    assert set(paths[URL]) == {"get", "post"} and set(paths[f"{URL}/{{run_id}}/cancel"]) == {"post"}
    # 前端 api.ts 依賴這些欄位；增減時必須同步修改前端與 CONTRACT。
    schemas = api.get("/openapi.json").json()["components"]["schemas"]
    assert set(schemas["RunDetail"]["properties"]) == {
        "run_id", "status", "created_at", "message", "intent", "warehouse_codes", "period_days", "cancel_requested", "finished_at",
        "explanation", "explanation_source", "as_of", "items", "missing_skus", "citations", "evidence_status", "language_mismatch",
        "steps", "error"}
    assert set(schemas["RunCreate"]["properties"]) == {"message", "context"}
    assert set(schemas["RunContext"]["properties"]) == {"warehouse_codes", "period_days"}
    assert set(schemas["RunItem"]["properties"]) == {
        "warehouse_code", "sku", "name", "unit", "row_version", "on_hand", "reserved", "backordered", "available", "quantity",
        "average_daily_sales", "open_quantity", "order_count", "decision", "inventory_position", "reorder_point", "raw_quantity",
        "suggested_quantity", "warnings", "open_incoming", "sold_quantity", "supplier_name", "lead_time_days", "safety_stock",
        "target_stock", "moq", "pack_size"}
