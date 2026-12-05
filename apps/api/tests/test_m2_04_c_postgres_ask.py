"""M2-04-C C2 必要整合：真實 PostgreSQL 0023＋真實 Qdrant 1.13.6＋真實 BGE-M3 Hybrid Build＋真實 Ask 流程。

模型端為可觀測的假 Ollama HTTP 接收端（走真實 `OllamaChatClient` 與 http.client 路徑），
記錄實際收到的請求本文，並以同步掛鉤在指定時點提交撤權：
- 對照組：未撤權 → 200，引用取自資料庫。
- (b) 放行（R1）後、最終重驗（R2）前撤銷「進入 Context 但未被引用」的來源 → 409，整份答案丟棄。
- (a) 取回（R0）後、放行（R1）前撤銷任一 Context 來源 → 409，接收端零新請求。

啟用條件同 M2-04-B 整合測試，另需 `RUN_M2_04_C_INTEGRATION_TESTS=1`。全部使用合成資料。
"""

from __future__ import annotations

import json
import os
from uuid import uuid4

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import create_engine, text

from test_m2_04_b_postgres_qdrant import (
    _HYBRID_MANIFEST,
    _HYBRID_MODEL_DIR,
    _admin_url,
    _create_completed_doc_or_version_in_tenant,
    _create_completed_source,
    _insert_text_chunks,
    _load_spec,
    _make_state_dir,
    _mint_ro_jwt,
    _mint_rw_jwt,
    _precreate_collection_as_admin,
    _qdrant_secret,
    _qdrant_url,
    pytestmark as _b_pytestmark,
)
from test_m2_04_c_ask_unit import DIGEST, MODEL, VERSION, _FakeOllama
from test_vector_worker_claim_postgres import _accept_job, _register_worker

from src.auth import get_db
from src.index_systemd_embedding import SystemdEmbeddingDeployment
from src.knowledge_search import get_qdrant_search_store_factory
from src.knowledge_search import settings as search_settings
from src.main import app
from src.ollama_adapter import OllamaChatClient, OllamaConfig, get_ollama_client
from src.qdrant_vector_store import QdrantCollectionConfig, QdrantVectorStore
from src.tokens import issue_access_token
from src.vector_index_worker import VectorIndexWorker

pytestmark = [
    _b_pytestmark,
    pytest.mark.skipif(os.getenv("RUN_M2_04_C_INTEGRATION_TESTS") != "1", reason="需要 RUN_M2_04_C_INTEGRATION_TESTS=1"),
]

TEXT_A = "缺貨處理規範：發現商品缺貨時，倉管人員應先確認現有庫存與在途數量，再由採購人員建立請購單。"
TEXT_B = "缺貨補充規範：缺貨期間的請購單金額超過五萬元，須經部門主管核准。"


def _label_of(request: dict, needle: str) -> str:
    sources = json.loads(request["messages"][1]["content"])["sources"]
    return next(s["label"] for s in sources if needle in s["text"])


def _texts(request: dict) -> list[str]:
    return [s["text"] for s in json.loads(request["messages"][1]["content"])["sources"]]


def _answer_citing(label: str) -> dict:
    return {
        "model": MODEL,
        "done": True,
        "done_reason": "stop",
        "message": {
            "role": "assistant",
            "content": json.dumps({"evidence_status": "supported", "answer": "先確認庫存再請購。", "citations": [label]}, ensure_ascii=False),
        },
        "prompt_eval_count": 200,
        "eval_count": 20,
    }


