"""ERP 唯讀工具：白名單、短效權杖、授權重查、重試與回應驗證（M3-PLAN §3）。

不變條件：
- 只能呼叫 `TOOLS` 內登錄的工具；路徑與參數由程式決定，模型無法影響。
- 每次嘗試與每一頁都重新查詢授權並簽發新權杖，撤權後不會再有請求送出。
- ERP 回應同樣視為不可信：結構、倉庫、商品範圍與分頁順序全部驗證。
- 日誌只含工具、狀態、次數、列數與耗時，不含倉庫、商品或回應內容。
"""

import asyncio
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from decimal import Decimal
import logging
import re
import time
from types import MappingProxyType
from typing import Annotated, Any, Generic, TypeVar
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import httpx
import jwt
from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, StringConstraints, ValidationError

from .agent_errors import RunFailed

logger = logging.getLogger("src.erp_tools")

ATTEMPT_TIMEOUT_SECONDS = 5.0
RETRY_DELAYS_SECONDS = (0.2, 0.5)
MAX_RESPONSE_BYTES = 1024 * 1024
MAX_ROWS_PER_RUN = 500
PAGE_SIZE = 200
MAX_SKUS = 50
MAX_ERP_WAREHOUSE_LENGTH = 50
TOKEN_LIFETIME_SECONDS = 60
SKU_PATTERN = r"[A-Za-z0-9][A-Za-z0-9._-]{0,79}"
_QUANTITY = re.compile(r"[0-9]{1,18}\.[0-9]{3}")
_AS_OF = r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{3}Z$"


def _quantity(value: object) -> Decimal:
    if not isinstance(value, str) or not _QUANTITY.fullmatch(value):
        raise ValueError("數量必須是三位小數字串")
    return Decimal(value)


Quantity = Annotated[Decimal, BeforeValidator(_quantity)]
Name = Annotated[str, StringConstraints(min_length=1, max_length=500)]


