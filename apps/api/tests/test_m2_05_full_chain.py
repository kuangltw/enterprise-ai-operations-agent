"""M2-05 E1／E2 全鏈：HTTP 上傳 → 真實 Parser → **產品 `VectorJobRegistrar.run_once()`** → 真實 BGE-M3 → HTTP 發布 → Search／Ask。

與 M2-04-D D1 的差別：D1 由測試扮演可信登錄程式呼叫 `accept_initial`；本檔改由產品 Registrar 以專屬受限登入
（`agent_runtime` 以 INHERIT TRUE, SET FALSE, ADMIN FALSE 授予，設計 §7.3）自行發現並登錄，測試**不代為登錄**。
`Pipeline.register_vector_job` 在本檔被替換為立即失敗，以證明登錄只來自產品 Registrar。

沿用 `m2_04_d_pipeline.Pipeline` 與 D1 的 harness（不修改 `m2_04_d_pipeline.py`）；資料庫只用於唯讀確認
（查出 Registrar 建立的向量工作識別），不直接寫入任何工作、Chunk、build 或發布資料。

啟用：`RUN_M2_04_D_TESTS=1` 與 D 環境（`~/m204d/up.sh`，PostgreSQL 已升級到含 0024 的 head）。未啟用一律 skip。
"""

from __future__ import annotations

import os
import secrets

import pytest
from sqlalchemy import text

from src.vector_job_registrar import (
    RegistrarConfig,
    VectorJobRegistrar,
    build_registrar_engine,
    derive_initial_request_key,
)
from test_m2_04_d_full_chain import Q, _chat_packets, _corpus, _doc, _no_marker_anywhere, harness  # noqa: F401

pytestmark = pytest.mark.skipif(os.getenv("RUN_M2_04_D_TESTS") != "1", reason="需要 RUN_M2_04_D_TESTS=1 與完整 D 環境")


def _forbid_test_registration(pipe):
    """測試不得代為登錄：任何走到 Pipeline 舊步驟 4 的呼叫都立即失敗。"""
    def _fail(*_a, **_k):
        raise AssertionError("E1／E2 禁止由測試呼叫 accept_initial；必須由產品 Registrar 登錄")
    pipe._patch_attr(pipe, "register_vector_job", _fail)


def _registrar(pipe, tenant_id=None):
    """依設計 §7.3 建立專屬受限登入，回傳 (registrar, engine, login)。"""
    login, pw = f"m205_reg_{secrets.token_hex(6)}", secrets.token_hex(24)
    with pipe.admin.begin() as c:
        c.exec_driver_sql(f"CREATE ROLE {login} LOGIN PASSWORD '{pw}' "
                          "NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS")
        c.exec_driver_sql(f"GRANT agent_runtime TO {login} WITH INHERIT TRUE, SET FALSE, ADMIN FALSE")
    url = pipe.admin.url.set(username=login, password=pw).render_as_string(hide_password=False)
    config = RegistrarConfig(database_url=url, model_spec_hash=pipe.hybrid_spec.spec_hash, tenant_id=tenant_id)
    engine = build_registrar_engine(config)
    registrar = VectorJobRegistrar(engine, config)
    registrar.verify_ready()
    return registrar, engine, login


def _tenant_of(pipe, doc_key):
    doc = next(x for x in pipe.corpus["documents"] if x["doc_key"] == doc_key)
    return pipe.tenants[doc["tenant"]]


def _upload_and_parse(pipe, doc_key, version, pages):
    first = doc_key not in pipe.docs
    pipe.upload(doc_key, version, pages)
    if first:
        pipe.apply_acl(doc_key)
    pipe.parse(doc_key, version, pages)


def _registered(pipe, doc_key, version):
    """唯讀確認：回傳 Registrar 為該解析工作建立的 (vector_job_id, request_id, issuer_name)；尚未登錄時為 None。"""
    v = pipe.docs[doc_key].versions[version]
    with pipe.admin.connect() as c:
        row = c.execute(text(
            "SELECT j.id, g.request_id, a.issuer_name FROM vector_index.grants g "
            "JOIN vector_index.jobs j ON (j.tenant_id, j.grant_id) = (g.tenant_id, g.id) "
            "JOIN vector_index.admission a ON (a.tenant_id, a.grant_id) = (g.tenant_id, g.id) "
            "WHERE g.tenant_id = :t AND g.source_parse_job_id = :p"),
            {"t": _tenant_of(pipe, doc_key).id, "p": v.parse_job_id}).all()
    assert len(row) <= 1, f"{doc_key} v{version} 出現重複登錄：{len(row)}"
    return tuple(row[0]) if row else None


def _build_and_publish(pipe, doc_key, version):
    v = pipe.docs[doc_key].versions[version]
    v.vector_job_id = _registered(pipe, doc_key, version)[0]
    pipe.build(doc_key, version)
    pipe.publish(doc_key, version)


