"""ERP 工具用戶端：以假傳輸測試失敗情境，並對真實 Demo ERP 做契約測試。"""

import asyncio
from decimal import Decimal
import json
import logging
import os
from pathlib import Path
import time
from uuid import uuid4

import httpx
import jwt
import pytest

from src import erp_tools
from src.agent_errors import RunFailed
from src.erp_tools import TOOLS, ErpClient, ErpConfig, UnknownTool, load_erp_config

KEY = "k" * 40
AS_OF = "2026-12-24T10:00:00.000Z"


def item(sku="SKU-1", **changes):
    return {"sku": sku, "name": "商品", "unit": "PCS", "on_hand": "2.000", "reserved": "1.000",
            "backordered": "0.000", "available": "1.000", "row_version": 1, **changes}


def page(items=None, cursor=None, **changes):
    return {"as_of": AS_OF, "warehouse_code": "WH-1", "items": [item()] if items is None else items,
            "next_cursor": cursor, **changes}


class Erp:
    """依序回覆預設回應並記錄收到的請求；`allowed` 模擬目前的倉庫授權。"""

    def __init__(self, monkeypatch, *responses, deadline=30.0):
        monkeypatch.setattr(erp_tools, "RETRY_DELAYS_SECONDS", (0.001, 0.001))
        self.responses, self.requests, self.allowed, self.checks = list(responses), [], ["WH-1"], 0
        self.client = ErpClient(ErpConfig("http://erp", KEY), uuid4(), uuid4(), self.authorize,
                                time.monotonic() + deadline, transport=httpx.MockTransport(self.handle))

    def authorize(self):
        self.checks += 1
        return self.allowed

    def handle(self, request):
        self.requests.append(request)
        response = self.responses.pop(0) if len(self.responses) > 1 else self.responses[0]
        if isinstance(response, Exception):
            raise response
        if callable(response):
            return response(request)
        status, body = response if isinstance(response, tuple) else (200, response)
        return httpx.Response(status, json=body)

    def fetch(self, **options):
        return self.client.fetch("inventory.get_snapshot", "WH-1", **options)

    def failure(self, **options):
        with pytest.raises(RunFailed) as caught:
            self.fetch(**options)
        return caught.value.code


def test_only_registered_tools_can_be_called(monkeypatch):
    erp = Erp(monkeypatch, page())
    with pytest.raises(UnknownTool):
        erp.client.fetch("purchase.create_order", "WH-1")
    with pytest.raises(TypeError):
        TOOLS["x"] = None
    assert erp.requests == []


def test_token_is_bound_to_run_tool_and_warehouse(monkeypatch):
    erp = Erp(monkeypatch, page())
    assert erp.fetch()[0].on_hand == Decimal("2.000")
    token = erp.requests[0].headers["Authorization"].removeprefix("Bearer ")
    claims = jwt.decode(token, KEY, algorithms=["HS256"], audience="demo-erp", issuer="agent-worker")
    assert (claims["tool"], claims["warehouse"]) == ("inventory.get_snapshot", "WH-1")
    assert claims["run_id"] == str(erp.client._run_id) and claims["exp"] - claims["iat"] == 60
    assert jwt.get_unverified_header(token)["typ"] == "erp-service+jwt"


def test_retry_reauthorizes_and_signs_new_token(monkeypatch):
    erp = Erp(monkeypatch, httpx.ConnectError("x"), (503, {}), page())
    erp.fetch()
    tokens = {request.headers["Authorization"] for request in erp.requests}
    assert (len(erp.requests), len(tokens), erp.checks) == (3, 3, 3)


def test_revocation_between_attempts_stops_requests(monkeypatch):
    erp = Erp(monkeypatch, (503, {}))
    original = erp.handle

    def revoke(request):
        erp.allowed = []
        return original(request)
    erp.client._transport = httpx.MockTransport(revoke)
    assert erp.failure() == "AUTHORIZATION_REVOKED"
    assert len(erp.requests) == 1


