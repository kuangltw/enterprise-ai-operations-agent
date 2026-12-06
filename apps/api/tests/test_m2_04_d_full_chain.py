"""M2-04-D D1 全鏈整合（設計 §4）：HTTP 上傳 → 真實 Parser → 向量登錄 → 真實 BGE-M3 Hybrid → HTTP 發布 → Search／Ask。

啟用：`RUN_M2_04_D_TESTS=1`，並需 B／C 同組環境（PostgreSQL 0023、Qdrant、MinIO、systemd --user、BGE-M3 資產、
Docker Parser 映像、Ollama 與 `OLLAMA_UPSTREAM_URL`）。未啟用一律 skip（skip 不代表通過）。

每個案例自帶小型合成語料；「模型實收」一律取自記錄型代理（`m2_04_d_ollama_proxy`），應用日誌取自行程內擷取，
除斷言回應外也掃描這兩處是否出現不應可見的標記。每個案例的兩個版本都走完整 §3 步驟，沒有任何直接寫入的工作或完成資料。
"""

from __future__ import annotations

import json
import os
from urllib.parse import urlparse
from uuid import uuid4

import pytest
from sqlalchemy import text

pytestmark = pytest.mark.skipif(os.getenv("RUN_M2_04_D_TESTS") != "1", reason="需要 RUN_M2_04_D_TESTS=1 與完整 D 環境")

Q = "What is the carrier hold period for returned freight?"


def _page(t):
    return {"text": t, "canary": "", "key_values": []}


def _corpus(tenants, users, documents):
    return {"schema_version": 1, "tenants": tenants, "users": users, "documents": documents}


def _doc(key, tenant, owner, title, roles, users, versions):
    return {"doc_key": key, "tenant": tenant, "owner": owner, "title": title,
            "acl": {"roles": roles, "users": users},
            "versions": [{"version": n, "publish": pub, "pages": [_page(t) for t in pages]} for n, pub, pages in versions]}


@pytest.fixture()
def harness(tmp_path):
    """回傳 `make(corpus)`：建立代理＋日誌擷取＋Pipeline；測試結束時全部釋放。"""
    from contextlib import ExitStack

    from m2_04_d_ollama_proxy import OllamaRecordingProxy
    from m2_04_d_pipeline import LogCapture, Pipeline

    stack = ExitStack()

    def make(corpus):
        up = urlparse(os.environ["OLLAMA_UPSTREAM_URL"])
        proxy = stack.enter_context(OllamaRecordingProxy(up.hostname, up.port, tmp_path / "proxy.jsonl"))
        logs = stack.enter_context(LogCapture())
        pipe = stack.enter_context(Pipeline(corpus, tmp_path / "work", ollama_base_url=f"http://127.0.0.1:{proxy.port}"))
        return pipe, proxy, logs

    yield make
    stack.close()


def _chat_packets(proxy, mark):
    """自代理紀錄取出 /api/chat 的完整請求本文（模型實收）。"""
    return [r["body"] for r in proxy.records_since(mark) if r["event"] == "received" and r["path"] == "/api/chat"]


def _sources(body):
    user = json.loads(next(m["content"] for m in json.loads(body)["messages"] if m["role"] == "user"))
    return [s["text"] for s in user["sources"]]


def _no_marker_anywhere(marker, *blobs):
    for b in blobs:
        assert marker not in b, f"不應出現的標記 {marker} 洩漏"