def test_e1_registrar_discovers_parsed_version_and_it_becomes_searchable(harness):
    """E1：產品 run_once 自動登錄已解析版本（決定性 request_key、issuer 為專屬登入），之後 Build／發布／Search／Ask 命中；再跑一輪收斂。"""
    marker = "E1-MARK-COBALT"
    page = [f"Carrier hold period for returned freight is 18 days. {marker}"]
    corpus = _corpus([{"key": "t1", "name": "North"}],
                     [{"key": "owner", "tenant": "t1", "role": "manager"}, {"key": "viewer", "tenant": "t1", "role": "viewer"}],
                     [_doc("DA", "t1", "owner", "Freight Policy", ["viewer", "manager"], [], [(1, True, page)])])
    pipe, proxy, logs = harness(corpus)
    _forbid_test_registration(pipe)
    t1 = pipe.tenants["t1"]
    _upload_and_parse(pipe, "DA", 1, page)
    assert _registered(pipe, "DA", 1) is None  # 解析完成但尚未登錄

    registrar, engine, login = _registrar(pipe, tenant_id=t1.id)
    try:
        first = registrar.run_once()
        second = registrar.run_once()
    finally:
        engine.dispose()
    assert (first.accepted, first.early_backoff_triggered) == (1, False), first
    assert (second.candidates_fetched, second.accepted) == (0, 0), second  # 冪等收斂
    job_id, request_id, issuer = _registered(pipe, "DA", 1)
    v = pipe.docs["DA"].versions[1]
    assert request_id == derive_initial_request_key(t1.id, v.parse_job_id, pipe.hybrid_spec.spec_hash)
    assert issuer == login

    _build_and_publish(pipe, "DA", 1)
    mark = proxy.mark()
    s = pipe.search("viewer", Q)
    a = pipe.ask("viewer", Q)
    assert s.status_code == 200 and a.status_code == 200, (s.text, a.text)
    assert marker in s.text
    body = a.json()
    assert body["evidence_status"] == "supported" and body["citations"], body
    assert any(marker in b for b in _chat_packets(proxy, mark))


def test_e2_tenant_scoped_then_global_registrar_keeps_tenants_isolated(harness):
    """E2：限定 t1 的 Registrar 只登錄 t1；全域 Registrar 再補登 t2；發布後兩租戶互相零洩漏（回應、模型實收、日誌）。

    D 環境在同一 session 共用資料庫：全域輪次也會登錄先前測試殘留、已解析未登錄的版本，所以 accepted
    只斷言 >= 1；但必須沒有提早退避（否則 DB 可能未被處理），並以唯讀查詢確認 DB 確實已登錄。
    """
    m1, m2 = "E2-T1-MARK-JUNIPER", "E2-T2-MARK-BASALT"
    pa = [f"Carrier hold period for returned freight is 12 days. {m1}"]
    pb = [f"Carrier hold period for returned freight is 77 days. {m2}"]
    corpus = _corpus(
        [{"key": "t1", "name": "North"}, {"key": "t2", "name": "South"}],
        [{"key": "o1", "tenant": "t1", "role": "manager"}, {"key": "v1", "tenant": "t1", "role": "viewer"},
         {"key": "o2", "tenant": "t2", "role": "manager"}, {"key": "v2", "tenant": "t2", "role": "viewer"}],
        [_doc("DA", "t1", "o1", "Freight A", ["viewer", "manager"], [], [(1, True, pa)]),
         _doc("DB", "t2", "o2", "Freight B", ["viewer", "manager"], [], [(1, True, pb)])])
    pipe, proxy, logs = harness(corpus)
    _forbid_test_registration(pipe)
    _upload_and_parse(pipe, "DA", 1, pa)
    _upload_and_parse(pipe, "DB", 1, pb)

    scoped, engine, _ = _registrar(pipe, tenant_id=pipe.tenants["t1"].id)
    try:
        rep = scoped.run_once()
    finally:
        engine.dispose()
    assert rep.accepted == 1, rep
    assert _registered(pipe, "DA", 1) is not None and _registered(pipe, "DB", 1) is None  # 限定租戶不越界

    glob, engine, _ = _registrar(pipe, tenant_id=None)
    try:
        rep = glob.run_once()
    finally:
        engine.dispose()
    assert rep.accepted >= 1 and not rep.early_backoff_triggered, rep
    assert _registered(pipe, "DB", 1) is not None

    _build_and_publish(pipe, "DA", 1)
    _build_and_publish(pipe, "DB", 1)
    for viewer, own, other, other_doc in (("v1", m1, m2, "DB"), ("v2", m2, m1, "DA")):
        mark, lmark = proxy.mark(), logs.mark()
        s = pipe.search(viewer, Q)
        a = pipe.ask(viewer, Q)
        assert s.status_code == 200 and a.status_code == 200, (s.text, a.text)
        assert own in s.text
        packets = _chat_packets(proxy, mark)
        assert packets
        _no_marker_anywhere(other, s.text, a.text, *packets, logs.text_since(lmark))
        _no_marker_anywhere(str(pipe.docs[other_doc].document_id), s.text, a.text)