@pytest.mark.parametrize("response,code,attempts", [
    ((503, {}), "ERP_UNAVAILABLE", 3), (httpx.ReadTimeout("x"), "ERP_UNAVAILABLE", 3),
    ((403, {}), "ERP_WAREHOUSE_UNAVAILABLE", 1), ((401, {}), "ERP_AUTH_FAILED", 1),
    ((400, {}), "ERP_CONTRACT_VIOLATION", 1), ((302, {}), "ERP_CONTRACT_VIOLATION", 1), ((500, {}), "ERP_CONTRACT_VIOLATION", 1),
])
def test_status_handling(monkeypatch, response, code, attempts):
    erp = Erp(monkeypatch, response)
    assert erp.failure() == code
    assert len(erp.requests) == attempts


@pytest.mark.parametrize("body", [
    page(warehouse_code="WH-2"), page(extra=1), page([item(on_hand=2.0)]), page([item(on_hand="-1.000")]),
    page([item(on_hand="1e9")]), page([item(sku="a b")]), page([item(sku="SKU-1\n")]), page([item("B"), item("A")]),
    page([item("A"), item("A")]), page(cursor="OTHER"), page([], cursor="A"), page(as_of="now"), page([item(row_version="1")]), [],
])
def test_contract_violations_are_rejected(monkeypatch, body):
    assert Erp(monkeypatch, body).failure() == "ERP_CONTRACT_VIOLATION"


def test_unrequested_sku_is_rejected(monkeypatch):
    assert Erp(monkeypatch, page([item("B")])).failure(skus=["A"]) == "ERP_CONTRACT_VIOLATION"


def test_pages_share_as_of_and_cannot_move_backwards(monkeypatch):
    erp = Erp(monkeypatch, page([item("A"), item("B")], "B"), page([item("C")]))
    assert [row.sku for row in erp.fetch()] == ["A", "B", "C"]
    assert dict(erp.requests[1].url.params)["cursor"] == "B" and dict(erp.requests[1].url.params)["as_of"] == AS_OF
    assert Erp(monkeypatch, page([item("A"), item("B")], "B"), page([item("B")])).failure() == "ERP_CONTRACT_VIOLATION"
    assert Erp(monkeypatch, page([item("A")], "A"), page([item("B")], as_of="2026-12-24T10:00:01.000Z")).failure() \
        == "ERP_CONTRACT_VIOLATION"


def test_row_limit_is_shared_by_all_warehouses_of_a_run(monkeypatch):
    rows = [item(f"S{n:04d}") for n in range(200)]
    erp = Erp(monkeypatch, page(rows))
    erp.fetch(); erp.fetch()
    assert erp.failure() == "RESULT_TOO_LARGE"


def test_oversized_and_slow_responses_are_stopped(monkeypatch):
    huge = Erp(monkeypatch, lambda _: httpx.Response(200, content=b" " * (erp_tools.MAX_RESPONSE_BYTES + 1)))
    assert huge.failure() == "ERP_CONTRACT_VIOLATION"

    class Drip(httpx.AsyncByteStream):
        """每次都在讀取逾時前送出一點資料；只有總時限能停止。"""
        async def __aiter__(self):
            while True:
                await asyncio.sleep(0.02)
                yield b" "
    monkeypatch.setattr(erp_tools, "ATTEMPT_TIMEOUT_SECONDS", 0.2)
    slow = Erp(monkeypatch, lambda _: httpx.Response(200, stream=Drip()))
    started = time.monotonic()
    assert slow.failure() == "ERP_UNAVAILABLE"
    assert time.monotonic() - started < 2


def test_run_deadline_stops_retries(monkeypatch):
    erp = Erp(monkeypatch, page(), deadline=-1)
    assert erp.failure() == "RUN_TIMEOUT" and erp.requests == []


def test_long_warehouse_code_is_never_sent(monkeypatch):
    erp = Erp(monkeypatch, page())
    with pytest.raises(RunFailed) as caught:
        erp.client.fetch("inventory.get_snapshot", "W" * 51)
    assert caught.value.code == "ERP_WAREHOUSE_UNAVAILABLE" and erp.requests == []