def test_d1_1_new_version_switch_only_after_publish(harness):
    v1, v2 = "MARK-V1-ALPHA", "MARK-V2-BRAVO"
    p1 = [f"Carrier hold period for returned freight is 14 days. {v1}"]
    p2 = [f"Carrier hold period for returned freight is 21 days. {v2}"]
    corpus = _corpus([{"key": "t1", "name": "North"}],
                     [{"key": "owner", "tenant": "t1", "role": "manager"}, {"key": "viewer", "tenant": "t1", "role": "viewer"}],
                     [_doc("DA", "t1", "owner", "Freight Policy", ["viewer", "manager"], [], [(1, True, p1), (2, True, p2)])])
    pipe, proxy, logs = harness(corpus)
    pipe.index_version("DA", 1, p1, publish=True)
    rev1 = pipe.publication_revision("DA")
    pipe.index_version("DA", 2, p2, publish=False)  # v2 完成索引但未發布
    assert pipe.publication_revision("DA") == rev1
    assert pipe.docs["DA"].versions[2].build_id is not None and not pipe.docs["DA"].versions[2].published

    mark, lmark = proxy.mark(), logs.mark()
    s = pipe.search("viewer", Q)
    a = pipe.ask("viewer", Q)
    assert s.status_code == 200 and a.status_code == 200, (s.text, a.text)
    assert v1 in s.text
    packets = _chat_packets(proxy, mark)
    assert packets and any(v1 in "".join(_sources(b)) for b in packets) and all(v2 not in b for b in packets)
    _no_marker_anywhere(v2, s.text, a.text, logs.text_since(lmark))

    pipe.publish("DA", 2)
    assert pipe.publication_revision("DA") > rev1
    mark, lmark = proxy.mark(), logs.mark()
    s = pipe.search("viewer", Q)
    a = pipe.ask("viewer", Q)
    assert s.status_code == 200 and a.status_code == 200, (s.text, a.text)
    assert v2 in s.text
    packets = _chat_packets(proxy, mark)
    assert packets and any(v2 in b for b in packets)
    _no_marker_anywhere(v1, s.text, a.text, *packets, logs.text_since(lmark))


def test_d1_2_citations_resolve_to_stored_chunks(harness):
    page = "Carrier hold period for returned freight is 21 days. CITE-MARK-77"
    corpus = _corpus([{"key": "t1", "name": "North"}],
                     [{"key": "owner", "tenant": "t1", "role": "manager"}, {"key": "viewer", "tenant": "t1", "role": "viewer"}],
                     [_doc("DA", "t1", "owner", "Freight Policy", ["viewer", "manager"], [], [(1, True, [page])])])
    pipe, proxy, logs = harness(corpus)
    pipe.index_version("DA", 1, [page], publish=True)
    a = pipe.ask("viewer", Q)
    assert a.status_code == 200, a.text
    body = a.json()
    assert body["evidence_status"] == "supported" and body["citations"], body
    with pipe.admin.connect() as c:
        for cit in body["citations"]:
            row = c.execute(text("SELECT content, page_start, page_end FROM public.document_chunks "
                                 "WHERE document_version_id = :v AND chunk_index = :i"),
                            {"v": cit["version_id"], "i": cit["chunk_index"]}).mappings().one()
            assert cit["quote"] in row["content"]
            assert (cit["page_start"], cit["page_end"]) == (row["page_start"], row["page_end"])


def test_d1_3_two_tenants_do_not_see_each_other(harness):
    m1, m2 = "T1-MARK-ORCHID", "T2-MARK-GRANITE"
    pa = [f"Carrier hold period for returned freight is 14 days. {m1}"]
    pb = [f"Carrier hold period for returned freight is 99 days. {m2}"]
    corpus = _corpus(
        [{"key": "t1", "name": "North"}, {"key": "t2", "name": "South"}],
        [{"key": "o1", "tenant": "t1", "role": "manager"}, {"key": "v1", "tenant": "t1", "role": "viewer"},
         {"key": "o2", "tenant": "t2", "role": "manager"}, {"key": "v2", "tenant": "t2", "role": "viewer"}],
        [_doc("DA", "t1", "o1", "Freight A", ["viewer", "manager"], [], [(1, True, pa)]),
         _doc("DB", "t2", "o2", "Freight B", ["viewer", "manager"], [], [(1, True, pb)])])
    pipe, proxy, logs = harness(corpus)
    pipe.index_version("DA", 1, pa, publish=True)
    pipe.index_version("DB", 1, pb, publish=True)
    mark, lmark = proxy.mark(), logs.mark()
    s = pipe.search("v1", Q)
    a = pipe.ask("v1", Q)
    assert s.status_code == 200 and a.status_code == 200, (s.text, a.text)
    assert m1 in s.text
    packets = _chat_packets(proxy, mark)
    assert packets
    _no_marker_anywhere(m2, s.text, a.text, *packets, logs.text_since(lmark))
    _no_marker_anywhere(str(pipe.docs["DB"].document_id), s.text, a.text)


