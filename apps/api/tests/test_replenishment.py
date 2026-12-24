"""補貨計算的核算基準（M3-DESIGN §3；驗收 M3-A1、ERP-T03～T05）。"""

from dataclasses import replace
from decimal import Decimal as D

import pytest

from src.replenishment import (
    PolicyInput, StockInput, evaluate, inventory_position, round_order_quantity,
)

POLICY = PolicyInput(lead_time_days=7, safety_stock=D(30), target_stock=D(160), moq=D(50), pack_size=D(12))
ENOUGH = StockInput(on_hand=D(120), reserved=D(35), backordered=D(0), open_incoming=D(40), sold_quantity=D(300))
SHORT = StockInput(on_hand=D(60), reserved=D(10), backordered=D(5), open_incoming=D(20), sold_quantity=D(300))


def test_stock_above_reorder_point_needs_no_replenishment():
    result = evaluate(ENOUGH, POLICY, 30)
    assert (result.inventory_position, result.reorder_point) == (D(125), D(100))
    assert (result.decision, result.suggested_quantity) == ("no_action", D(0))


def test_shortage_is_rounded_up_to_pack_size():
    result = evaluate(SHORT, POLICY, 30)
    assert (result.inventory_position, result.reorder_point) == (D(65), D(100))
    assert (result.decision, result.raw_quantity, result.suggested_quantity) == ("replenish", D(95), D(96))


def test_zero_sales_does_not_invent_demand():
    result = evaluate(replace(ENOUGH, sold_quantity=D(0)), POLICY, 30)
    assert (result.average_daily_sales, result.reorder_point, result.decision) == (D(0), D(30), "no_action")


def test_position_equal_to_reorder_point_triggers_replenishment():
    result = evaluate(replace(ENOUGH, on_hand=D(95)), POLICY, 30)
    assert result.inventory_position == result.reorder_point == D(100)
    assert (result.decision, result.suggested_quantity) == ("replenish", D(60))


@pytest.mark.parametrize(("on_hand", "decision"), [("40.333", "replenish"), ("40.334", "no_action")])
def test_boundary_is_compared_before_rounding_average_sales(on_hand, decision):
    # 銷量 31、期間 30、交期 10：ROP = 30 + 310/30 = 40.3333…，不可先把日均銷量四捨五入。
    stock = StockInput(D(on_hand), D(0), D(0), D(0), D(31))
    assert evaluate(stock, replace(POLICY, lead_time_days=10), 30).decision == decision


def test_repeating_fraction_exactly_at_boundary_still_triggers():
    # 銷量 10、期間 30、交期 3：ROP 恰為 31；先除後乘的 0.333…×3 會得到 30.999… 而漏判。
    stock = StockInput(D(31), D(0), D(0), D(0), D(10))
    assert evaluate(stock, replace(POLICY, lead_time_days=3), 30).decision == "replenish"


def test_open_incoming_is_counted_once():
    assert inventory_position(replace(SHORT, open_incoming=D(21))) - inventory_position(SHORT) == D(1)


@pytest.mark.parametrize(("quantity", "moq", "pack", "expected"), [
    ("95", "50", "12", "96"), ("10", "50", "12", "60"), ("96", "50", "12", "96"),
    ("1.2", "0", "0.5", "1.5"), ("7", "0", "1", "7"), ("0", "50", "12", "0"),
])
def test_moq_is_applied_before_pack_rounding(quantity, moq, pack, expected):
    assert round_order_quantity(D(quantity), D(moq), D(pack)) == D(expected)


def test_missing_policy_is_reported_instead_of_guessed():
    result = evaluate(SHORT, None, 30)
    assert (result.decision, result.suggested_quantity, result.reorder_point) == ("insufficient_data", None, None)


def test_target_not_above_position_is_reported_as_inconsistent():
    result = evaluate(SHORT, replace(POLICY, target_stock=D(65)), 30)
    assert (result.decision, result.suggested_quantity) == ("policy_inconsistent", None)


def test_unavailable_stock_warns_that_sales_may_be_understated():
    assert "sales_may_be_understated" in evaluate(replace(SHORT, reserved=D(60)), POLICY, 30).warnings
    assert evaluate(SHORT, POLICY, 30).warnings == ()


@pytest.mark.parametrize("changes", [
    {"on_hand": D(-1)}, {"reserved": D(61)}, {"open_incoming": D("NaN")}, {"sold_quantity": 1.5},
])
def test_invalid_stock_is_rejected(changes):
    with pytest.raises(ValueError):
        evaluate(replace(SHORT, **changes), POLICY, 30)


@pytest.mark.parametrize("changes", [{"pack_size": D(0)}, {"moq": D(-1)}, {"lead_time_days": -1}])
def test_invalid_policy_is_rejected(changes):
    with pytest.raises(ValueError):
        evaluate(SHORT, replace(POLICY, **changes), 30)


@pytest.mark.parametrize("days", [6, 91, 30.0, True])
def test_period_outside_contract_is_rejected(days):
    with pytest.raises(ValueError):
        evaluate(SHORT, POLICY, days)
