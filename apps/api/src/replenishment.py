"""補貨計算（純函式）：數量全部由程式決定，模型不參與（M3-DESIGN §3）。

本模組不存取資料庫、網路或時鐘；相同輸入必得相同結果。數量一律使用 `Decimal`。
"""

from dataclasses import dataclass, fields
from decimal import ROUND_CEILING, Context, Decimal, localcontext
from typing import Literal

Decision = Literal["replenish", "no_action", "insufficient_data", "policy_inconsistent"]
MIN_PERIOD_DAYS, MAX_PERIOD_DAYS = 7, 90
_ZERO = Decimal(0)


@dataclass(frozen=True)
class StockInput:
    """單一倉庫與商品在同一資料快照的數量。

    `on_hand` 已含 `reserved`；`backordered` 是還沒有庫存可分配的需求，與 `reserved` 不重疊。
    """

    on_hand: Decimal
    reserved: Decimal
    backordered: Decimal
    open_incoming: Decimal
    sold_quantity: Decimal


@dataclass(frozen=True)
class PolicyInput:
    """ERP 補貨設定與供應商交期。"""

    lead_time_days: int
    safety_stock: Decimal
    target_stock: Decimal
    moq: Decimal
    pack_size: Decimal


@dataclass(frozen=True)
class ReplenishmentResult:
    """補貨結果；資料不足或設定矛盾時 `suggested_quantity` 為 None，不以 0 代替。"""

    decision: Decision
    inventory_position: Decimal
    average_daily_sales: Decimal
    reorder_point: Decimal | None
    raw_quantity: Decimal | None
    suggested_quantity: Decimal | None
    warnings: tuple[str, ...]


def _require_quantities(value: object, names: tuple[str, ...]) -> None:
    for name in names:
        quantity = getattr(value, name)
        if not isinstance(quantity, Decimal) or not quantity.is_finite() or quantity < 0:
            raise ValueError(f"{name} 必須是非負的有限 Decimal")


def inventory_position(stock: StockInput) -> Decimal:
    """回傳庫存部位。reserved 與 backordered 依定義不重疊，因此各扣一次。"""
    return stock.on_hand + stock.open_incoming - stock.reserved - stock.backordered


def round_order_quantity(quantity: Decimal, moq: Decimal, pack_size: Decimal) -> Decimal:
    """先滿足最低訂購量，再向上進位到包裝倍數；不需訂購時維持 0，不套用最低訂購量。"""
    if quantity <= 0:
        return _ZERO
    packs = (max(quantity, moq) / pack_size).to_integral_value(rounding=ROUND_CEILING)
    return packs * pack_size


def evaluate(stock: StockInput, policy: PolicyInput | None, period_days: int) -> ReplenishmentResult:
    """計算單一商品的補貨決策；輸入違反 ERP 契約時拋出 ValueError。"""
    if type(period_days) is not int or not MIN_PERIOD_DAYS <= period_days <= MAX_PERIOD_DAYS:
        raise ValueError("period_days 超出範圍")
    _require_quantities(stock, tuple(field.name for field in fields(stock)))
    if stock.reserved > stock.on_hand:
        raise ValueError("reserved 不得大於 on_hand")

    # 固定精度，避免呼叫端的 Decimal 環境設定影響結果。
    with localcontext(Context(prec=50)):
        position = inventory_position(stock)
        average = stock.sold_quantity / period_days
        warnings = ("sales_may_be_understated",) if stock.on_hand <= stock.reserved else ()
        if policy is None:
            return ReplenishmentResult("insufficient_data", position, average, None, None, None, warnings)

        _require_quantities(policy, ("safety_stock", "target_stock", "moq", "pack_size"))
        if type(policy.lead_time_days) is not int or policy.lead_time_days < 0 or policy.pack_size == 0:
            raise ValueError("補貨設定不符規定")
        # 先乘後除：先除會把循環小數截斷，使恰好等於補貨點的庫存漏判。
        reorder_point = stock.sold_quantity * policy.lead_time_days / period_days + policy.safety_stock
        if position > reorder_point:
            return ReplenishmentResult("no_action", position, average, reorder_point, _ZERO, _ZERO, warnings)
        raw = policy.target_stock - position
        if raw <= 0:
            return ReplenishmentResult("policy_inconsistent", position, average, reorder_point, None, None, warnings)
        return ReplenishmentResult("replenish", position, average, reorder_point, raw,
                                   round_order_quantity(raw, policy.moq, policy.pack_size), warnings)