def test_logs_contain_no_business_data_or_token(monkeypatch, caplog):
    # 同一行程中較早的測試若執行 Alembic，其 fileConfig 會停用既有的記錄器。
    monkeypatch.setattr(logging.getLogger("src.erp_tools"), "disabled", False)
    caplog.set_level(logging.INFO, logger="src.erp_tools")
    erp = Erp(monkeypatch, page([item("SECRET-1", name="機密品名")]))
    erp.fetch()
    text = "\n".join(r.getMessage() for r in caplog.records if r.name == "src.erp_tools")
    assert "inventory.get_snapshot" in text
    for secret in ("SECRET-1", "機密品名", "WH-1", KEY, erp.requests[0].headers["Authorization"][7:]):
        assert secret not in text


@pytest.mark.parametrize("url,key", [
    ("", KEY), ("ftp://erp", KEY), ("http://u:p@erp", KEY), ("http://erp/path", KEY), ("http://erp?x=1", KEY), ("http://[", KEY),
    ("http://erp", "short"), ("http://erp", "change-" + KEY),
])
def test_unsafe_configuration_is_rejected_without_echoing_values(url, key):
    with pytest.raises(ValueError) as caught:
        load_erp_config({"ERP_BASE_URL": url, "ERP_SERVICE_SIGNING_KEY": key})
    assert KEY not in str(caught.value)
    assert KEY not in repr(ErpConfig("http://erp", KEY))


def test_models_match_the_committed_erp_openapi():
    contract = json.loads((Path(__file__).resolve().parents[3] / "docs/api/erp-openapi.json").read_text(encoding="utf-8"))
    schemas = contract["components"]["schemas"]

    def resolve(schema):
        for option in [schema, *schema.get("oneOf", []), *schema.get("anyOf", [])]:
            if "$ref" in option:
                return schemas[option["$ref"].rsplit("/", 1)[1]]
        return schema
    internal = {path for path in contract["paths"] if path.startswith("/internal")}
    assert internal == {spec.path for spec in TOOLS.values()}
    for spec in TOOLS.values():
        operation = contract["paths"][spec.path]["get"]
        assert operation["operationId"] == spec.name
        assert ("period_days" in {p["name"] for p in operation["parameters"]}) == spec.uses_period
        body = resolve(operation["responses"]["200"]["content"]["application/json"]["schema"])
        assert set(body["properties"]) == set(spec.page.model_fields)
        row = resolve(body["properties"]["items"]["items"])
        model = spec.page.model_fields["items"].annotation.__args__[0]
        assert set(row["properties"]) == set(model.model_fields)
        if "policy" in row["properties"]:
            assert set(resolve(row["properties"]["policy"])["properties"]) == set(erp_tools.PolicyItem.model_fields)


@pytest.mark.skipif(os.getenv("RUN_M3_POSTGRES_TESTS") != "1", reason="需要真實 Demo ERP；請用 run_m3_isolated.py 執行")
def test_real_erp_accepts_worker_calls_and_rejects_other_warehouse():
    config = load_erp_config(os.environ)
    client = ErpClient(config, uuid4(), uuid4(), lambda: ["WH-001", "WH-404"], time.monotonic() + 60)
    assert len(client.fetch("inventory.get_snapshot", "WH-001")) == 7
    assert client.fetch("sales.get_summary", "WH-001", period_days=30, skus=["SKU-10001"])[0].quantity == Decimal("300.000")
    assert client.fetch("purchase.get_open_orders", "WH-001", skus=["SKU-10002"])[0].open_quantity == Decimal("20.000")
    assert client.fetch("replenishment.get_inputs", "WH-001", period_days=30, skus=["SKU-10002"])[0].policy.moq == Decimal("50.000")
    with pytest.raises(RunFailed) as caught:
        client.fetch("inventory.get_snapshot", "WH-404")
    assert caught.value.code == "ERP_WAREHOUSE_UNAVAILABLE"