class _Item(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    sku: Annotated[str, StringConstraints(pattern=f"^{SKU_PATTERN}$")]
    name: Name
    unit: Annotated[str, StringConstraints(min_length=1, max_length=20)]


class SnapshotItem(_Item):
    on_hand: Quantity
    reserved: Quantity
    backordered: Quantity
    available: Quantity
    row_version: int


class SalesItem(_Item):
    quantity: Quantity


class OpenOrderItem(_Item):
    open_quantity: Quantity
    order_count: Annotated[int, Field(ge=1)]


class PolicyItem(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    supplier_name: Name
    lead_time_days: Annotated[int, Field(ge=0, le=365)]
    safety_stock: Quantity
    target_stock: Quantity
    moq: Quantity
    pack_size: Annotated[Quantity, Field(gt=0)]


class ReplenishmentItem(_Item):
    on_hand: Quantity
    reserved: Quantity
    backordered: Quantity
    open_incoming: Quantity
    sold_quantity: Quantity
    row_version: int
    policy: PolicyItem | None


ItemT = TypeVar("ItemT", bound=_Item)


class _Page(BaseModel, Generic[ItemT]):
    model_config = ConfigDict(extra="forbid", strict=True)

    as_of: Annotated[str, StringConstraints(pattern=_AS_OF)]
    warehouse_code: str
    items: Annotated[list[ItemT], Field(max_length=PAGE_SIZE)]
    next_cursor: str | None


@dataclass(frozen=True)
class ToolSpec:
    """單一唯讀工具的固定定義。"""

    name: str
    path: str
    page: type[_Page]
    uses_period: bool


TOOLS: Mapping[str, ToolSpec] = MappingProxyType({spec.name: spec for spec in (
    ToolSpec("inventory.get_snapshot", "/internal/inventory/snapshot", _Page[SnapshotItem], False),
    ToolSpec("sales.get_summary", "/internal/sales/summary", _Page[SalesItem], True),
    ToolSpec("purchase.get_open_orders", "/internal/purchases/open", _Page[OpenOrderItem], False),
    ToolSpec("replenishment.get_inputs", "/internal/replenishment/inputs", _Page[ReplenishmentItem], True),
)})


class UnknownTool(LookupError):
    """工具未登錄；代表程式錯誤，不得改為動態呼叫。"""


@dataclass(frozen=True)
class ErpConfig:
    """已驗證的 ERP 位址與簽章密鑰；只由 Worker 建立，API 行程不載入。"""

    base_url: str
    signing_key: str

    def __repr__(self) -> str:
        return "ErpConfig(<已隱藏>)"


def load_erp_config(environment: Mapping[str, str]) -> ErpConfig:
    """只讀取明確傳入的環境變數；設定不安全時拋出 ValueError，訊息不含設定值。"""
    url, key = environment.get("ERP_BASE_URL", "").strip(), environment.get("ERP_SERVICE_SIGNING_KEY", "")
    try:
        parts = urlsplit(url)
        valid = (parts.scheme in ("http", "https") and bool(parts.hostname) and parts.port != 0
                 and parts.username is None and parts.password is None
                 and parts.path in ("", "/") and not parts.query and not parts.fragment)
    except ValueError:
        valid = False
    if not valid:
        raise ValueError("ERP_BASE_URL 無效")
    if key.lower().startswith("change-") or len(key.encode("utf-8")) < 32:
        raise ValueError("ERP_SERVICE_SIGNING_KEY 無效")
    return ErpConfig(url.rstrip("/"), key)


class _Retryable(Exception):
    pass


class ErpClient:
    """單次執行專用的 ERP 用戶端；列數上限與資料時間在同一次執行的所有查詢間共用。

    `authorize` 每次呼叫都重新查詢資料庫並回傳目前有效的倉庫；失去授權時由它拋出例外。
    `deadline` 為整次執行的單調時鐘期限。
    """

    def __init__(self, config: ErpConfig, tenant_id: UUID, run_id: UUID, authorize: Callable[[], list[str]],
                 deadline: float, *, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._config, self._tenant_id, self._run_id = config, tenant_id, run_id
        self._authorize, self._deadline, self._transport = authorize, deadline, transport
        self._rows = 0
        self.as_of: str | None = None

    def fetch(self, tool: str, warehouse: str, *, skus: list[str] | None = None,
              period_days: int | None = None) -> list[Any]:
        """讀取單一倉庫的所有分頁；失敗一律以 RunFailed 回報固定錯誤碼。"""
        spec = TOOLS.get(tool)
        if spec is None:
            raise UnknownTool(tool)
        if spec.uses_period != (period_days is not None) or len(skus or ()) > MAX_SKUS:
            raise ValueError("工具參數不符")
        if len(warehouse) > MAX_ERP_WAREHOUSE_LENGTH:
            raise RunFailed("ERP_WAREHOUSE_UNAVAILABLE", warehouse)

        items: list[Any] = []
        cursor: str | None = None
        while True:
            params: list[tuple[str, str]] = [("warehouse_code", warehouse), ("limit", str(PAGE_SIZE))]
            params += [("sku", sku) for sku in skus or ()]
            if period_days is not None:
                params.append(("period_days", str(period_days)))
            if self.as_of is not None:
                params.append(("as_of", self.as_of))
            if cursor is not None:
                params.append(("cursor", cursor))
            page = self._request(spec, warehouse, params)
            codes = [item.sku for item in page.items]
            # 逐項核對：回應不得換成其他倉庫、夾帶未要求的商品，或以重複、倒退的分頁造成重複計算。
            if (page.warehouse_code != warehouse or (self.as_of is not None and page.as_of != self.as_of)
                    or any(a >= b for a, b in zip(([cursor] if cursor else []) + codes, codes[0 if cursor else 1:]))
                    or (skus and not set(codes) <= set(skus))
                    or (page.next_cursor is not None and (not codes or page.next_cursor != codes[-1]))):
                raise RunFailed("ERP_CONTRACT_VIOLATION", warehouse)
            self.as_of = page.as_of
            self._rows += len(codes)
            if self._rows > MAX_ROWS_PER_RUN:
                raise RunFailed("RESULT_TOO_LARGE")
            items += page.items
            cursor = page.next_cursor
            if cursor is None:
                return items

    def _request(self, spec: ToolSpec, warehouse: str, params: list[tuple[str, str]]) -> _Page:
        started, attempts, status, rows = time.monotonic(), 0, "error", 0
        try:
            for delay in (0.0, *RETRY_DELAYS_SECONDS):
                if delay:
                    time.sleep(min(delay, max(0.0, self._deadline - time.monotonic())))
                if warehouse not in self._authorize():
                    raise RunFailed("AUTHORIZATION_REVOKED")
                remaining = self._deadline - time.monotonic()
                if remaining <= 0:
                    raise RunFailed("RUN_TIMEOUT")
                attempts += 1
                try:
                    code, body = asyncio.run(self._send(spec, warehouse, params, min(ATTEMPT_TIMEOUT_SECONDS, remaining)))
                except _Retryable:
                    status = "unavailable"
                    continue
                status = str(code)
                if code == 503:
                    continue
                if code == 403:
                    raise RunFailed("ERP_WAREHOUSE_UNAVAILABLE", warehouse)
                if code == 401:
                    raise RunFailed("ERP_AUTH_FAILED")
                if code != 200:
                    raise RunFailed("ERP_CONTRACT_VIOLATION", warehouse)
                try:
                    page = spec.page.model_validate_json(body)
                except ValidationError:
                    # 驗證錯誤含回應內容，切斷例外鏈避免進入日誌。
                    raise RunFailed("ERP_CONTRACT_VIOLATION", warehouse) from None
                rows = len(page.items)
                return page
            raise RunFailed("ERP_UNAVAILABLE")
        finally:
            logger.info("erp_tool run=%s tool=%s status=%s attempts=%d rows=%d ms=%d", self._run_id, spec.name,
                        status, attempts, rows, int((time.monotonic() - started) * 1000))

    async def _send(self, spec: ToolSpec, warehouse: str, params: list[tuple[str, str]],
                    timeout: float) -> tuple[int, bytes]:
        """單次嘗試；`asyncio.timeout` 以單調時鐘限制連線、等待與讀取的總時間。"""
        headers = {"Authorization": f"Bearer {self._token(spec.name, warehouse)}", "Accept": "application/json"}
        try:
            async with asyncio.timeout(timeout), httpx.AsyncClient(
                    transport=self._transport, follow_redirects=False, trust_env=False, timeout=timeout) as client:
                async with client.stream("GET", self._config.base_url + spec.path, params=params, headers=headers) as response:
                    body = bytearray()
                    async for part in response.aiter_bytes():
                        body += part
                        if len(body) > MAX_RESPONSE_BYTES:
                            raise RunFailed("ERP_CONTRACT_VIOLATION", warehouse)
                    return response.status_code, bytes(body)
        except (TimeoutError, httpx.TransportError):
            raise _Retryable from None
        except httpx.HTTPError:
            raise RunFailed("ERP_CONTRACT_VIOLATION", warehouse) from None

    def _token(self, tool: str, warehouse: str) -> str:
        now = int(time.time())
        return jwt.encode({
            "iss": "agent-worker", "aud": "demo-erp", "iat": now, "exp": now + TOKEN_LIFETIME_SECONDS,
            "jti": str(uuid4()), "tenant_id": str(self._tenant_id), "run_id": str(self._run_id),
            "tool": tool, "warehouse": warehouse,
        }, self._config.signing_key, algorithm="HS256", headers={"typ": "erp-service+jwt"})
