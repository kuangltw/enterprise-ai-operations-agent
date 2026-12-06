"""M2-04-C C2 真實模型整合：真實 PostgreSQL 0023＋Qdrant 1.13.6＋BGE-M3 Hybrid Build＋真實本機 Ollama。

與 `test_m2_04_c_postgres_ask.py`（可觀測假接收端）互補：模型端為真實 Ollama，不使用任何 Mock／Stub，
以 `OllamaChatClient` 子類別在真實呼叫前後插入同步撤權掛鉤：
- 對照組：未撤權 → 200，引用取自資料庫。
- R1：取回後、送模型前撤銷 A → 409，真實 `chat` 從未被呼叫（Ollama 日誌 `/api/chat` 筆數不變）。
- R2：真實模型回覆後、最終重驗前撤銷「未被引用」的 Context 來源 → 409，不回傳任何答案文字。

啟用：B／C 整合旗標＋`RUN_OLLAMA_TESTS=1` 與 `OLLAMA_TEST_*`；`OLLAMA_TEST_LOG`（選填）指向 Ollama 服務日誌。
"""

from __future__ import annotations

import json
import os
from urllib.parse import urlparse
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
    pytest.mark.skipif(
        os.getenv("RUN_OLLAMA_TESTS") != "1"
        or not all(os.getenv(k) for k in ("OLLAMA_TEST_MODEL", "OLLAMA_TEST_DIGEST", "OLLAMA_TEST_VERSION")),
        reason="需要真實本機 Ollama 與固定模型設定（RUN_OLLAMA_TESTS=1）",
    ),
]

TEXT_A = "缺貨處理規範：發現商品缺貨時，倉管人員應先確認現有庫存與在途數量，再由採購人員建立請購單。"
TEXT_B = "缺貨補充規範：缺貨期間的請購單金額超過五萬元，須經部門主管核准。"


def _chat_log_count() -> int | None:
    path = os.getenv("OLLAMA_TEST_LOG")
    if not path:
        return None
    with open(path, encoding="utf-8", errors="replace") as fh:
        return sum(1 for line in fh if "/api/chat" in line)


def test_c2_real_ollama_release_and_final_reverify_with_real_revocation(tmp_path, monkeypatch):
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


    url = urlparse(os.getenv("OLLAMA_TEST_URL", "http://127.0.0.1:11434"))
    config = OllamaConfig(
        host=url.hostname, port=url.port or 11434, model=os.environ["OLLAMA_TEST_MODEL"],
        model_digest=os.environ["OLLAMA_TEST_DIGEST"].lower(), expected_version=os.environ["OLLAMA_TEST_VERSION"],
        timeout_seconds=110.0, max_concurrency=1, num_ctx=16384, max_output_tokens=512,
    )
    hooks: dict = {"before_release": None, "after_model": None}
    observed: dict = {"chat_calls": 0, "sent": [], "content": []}

    class _ObservedRealClient(OllamaChatClient):
        """真實 OllamaChatClient；只在呼叫前後插入同步掛鉤並記錄實收內容，不改變任何回應。"""

        def preflight(self, deadline):
            super().preflight(deadline)
            if hooks["before_release"]:
                hooks["before_release"]()  # R0 之後、R1 之前

        def chat(self, *, system, user, json_schema, deadline):
            observed["chat_calls"] += 1
            observed["sent"].append(json.loads(user))
            result = super().chat(system=system, user=user, json_schema=json_schema, deadline=deadline)
            observed["content"].append(result.content)
            if hooks["after_model"]:
                hooks["after_model"](json.loads(user), json.loads(result.content))  # 真實回覆後、R2 前
            return result

    monkeypatch.setattr(search_settings, "knowledge_embedding_model_dir", str(_HYBRID_MODEL_DIR))
    monkeypatch.setattr(search_settings, "knowledge_embedding_manifest_path", str(_HYBRID_MANIFEST))
    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[get_qdrant_search_store_factory] = lambda: _ro_store_factory
    app.dependency_overrides[get_ollama_client] = lambda: _ObservedRealClient(config)
    client = TestClient(app)
    doc_by_text = {TEXT_A: doc_a, TEXT_B: doc_b}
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
        ask = {"question": "發現商品缺貨時，倉管人員應先確認什麼？", "top_k": 5}

        # ---- 對照組：真實模型回答，引用只來自資料庫
        r = client.post("/api/v1/knowledge/ask", headers=headers, json=ask)
        assert r.status_code == 200, r.text
        data = r.json()
        sent_texts = sorted(s["text"] for s in observed["sent"][-1]["sources"])
        print(f"[c2-real control] status={data['evidence_status']} cited_docs={[c['document_id'] for c in data['citations']]} "
              f"context_sources={len(sent_texts)}")
        assert sent_texts == sorted([TEXT_A, TEXT_B])
        for c in data["citations"]:
            assert (c["document_id"], c["quote"]) in {(str(doc_a), TEXT_A), (str(doc_b), TEXT_B)}

        # ---- R1：送模型前撤銷 A → 409，真實 chat 未被呼叫、Ollama 未收到請求
        calls_before, log_before = observed["chat_calls"], _chat_log_count()
        hooks["before_release"] = lambda: _set_role_acl(doc_a, present=False)
        r = client.post("/api/v1/knowledge/ask", headers=headers, json=ask)
        hooks["before_release"] = None
        log_after = _chat_log_count()
        print(f"[c2-real R1] http={r.status_code} chat_calls_delta={observed['chat_calls'] - calls_before} "
              f"ollama_chat_log_delta={None if log_before is None else log_after - log_before}")
        assert r.status_code == 409, r.text
        assert r.json()["error"]["code"] == "KNOWLEDGE_CONTEXT_CHANGED"
        assert observed["chat_calls"] == calls_before
        if log_before is not None:
            assert log_after == log_before
        _set_role_acl(doc_a, present=True)

        # ---- R2：真實模型回覆後，撤銷 Context 中「未被模型引用」的來源 → 409，答案丟棄
        revoked: dict = {}

        def _revoke_uncited(sent, answer):
            label_to_text = {s["label"]: s["text"] for s in sent["sources"]}
            cited = set(answer.get("citations", []))
            uncited = [t for label, t in label_to_text.items() if label not in cited]
            assert uncited, f"真實模型引用了全部來源，無法驗證未引用來源：{answer}"
            revoked["text"] = uncited[0]
            revoked["model_answer"] = answer
            _set_role_acl(doc_by_text[uncited[0]], present=False)

        calls_before = observed["chat_calls"]
        hooks["after_model"] = _revoke_uncited
        r = client.post("/api/v1/knowledge/ask", headers=headers, json=ask)
        hooks["after_model"] = None
        model_answer = revoked["model_answer"]
        print(f"[c2-real R2] http={r.status_code} model_status={model_answer.get('evidence_status')} "
              f"model_cited={model_answer.get('citations')} revoked_uncited={'A' if revoked['text'] == TEXT_A else 'B'}")
        assert observed["chat_calls"] == calls_before + 1
        assert r.status_code == 409, r.text
        assert r.json()["error"]["code"] == "KNOWLEDGE_CONTEXT_CHANGED"
        assert TEXT_A not in r.text and TEXT_B not in r.text
        if model_answer.get("answer"):
            assert model_answer["answer"] not in r.text
        _set_role_acl(doc_by_text[revoked["text"]], present=True)
    finally:
        app.dependency_overrides.clear()
        rt_engine.dispose()
        admin_engine.dispose()
