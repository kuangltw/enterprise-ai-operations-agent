"""把 ERP 資料轉成結果表格、摘要重點與固定範本；全部由確定性程式計算。"""

from collections.abc import Callable
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Context, Decimal, localcontext
from typing import Any

from .agent_errors import RunFailed
from .agent_language import DECISION_LABELS, Fact, Facts
from .replenishment import PolicyInput, StockInput, evaluate

_DECISION_ORDER = {name: index for index, name in enumerate(("replenish", "policy_inconsistent", "insufficient_data", "no_action"))}


@dataclass(frozen=True)
class Analysis:
    items: list[dict[str, Any]]
    facts: Facts
    template: str


def _text(value: Decimal | None) -> str | None:
    """只在輸出時取到小數第 3 位；比較與計算都使用未取捨的值。"""
    if value is None:
        return None
    with localcontext(Context(prec=50)):
        return format(value.quantize(Decimal("0.001"), rounding=ROUND_HALF_UP), "f")


def _build(items: list[dict[str, Any]], warehouses: list[str], period_days: int,
           counters: dict[str, Callable[[dict[str, Any]], bool]], columns: dict[str, str], template: str) -> Analysis:
    def totals(rows: list[dict[str, Any]]) -> dict[str, int]:
        return {name: sum(1 for row in rows if test(row)) for name, test in counters.items()}
    facts = Facts(
        period_days, totals(items),
        {code: totals([row for row in items if row["warehouse_code"] == code]) for code in warehouses},
        [Fact(row["warehouse_code"], row["sku"],
              {label: Decimal(row[key]) for key, label in columns.items() if row.get(key) is not None}, row.get("decision"))
         for row in items])
    return Analysis(items, facts, template.format(period=period_days, **facts.totals) if items else "查詢範圍內沒有符合的資料。")


def analyze(intent: str, rows: dict[str, list[Any]], period_days: int) -> Analysis:
    """`rows` 為各倉庫的 ERP 資料。數字違反補貨計算的前置條件時視為 ERP 契約錯誤。"""
    pairs = [(warehouse, row) for warehouse, values in rows.items() for row in values]
    warehouses = list(rows)
    if intent == "stock_status":
        items = [{"warehouse_code": warehouse, "sku": row.sku, "name": row.name, "unit": row.unit,
                  "on_hand": _text(row.on_hand), "reserved": _text(row.reserved), "backordered": _text(row.backordered),
                  "available": _text(row.available), "row_version": row.row_version} for warehouse, row in pairs]
        return _build(items, warehouses, period_days,
                      {"商品數": lambda _: True, "沒有可用庫存": lambda row: Decimal(row["available"]) <= 0},
                      {"on_hand": "現有庫存", "reserved": "已保留", "backordered": "欠交", "available": "可用庫存"},
                      "共查到 {商品數} 項商品，其中 {沒有可用庫存} 項目前沒有可用庫存。")
    if intent == "sales_summary":
        items = [{"warehouse_code": warehouse, "sku": row.sku, "name": row.name, "unit": row.unit, "quantity": _text(row.quantity),
                  "average_daily_sales": _text(row.quantity / period_days)} for warehouse, row in pairs]
        items.sort(key=lambda row: (-Decimal(row["quantity"]), row["warehouse_code"], row["sku"]))
        return _build(items, warehouses, period_days, {"有出貨的商品數": lambda _: True},
                      {"quantity": "銷售量", "average_daily_sales": "平均每日銷量"},
                      "過去 {period} 天共有 {有出貨的商品數} 項商品有出貨紀錄。")
    if intent == "open_orders":
        items = [{"warehouse_code": warehouse, "sku": row.sku, "name": row.name, "unit": row.unit,
                  "open_quantity": _text(row.open_quantity), "order_count": row.order_count} for warehouse, row in pairs]
        return _build(items, warehouses, period_days, {"有未到貨採購的商品數": lambda _: True},
                      {"open_quantity": "未到貨數量", "order_count": "採購單數"},
                      "共有 {有未到貨採購的商品數} 項商品有未到貨的採購。")
    if intent != "replenishment":
        raise ValueError(intent)

    items = []
    for warehouse, row in pairs:
        policy = row.policy and PolicyInput(row.policy.lead_time_days, row.policy.safety_stock, row.policy.target_stock,
                                            row.policy.moq, row.policy.pack_size)
        try:
            result = evaluate(StockInput(row.on_hand, row.reserved, row.backordered, row.open_incoming, row.sold_quantity),
                              policy, period_days)
        except ValueError:
            raise RunFailed("ERP_CONTRACT_VIOLATION", warehouse) from None
        items.append({
            "warehouse_code": warehouse, "sku": row.sku, "name": row.name, "unit": row.unit, "decision": result.decision,
            "inventory_position": _text(result.inventory_position), "average_daily_sales": _text(result.average_daily_sales),
            "reorder_point": _text(result.reorder_point), "raw_quantity": _text(result.raw_quantity),
            "suggested_quantity": _text(result.suggested_quantity), "warnings": list(result.warnings),
            "on_hand": _text(row.on_hand), "reserved": _text(row.reserved), "backordered": _text(row.backordered),
            "open_incoming": _text(row.open_incoming), "sold_quantity": _text(row.sold_quantity), "row_version": row.row_version,
            **({"supplier_name": row.policy.supplier_name, "lead_time_days": row.policy.lead_time_days,
                "safety_stock": _text(row.policy.safety_stock), "target_stock": _text(row.policy.target_stock),
                "moq": _text(row.policy.moq), "pack_size": _text(row.policy.pack_size)} if row.policy else {}),
        })
    items.sort(key=lambda row: (_DECISION_ORDER[row["decision"]], row["warehouse_code"], row["sku"]))
    counters: dict[str, Callable[[dict[str, Any]], bool]] = {"商品數": lambda _: True}
    for decision, label in DECISION_LABELS.items():
        counters[label] = lambda row, decision=decision: row["decision"] == decision
    return _build(items, warehouses, period_days, counters,
                  {"inventory_position": "庫存部位", "reorder_point": "補貨點", "suggested_quantity": "建議補貨量"},
                  "共分析 {商品數} 項商品：{需要補貨} 項需要補貨、{不需補貨} 項不需補貨、{資料不足} 項資料不足、"
                  "{補貨設定需檢查} 項補貨設定需檢查。")
