"""以真實 Ollama 量測摘要通過核對的比例。

「採用」由受測的核對程式判定，內容是否正確須另由人逐筆比對輸出中的 raw 與 facts。
沒有通過的摘要一律改用範本，因此比例低不影響正確性，只代表 AI 摘要沒有發揮作用。規格未訂門檻，本腳本只記錄數字與原文。

用法：OLLAMA_* 與 DATABASE_URL 設定後執行 ``python scripts/testing/run_m3_explain_eval.py --out <檔案>``
"""

import argparse
import hashlib
import json
from pathlib import Path
import sys
import time

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "apps" / "api"))


def scenarios():
    """四種查詢 × 單一倉庫、兩個倉庫、較多商品；數值全部是合成資料。"""
    from src.erp_tools import OpenOrderItem, ReplenishmentItem, SalesItem, SnapshotItem

    def row(kind, number, shift):
        base = {"sku": f"SKU-{10000 + number}", "name": "合成商品", "unit": "PCS"}
        if kind == "stock_status":
            on_hand, reserved = 40 * number + shift, 40 * number if number % 3 == 0 else 5
            available = on_hand - reserved - (shift if number % 3 == 0 else 0)
            return SnapshotItem.model_validate({**base, "on_hand": f"{on_hand}.000", "reserved": f"{reserved}.000", "backordered": "0.000",
                                                "available": f"{available}.000", "row_version": 1})
        if kind == "sales_summary":
            return SalesItem.model_validate({**base, "quantity": f"{70 * number + shift}.000"})
        if kind == "open_orders":
            return OpenOrderItem.model_validate({**base, "open_quantity": f"{25 * number + shift}.000", "order_count": 1 + number % 3})
        policy = None if number % 5 == 0 else {
            "supplier_name": "合成供應商", "lead_time_days": 7, "safety_stock": "30.000", "target_stock": "160.000", "moq": "50.000", "pack_size": "12.000"}
        return ReplenishmentItem.model_validate({**base, "on_hand": f"{30 * number + shift}.000", "reserved": "10.000", "backordered": "5.000",
                                                 "open_incoming": "20.000", "sold_quantity": "300.000", "row_version": 1, "policy": policy})

    for kind in ("stock_status", "sales_summary", "open_orders", "replenishment"):
        for warehouses, count, shift in ((1, 1, 0), (1, 4, 3), (1, 9, 7), (2, 3, 1), (2, 6, 11), (3, 2, 5)):
            yield kind, 30, {f"WH-00{w + 1}": [row(kind, n, shift + 9 * w) for n in range(1, count + 1)] for w in range(warehouses)}


    # 補貨的邊界：全部不需補貨、庫存部位剛好等於補貨點、設定矛盾、沒有銷售。
    policy = {"supplier_name": "合成供應商", "lead_time_days": 7, "safety_stock": "30.000", "target_stock": "160.000", "moq": "50.000", "pack_size": "12.000"}
    for on_hand, sold, changes in (("900.000", "300.000", {}), ("95.000", "300.000", {}), ("60.000", "300.000", {"target_stock": "50.000"}), ("15.000", "0.000", {})):
        yield "replenishment", 30, {"WH-001": [ReplenishmentItem.model_validate({
            "sku": "SKU-20001", "name": "合成商品", "unit": "PCS", "on_hand": on_hand, "reserved": "10.000", "backordered": "5.000",
            "open_incoming": "20.000", "sold_quantity": sold, "row_version": 1, "policy": {**policy, **changes}})]}


def main() -> int:
    import src.agent_language as language
    from src.agent_analysis import analyze
    from src.ollama_adapter import OllamaChatClient, load_ollama_config

    parser = argparse.ArgumentParser()
    parser.add_argument("--out", type=Path, required=True)
    arguments = parser.parse_args()
    config = load_ollama_config()

    class Recorder(OllamaChatClient):
        raw = None

        def chat(self, **options):
            result = super().chat(**options)
            self.raw = result.content
            return result

    client, records = Recorder(config), []
    for kind, days, rows in scenarios():
        client.raw = None
        started = time.monotonic()
        text = language.explain(client, analyze(kind, rows, days).facts, started + 60)
        records.append({"intent": kind, "warehouses": len(rows), "accepted": text is not None, "raw": client.raw,
                        "facts": {"totals": analyze(kind, rows, days).facts.totals, "items": [
                            [f.warehouse, f.sku, f.decision, {k: str(v) for k, v in f.values.items()}] for f in analyze(kind, rows, days).facts.items]},
                        "seconds": round(time.monotonic() - started, 2)})
    summary = {"total": len(records), "accepted": sum(r["accepted"] for r in records),
               "by_intent": {kind: sum(r["accepted"] for r in records if r["intent"] == kind) for kind in dict.fromkeys(r["intent"] for r in records)},
               "no_reply": sum(r["raw"] is None for r in records), "max_seconds": max(r["seconds"] for r in records),
               "model": config.model, "model_digest": config.model_digest,
               "checker_sha256": hashlib.sha256(Path(language.__file__).read_bytes()).hexdigest(),
               "prompt_sha256": hashlib.sha256((language._EXPLAIN_PROMPT + json.dumps(language._EXPLAIN_PATTERNS, ensure_ascii=False)).encode()).hexdigest()}
    arguments.out.parent.mkdir(parents=True, exist_ok=True)
    arguments.out.write_text(json.dumps({"summary": summary, "records": records}, ensure_ascii=False, indent=1), encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False, indent=1))
    for record in records:
        print("採用" if record["accepted"] else "範本", record["intent"], record["raw"])
    return 0 if not summary["no_reply"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