def test_c2_real_postgres_revocation_order_controls_model_receipt_and_answer(tmp_path, monkeypatch):
    admin_engine = create_engine(_admin_url())
    hybrid_spec = _load_spec(_HYBRID_MANIFEST)
    base_url = _admin_url()

    # ---- 租戶、Owner、viewer 使用者，兩份文件（皆以 viewer 角色 ACL 授權）
    src = _create_completed_source(admin_engine, role="staff")
    tid, owner = src["tenant_id"], src["actor_id"]
    viewer, viewer_session, owner_session = uuid4(), uuid4(), uuid4()
    with admin_engine.begin() as conn:
        _insert_text_chunks(conn, src, [(0, 1, 1, TEXT_A)])
        job_a = _accept_job(conn, src["runtime_role"], src, model_hash=hybrid_spec.spec_hash).job_id
        conn.execute(
            text("INSERT INTO public.users (id, email, password_hash, status) VALUES (:u, :e, 'hash', 'active')"),
            {"u": str(viewer), "e": f"viewer-{viewer.hex[:8]}@example.invalid"},
        )
        conn.execute(text("INSERT INTO public.memberships (tenant_id, user_id, role) VALUES (:t, :u, 'viewer')"), {"t": str(tid), "u": str(viewer)})
        for sid, uid in ((viewer_session, viewer), (owner_session, owner)):
            conn.execute(
                text("INSERT INTO public.sessions (id, user_id, expires_at) VALUES (:s, :u, clock_timestamp() + interval '1 hour')"),
                {"s": str(sid), "u": str(uid)},
            )
        conn.execute(text("INSERT INTO public.document_acl (tenant_id, document_id, role) VALUES (:t, :d, 'viewer')"), {"t": str(tid), "d": str(src["document_id"])})

    rt_url = f"{base_url.split('://')[0]}://{src['runtime_role']}:{src['runtime_pw']}@{base_url.split('@', 1)[1]}"
    rt_engine = create_engine(rt_url)
    src_b = _create_completed_doc_or_version_in_tenant(
        admin_engine, rt_engine, tenant_id=tid, actor_id=owner, session_id=owner_session,
        runtime_role=src["runtime_role"], runtime_pw=src["runtime_pw"], document_id=None,
    )
    doc_a, doc_b = src["document_id"], src_b["document_id"]
    with admin_engine.begin() as conn:
        _insert_text_chunks(conn, src_b, [(0, 1, 1, TEXT_B)])
        job_b = _accept_job(conn, src["runtime_role"], src_b, model_hash=hybrid_spec.spec_hash).job_id
        conn.execute(text("INSERT INTO public.document_acl (tenant_id, document_id, role) VALUES (:t, :d, 'viewer')"), {"t": str(tid), "d": str(doc_b)})
        w_role = f"vw_c2_{uuid4().hex[:8]}"
        _register_worker(conn, w_role, tid)

    # ---- 真實 Hybrid Build
    col = f"vec_{tid.hex}_{hybrid_spec.spec_hash[:12]}"
    _precreate_collection_as_admin(col, profile_version="hybrid_v1")
    secret = _qdrant_secret()
    w_url = f"{base_url.split('://')[0]}://{w_role}:probe-password@{base_url.split('@', 1)[1]}"

    def _build(job_id, tag):
        store = QdrantVectorStore(
            base_url=_qdrant_url(),
            api_token=_mint_rw_jwt(secret, col),
            config=QdrantCollectionConfig(collection_name=col, tenant_id=str(tid), model_spec_hash=hybrid_spec.spec_hash,
                                          dimensions=1024, profile_version="hybrid_v1"),
        )
        dep = SystemdEmbeddingDeployment(
            mode="user", allow_user_mode_for_tests=True, model_dir=str(_HYBRID_MODEL_DIR),
            manifest_path=str(_HYBRID_MANIFEST), state_dir=_make_state_dir(tmp_path / tag),
            guard_so=str(_HYBRID_MODEL_DIR.parent / "libindex_parser_guard.so"),
        )
        engine = create_engine(w_url, echo=False, hide_parameters=True)
        try:
            res = VectorIndexWorker(db_engine=engine, model_spec=hybrid_spec, qdrant_store=store,
                                    systemd_deployment=dep, allow_user_mode_for_tests=True).process_job(job_id, lease_ttl_seconds=90)
            assert res.status == "completed"
            return res.build_id
        finally:
            engine.dispose()

    build_a, build_b = _build(job_a, "a"), _build(job_b, "b")

    def _ro_store_factory(tenant_id, model_spec_hash):
        name = f"vec_{tenant_id.hex}_{model_spec_hash[:12]}"
        return QdrantVectorStore(
            base_url=_qdrant_url(), api_token=_mint_ro_jwt(secret, name),
            config=QdrantCollectionConfig(collection_name=name, tenant_id=str(tenant_id), model_spec_hash=model_spec_hash,
                                          dimensions=1024, distance="Dot", profile_version="hybrid_v1"),
        )

    fake = _FakeOllama()
    revoke_hook: dict = {"before_release": None}

    class _ObservedClient(OllamaChatClient):
        def preflight(self, deadline):  # R0 之後、R1 之前的同步掛鉤
            super().preflight(deadline)
            if revoke_hook["before_release"]:
                revoke_hook["before_release"]()

    config = OllamaConfig(host="127.0.0.1", port=fake.port, model=MODEL, model_digest=DIGEST, expected_version=VERSION,
                          timeout_seconds=10.0, max_concurrency=1, num_ctx=16384, max_output_tokens=512)

    def _override_db():
        with rt_engine.connect() as c:
            yield c

    def _set_role_acl(doc_id, present: bool):
        with admin_engine.begin() as conn:
            if present:
                conn.execute(text("INSERT INTO public.document_acl (tenant_id, document_id, role) VALUES (:t, :d, 'viewer') ON CONFLICT DO NOTHING"),
                             {"t": str(tid), "d": str(doc_id)})
            else:
                conn.execute(text("DELETE FROM public.document_acl WHERE tenant_id = :t AND document_id = :d AND role = 'viewer'"),
                             {"t": str(tid), "d": str(doc_id)})

    monkeypatch.setattr(search_settings, "knowledge_embedding_model_dir", str(_HYBRID_MODEL_DIR))
    monkeypatch.setattr(search_settings, "knowledge_embedding_manifest_path", str(_HYBRID_MANIFEST))
    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[get_qdrant_search_store_factory] = lambda: _ro_store_factory
    app.dependency_overrides[get_ollama_client] = lambda: _ObservedClient(config)
    client = TestClient(app)
    try:
        owner_tok = issue_access_token(owner, owner_session, os.environ["JWT_SIGNING_KEY"]).token
        for doc_id, ver_id, build_id in ((doc_a, src["version_id"], build_a), (doc_b, src_b["version_id"], build_b)):
            r = client.post(
                f"/api/v1/documents/{doc_id}/versions/{ver_id}/publish",
                headers={"Authorization": f"Bearer {owner_tok}", "X-Tenant-ID": str(tid)},
                json={"build_id": str(build_id), "expected_publication_revision": 0},
            )
            assert r.status_code == 200, r.text

        viewer_tok = issue_access_token(viewer, viewer_session, os.environ["JWT_SIGNING_KEY"]).token
        headers = {"Authorization": f"Bearer {viewer_tok}", "X-Tenant-ID": str(tid)}
        ask = {"question": "缺貨時要怎麼處理？", "top_k": 5}

        # ---- 對照組：兩份來源都進入 Context，模型只引用 A → 200
        fake.chat_handler = lambda req: _answer_citing(_label_of(req, "倉管人員"))
        r = client.post("/api/v1/knowledge/ask", headers=headers, json=ask)
        assert r.status_code == 200, r.text
        assert r.json()["evidence_status"] == "supported"
        assert [(c["document_id"], c["quote"]) for c in r.json()["citations"]] == [(str(doc_a), TEXT_A)]
        assert sorted(_texts(fake.chat_requests[-1])) == sorted([TEXT_A, TEXT_B])
        received_before = len(fake.chat_requests)

        # ---- (b) 放行後、最終重驗前撤銷未被引用的 B → 409，答案丟棄
        def _revoke_b_on_receipt(req):
            assert TEXT_B in _texts(req)  # 放行先發生：模型已收到 B（契約明列的剩餘風險）
            _set_role_acl(doc_b, present=False)
            return _answer_citing(_label_of(req, "倉管人員"))

        fake.chat_handler = _revoke_b_on_receipt
        r = client.post("/api/v1/knowledge/ask", headers=headers, json=ask)
        assert r.status_code == 409, r.text
        assert r.json()["error"]["code"] == "KNOWLEDGE_CONTEXT_CHANGED"
        assert "先確認庫存再請購" not in r.text and TEXT_A not in r.text and TEXT_B not in r.text
        assert len(fake.chat_requests) == received_before + 1

        # ---- (a) 恢復 B；取回後、放行前撤銷 A → 409，模型零新請求
        _set_role_acl(doc_b, present=True)
        fake.chat_handler = lambda req: _answer_citing("S1")
        received_before = len(fake.chat_requests)
        revoke_hook["before_release"] = lambda: _set_role_acl(doc_a, present=False)
        r = client.post("/api/v1/knowledge/ask", headers=headers, json=ask)
        assert r.status_code == 409, r.text
        assert len(fake.chat_requests) == received_before  # 接收端零新請求
        revoke_hook["before_release"] = None

        # ---- 撤權後重新查詢：A 不再進入 Context
        fake.chat_handler = lambda req: _answer_citing(_label_of(req, "主管核准"))
        r = client.post("/api/v1/knowledge/ask", headers=headers, json=ask)
        assert r.status_code == 200, r.text
        assert _texts(fake.chat_requests[-1]) == [TEXT_B]
        assert [c["document_id"] for c in r.json()["citations"]] == [str(doc_b)]
    finally:
        app.dependency_overrides.clear()
        fake.close()
        rt_engine.dispose()
        admin_engine.dispose()
