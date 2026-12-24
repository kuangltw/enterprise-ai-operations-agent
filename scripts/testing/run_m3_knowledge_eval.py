"""M3 中文知識問答評估（規格 §9）：在 WSL 以真實 PostgreSQL、Qdrant、MinIO、BGE-M3 與 Ollama 執行。

匯入、逐題問答、引用判定與零洩漏檢查沿用 `run_m2_04_d_eval.py`，只換資料集；本檔另加兩項：
  agent     讓問題經過 Agent API → Worker → 讀取結果，並確認撤銷文件權限後結果無法讀取。
  language  由原始回答計算正體中文回答率（門檻 95%），並彙整各題組結果。

限制：向量查詢憑證由測試程式直接簽發，未經 Token Broker。

用法（環境變數同 `run_m2_04_d_eval.py`）：
  run_m3_knowledge_eval.py --out DIR ingest
  run_m3_knowledge_eval.py --out DIR run --split final --ollama-log FILE
  run_m3_knowledge_eval.py --out DIR agent
  run_m3_knowledge_eval.py --out DIR score --split final --adjudication FILE
  run_m3_knowledge_eval.py --out DIR language
"""

from collections import defaultdict
import json
import os
from pathlib import Path
import secrets
import sys
from uuid import uuid4

import run_m2_04_d_eval as base

DATA = base.API / "tests" / "m3_knowledge_eval"
LANGUAGE_MIN = 0.95
AGENT_QUESTIONS = ("K001", "K010", "K013", "K025", "K036", "K039")


def language(out: Path) -> int:
    """回答率只計有內容的答案；固定的「資料不足」文字必為中文，計入會灌水，因此排除。"""
    from src.answer_language import is_traditional_chinese

    run_id = (out / "LATEST_final").read_text(encoding="utf-8").strip()
    questions = {q["id"]: q for q in base.load_json(DATA / "questions_final.json")["questions"]}
    groups: dict[str, dict[str, int]] = defaultdict(lambda: {"total": 0, "answered": 0, "chinese": 0})
    failures = []
    for line in (out / f"raw_final_{run_id}.jsonl").read_text(encoding="utf-8").splitlines():
        record = json.loads(line)
        group = groups[questions[record["id"]]["subtype"]]
        group["total"] += 1
        body = record["ask"]["body"]
        if record["ask"]["status"] != 200 or body["evidence_status"] != "supported":
            continue
        group["answered"] += 1
        if is_traditional_chinese(body["answer"]):
            group["chinese"] += 1
        else:
            failures.append({"id": record["id"], "answer": body["answer"]})
    answered, chinese = (sum(group[name] for group in groups.values()) for name in ("answered", "chinese"))
    rate = chinese / answered if answered else 0.0
    report = {"run_id": run_id, "groups": groups, "rate": rate, "min": LANGUAGE_MIN, "pass": rate >= LANGUAGE_MIN, "failures": failures}
    base.write_json(out / f"language_{run_id}.json", report)
    print(json.dumps(report, ensure_ascii=False))
    return base.EXIT_OK if report["pass"] else base.EXIT_FAIL


