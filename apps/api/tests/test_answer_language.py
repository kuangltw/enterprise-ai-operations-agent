"""回答語言判斷。"""

import pytest

from src.answer_language import is_traditional_chinese


@pytest.mark.parametrize("text", [
    "退貨須於 7 天內完成驗收。", "SKU-10001 的 MOQ 為 50。", "42", "SKU-10001", "請先登入 ERP 後台，再按 Submit。",
    "里長與皇后都在台北。", "庫存部位低於補貨點，建議採購 96 件。",
])
def test_accepts_traditional_chinese(text):
    assert is_traditional_chinese(text)


@pytest.mark.parametrize("text", [
    "Returns must be inspected within seven days.", "退货须于七天内完成验收。", "返品は七日以内に検査してください。",
    "반품은 7일 이내", "庫存 is lower than the reorder point now",
])
def test_rejects_other_languages(text):
    assert not is_traditional_chinese(text)