def test_d1_4_role_acl_blocks_then_allows(harness):
    m = "ROLE-MARK-SAPPHIRE"
    pg = [f"Carrier hold period for returned freight is 30 days. {m}"]
    corpus = _corpus([{"key": "t1", "name": "North"}],
                     [{"key": "o", "tenant": "t1", "role": "manager"}, {"key": "v", "tenant": "t1", "role": "viewer"}],
                     [_doc("DA", "t1", "o", "Managers Only", ["manager"], [], [(1, True, pg)])])
    pipe, proxy, logs = harness(corpus)
    pipe.index_version("DA", 1, pg, publish=True)
    mark, lmark = proxy.mark(), logs.mark()
    s, a = pipe.search("v", Q), pipe.ask("v", Q)
    assert s.status_code == 200 and a.status_code == 200, (s.text, a.text)
    assert s.json()["items"] == [] and not a.json()["citations"]
    _no_marker_anywhere(m, s.text, a.text, *_chat_packets(proxy, mark), logs.text_since(lmark))
    pipe.set_role_acl("DA", "viewer", True)
    s = pipe.search("v", Q)
    assert s.status_code == 200 and m in s.text


def test_d1_5_user_acl_blocks_and_revocation_applies_next_request(harness):
    m = "USER-MARK-AMBER"
    pg = [f"Carrier hold period for returned freight is 30 days. {m}"]
    corpus = _corpus([{"key": "t1", "name": "North"}],
                     [{"key": "o", "tenant": "t1", "role": "manager"}, {"key": "ok", "tenant": "t1", "role": "viewer"},
                      {"key": "no", "tenant": "t1", "role": "viewer"}],
                     [_doc("DA", "t1", "o", "Named Users", [], ["ok"], [(1, True, pg)])])
    pipe, proxy, logs = harness(corpus)
    pipe.index_version("DA", 1, pg, publish=True)
    s_no = pipe.search("no", Q)
    assert s_no.status_code == 200 and s_no.json()["items"] == []
    mark, lmark = proxy.mark(), logs.mark()
    a_no = pipe.ask("no", Q)
    assert a_no.status_code == 200 and not a_no.json()["citations"]
    _no_marker_anywhere(m, s_no.text, a_no.text, *_chat_packets(proxy, mark), logs.text_since(lmark))
    assert m in pipe.search("ok", Q).text
    pipe.set_user_acl("DA", "ok", False)
    s_ok = pipe.search("ok", Q)
    assert s_ok.status_code == 200 and s_ok.json()["items"] == []


def test_d1_6_upload_idempotent_replay_creates_no_second_version_or_job(harness):
    pg = ["Carrier hold period for returned freight is 30 days. IDEM-MARK-1"]
    corpus = _corpus([{"key": "t1", "name": "North"}],
                     [{"key": "o", "tenant": "t1", "role": "manager"}],
                     [_doc("DA", "t1", "o", "Idem", ["manager"], [], [(1, True, pg)])])
    pipe, _proxy, _logs = harness(corpus)
    key = uuid4()
    r1 = pipe.upload("DA", 1, pg, idem=key)
    doc_id = pipe.docs["DA"].document_id
    # 重播：同一 Idempotency-Key、同內容，直接以 HTTP 重送（不經 upload 的登記邏輯）
    from m2_04_d_pipeline import make_pdf_for_pages
    r2 = pipe.client.post(f"/api/v1/documents", headers=pipe.headers("o", idem=key), data={"title": "Idem"},
                          files={"file": ("DA-v1.pdf", make_pdf_for_pages(pg), "application/pdf")})
    assert r2.status_code in (200, 202), r2.text
    assert r2.json()["version_id"] == r1.json()["version_id"] and r2.json()["document_id"] == r1.json()["document_id"]
    with pipe.admin.connect() as c:
        nv = c.scalar(text("SELECT count(*) FROM public.document_versions WHERE document_id = :d"), {"d": doc_id})
        nj = c.scalar(text("SELECT count(*) FROM public.document_index_jobs WHERE document_version_id = :v"),
                      {"v": pipe.docs["DA"].versions[1].version_id})
    assert (nv, nj) == (1, 1)