def agent(out: Path) -> int:
    from sqlalchemy import create_engine

    from m2_04_d_pipeline import Pipeline
    from src.agent_flow import FlowServices
    from src.agent_store import RunStore
    from src.agent_worker import process
    from src.answer_language import is_traditional_chinese
    from src.erp_tools import load_erp_config
    from src.knowledge_search import get_qdrant_search_store_factory, get_query_embedder
    from src.main import app
    from src.ollama_adapter import get_ollama_client

    corpus = base.load_json(DATA / "corpus.json")
    questions = {q["id"]: q for q in base.load_json(DATA / "questions_final.json")["questions"]}
    # 這裡只驗證流程，因此預期值取自同一輪直接問答的結果；答得好不好由 run／score 評估。
    run_id = (out / "LATEST_final").read_text(encoding="utf-8").strip()
    direct = {}
    for line in (out / f"raw_final_{run_id}.jsonl").read_text(encoding="utf-8").splitlines():
        record = json.loads(line)
        direct[record["id"]] = record["ask"]["body"]["evidence_status"]
    results, asker = [], "t1_viewer"
    with Pipeline(corpus, out / "work", ollama_base_url=os.environ["OLLAMA_UPSTREAM_URL"], state=base.load_state(out)) as pipe:
        login, password = f"m3_worker_{secrets.token_hex(6)}", secrets.token_hex(24)
        with pipe.admin.begin() as db:
            db.exec_driver_sql(f"CREATE ROLE {login} LOGIN PASSWORD '{password}'")
            for role in ("agent_runtime", "agent_run_worker"):
                db.exec_driver_sql(f"GRANT {role} TO {login} WITH INHERIT TRUE, SET FALSE, ADMIN FALSE")
        engine = create_engine(pipe.admin.url.set(username=login, password=password), hide_parameters=True)
        # 知識問題不會呼叫 ERP；位址刻意無法連線，若誤用會直接失敗。
        erp = load_erp_config({"ERP_BASE_URL": "http://127.0.0.1:1", "ERP_SERVICE_SIGNING_KEY": secrets.token_hex(32)})
        store_factory = app.dependency_overrides[get_qdrant_search_store_factory]()
        services = FlowServices(engine, RunStore(engine), erp, get_ollama_client, get_query_embedder, store_factory)
        url = "/api/v1/agent/runs"

        def read(run_id: str):
            return pipe.client.get(f"{url}/{run_id}", headers=pipe.headers(asker))

        for name in AGENT_QUESTIONS:
            created = pipe.client.post(url, headers=pipe.headers(asker, idem=uuid4()), json={"message": questions[name]["question"]})
            assert created.status_code == 202, created.text
            run = services.store.claim()
            assert run is not None and str(run.run_id) == created.json()["run_id"]
            status = process(services, run)
            body = read(str(run.run_id)).json()
            expected = direct[name]
            ok = (status, body["status"], body["intent"], body.get("evidence_status")) == ("completed", "completed", "knowledge", expected) \
                and is_traditional_chinese(body["explanation"]) and bool(body["citations"]) == (expected == "supported")
            results.append({"id": name, "run_id": str(run.run_id), "ok": ok, "status": status, "intent": body["intent"],
                            "evidence_status": body.get("evidence_status"), "answer": body.get("explanation"),
                            "error": body.get("error"), "steps": body["steps"]})
            print(name, "ok" if ok else "FAILED", status, body["intent"], body.get("explanation"))
        # 撤銷第一題引用文件的權限後，已保存的答案必須無法讀取；恢復後可再讀取。
        first, document = results[0]["run_id"], questions[AGENT_QUESTIONS[0]]["answer_facts"][0]["doc_key"]
        before = read(first).status_code
        pipe.set_role_acl(document, "viewer", False)
        revoked = read(first).status_code
        pipe.set_role_acl(document, "viewer", True)
        restored = read(first).status_code
        engine.dispose()
    acl = {"before": before, "revoked": revoked, "restored": restored}
    passed = all(item["ok"] for item in results) and acl == {"before": 200, "revoked": 404, "restored": 200}
    base.write_json(out / "agent.json", {"pass": passed, "results": results, "acl": acl})
    print("撤權檢查", acl, "整體", "通過" if passed else "未通過")
    return base.EXIT_OK if passed else base.EXIT_FAIL


def main(arguments: list[str]) -> int:
    if len(arguments) == 3 and arguments[0] == "--out" and arguments[2] in ("agent", "language"):
        out = Path(arguments[1]).resolve()
        os.chdir(base.API)
        return {"agent": agent, "language": language}[arguments[2]](out)
    return base.main(["--data-dir", str(DATA), *arguments])


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
