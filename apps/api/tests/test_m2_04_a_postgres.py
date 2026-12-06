"""M2-04-A 驗收矩陣 A1–A5 真實 PostgreSQL 整合、併發與權限測試。

涵蓋：
- A1：既有文件新版上傳、同鍵併行與重播、跨操作/跨文件/跨人/異內容 409、404 vs 403 隔離、不推進 document_epoch
- A2：文件已有發布版本時未發布新版精準換鍵恢復、已發布版禁止換鍵、原 create_document 契約回歸
- A3：ADR 0007 內部授權發布（無掃描收據）、Owner/非 Owner/manager/admin、direct ACL 必要條件、
      v1 dense-only 禁發布、CAS 衝突與 no-op 不推進 epoch、GET /status build 欄位隔離
- A4：同步屏障測試發布與撤權競態、跨版切換、同版 rebuild 明確指向與舊版/舊 build 隔離
- A5：DB 權限閉包（agent_runtime / agent_publication_owner / SET ROLE）、受控查詢授權（revoked session/ACL/membership/chunk hash）
"""

import os
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from io import BytesIO
import threading
import time
from threading import Barrier
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from src import documents
from src.auth import get_db
from src.db import engine
from src.document_store import DocumentStore
from src.document_uploads import (
    ActionForbidden, DocumentNotFound, IdempotencyConflict, KnowledgeContextChanged,
    SessionUnauthorized, StoredObjectMissing, UploadForbidden, UploadRequest,
    VersionUploadRequest, claim_upload, claim_version_upload, finish_upload,
)
from src.knowledge_auth import (
    ChunkAuthorizationRef, list_authorized_publications, verify_query_chunks,
)
from src.main import app
from src.object_storage import prepare_pdf
from src.passwords import hash_password
from src.rate_limit import get_login_limiter
from src.settings import settings

pytestmark = pytest.mark.skipif(
    os.getenv("RUN_POSTGRES_TESTS") != "1",
    reason="需明確啟用 PostgreSQL 整合測試",
)

MODEL_SPEC_HASH = "8907de79dd1c0c60e7593f3cd6b628f43cd4318ffe535136f89a81d34096725d"


class FakeMinio:
    """記憶體內的合成 MinIO 替身，支援依物件鍵驗證與失敗注入。"""

    def __init__(self):
        self.objects: dict[str, bytes] = {}
        self.fail_next_put = False

    def put_object(self, bucket_name, object_name, data, length, content_type, part_size=None):
        if self.fail_next_put:
            self.fail_next_put = False
            raise OSError("synthetic put failure")
        self.objects[f"{bucket_name}/{object_name}"] = data.read(length)

    def stat_object(self, bucket_name, object_name):
        payload = self.objects.get(f"{bucket_name}/{object_name}")
        if payload is None:
            raise OSError("synthetic missing object")
        return type("Stat", (), {"size": len(payload), "etag": sha256(payload).hexdigest()})()

    def get_object(self, bucket_name, object_name):
        payload = self.objects.get(f"{bucket_name}/{object_name}")
        if payload is None:
            raise OSError("synthetic missing object")

        class Body:
            def __init__(self, raw: bytes):
                self._raw = raw
                self._offset = 0

            def read(self, n: int = -1):
                if n < 0:
                    chunk = self._raw[self._offset:]
                    self._offset = len(self._raw)
                    return chunk
                chunk = self._raw[self._offset:self._offset + n]
                self._offset += len(chunk)
                return chunk

            def close(self):
                return None

            def release_conn(self):
                return None

        return Body(payload)


def _create_verified_build_fixture(
    admin_conn,
    *,
    tenant_id: UUID,
    doc_id: UUID,
    ver_id: UUID,
    actor_id: UUID,
    chunk_text: str = "合成採購規範條文內容",
    hybrid: bool = True,
) -> UUID:
    """於測試 DB 建立受控解析完成與已對帳向量建置 fixture；hybrid=False 代表歷史 v1 dense-only。"""
    ver_row = admin_conn.execute(text("""
        SELECT storage_generation FROM public.document_versions
        WHERE tenant_id = :t AND document_id = :d AND id = :v
    """), {"t": str(tenant_id), "d": str(doc_id), "v": str(ver_id)}).mappings().one()
    gen = ver_row["storage_generation"]

    epochs = admin_conn.execute(text("""
        SELECT
            (SELECT auth_epoch FROM public.users WHERE id = :u) AS u_ep,
            (SELECT auth_epoch FROM public.tenants WHERE id = :t) AS t_ep,
            (SELECT auth_epoch FROM public.memberships WHERE tenant_id = :t AND user_id = :u) AS m_ep,
            (SELECT auth_epoch FROM public.documents WHERE tenant_id = :t AND id = :d) AS d_ep,
            (SELECT auth_epoch FROM public.document_user_acl WHERE tenant_id = :t AND document_id = :d AND user_id = :u) AS a_ep
    """), {"t": str(tenant_id), "u": str(actor_id), "d": str(doc_id)}).mappings().one()

    parse_job_row = admin_conn.execute(text("""
        SELECT id, status, completion_hash FROM public.document_index_jobs
        WHERE tenant_id = :t AND document_version_id = :v
    """), {"t": str(tenant_id), "v": str(ver_id)}).mappings().one()
    parse_job = parse_job_row["id"]

    content_hash = sha256(chunk_text.encode("utf-8")).hexdigest()
    if parse_job_row["status"] == "completed":
        completion_hash = parse_job_row["completion_hash"]
    else:
        completion_hash = sha256(f"parse-{ver_id}-{uuid4()}".encode()).hexdigest()
        broker_login = f"ib_test_{uuid4().hex[:8]}"
        broker_oid = int.from_bytes(uuid4().bytes[:4], "big") & 0x7FFFFFFF
        broker_binding = uuid4()

        admin_conn.execute(text("""
            INSERT INTO index_worker.broker_login_identities (login_name, login_oid, tenant_id, purpose)
            VALUES (:ln, :oid, :t, 'index_broker')
        """), {"ln": broker_login, "oid": broker_oid, "t": str(tenant_id)})
        admin_conn.execute(text("""
            INSERT INTO index_worker.broker_bindings (tenant_id, binding_id, login_name, login_oid, purpose, state)
            VALUES (:t, :bid, :ln, :oid, 'index_broker', 'active')
        """), {"t": str(tenant_id), "bid": str(broker_binding), "ln": broker_login, "oid": broker_oid})
        admin_conn.execute(text("""
            UPDATE public.document_index_jobs
            SET status = 'completed', attempt_count = 1,
                lease_token = :lt, lease_generation = :lg,
                lease_expires_at = clock_timestamp() + interval '5 minutes',
                lease_binding_id = :lb, completion_hash = :ch
            WHERE id = :jid AND tenant_id = :t
        """), {
            "lt": str(uuid4()), "lg": str(gen), "lb": str(broker_binding),
            "ch": completion_hash, "jid": str(parse_job), "t": str(tenant_id),
        })

    existing_chunk = admin_conn.execute(text("""
        SELECT 1 FROM public.document_chunks
        WHERE tenant_id = :t AND document_version_id = :v AND chunk_index = 0
    """), {"t": str(tenant_id), "v": str(ver_id)}).first()
    if existing_chunk is None:
        admin_conn.execute(text("""
            INSERT INTO public.document_chunks
                (tenant_id, document_id, document_version_id, generation, chunk_index,
                 page_start, page_end, content, content_hash, parser_version, chunker_version)
            VALUES (:t, :d, :v, :g, 0, 1, 1, :content, :chash, 'pdf-v1', 'chunk-v1')
        """), {
            "t": str(tenant_id), "d": str(doc_id), "v": str(ver_id), "g": str(gen),
            "content": chunk_text, "chash": content_hash,
        })

    grant_id = uuid4()
    job_id = uuid4()
    build_id = uuid4()
    lease_id = uuid4()
    lease_token = uuid4()
    manifest_id = uuid4()
    point_id = uuid4()
    binding_id = uuid4()
    login_role = f"vw_test_{uuid4().hex[:8]}"

    # 計算目前此 job 的下一個 attempt_number（支援同版 rebuild）
    prev_vjob = admin_conn.execute(text("""
        SELECT id, grant_id FROM vector_index.jobs
        WHERE tenant_id = :t AND grant_id IN (
            SELECT id FROM vector_index.grants WHERE tenant_id = :t AND source_parse_job_id = :pj
        )
        LIMIT 1
    """), {"t": str(tenant_id), "pj": str(parse_job)}).mappings().first()

    kind = "initial" if prev_vjob is None else "rebuild"
    admin_conn.execute(text("""
        INSERT INTO vector_index.grants
            (tenant_id, id, request_id, kind, source_parse_job_id, version_id,
             source_completion_hash, model_spec_hash,
             user_epoch, tenant_epoch, membership_epoch, document_epoch, acl_epoch)
        VALUES (:t, :gid, :rid, :kind, :pj, :v, :ch, :mh, :ue, :te, :me, :de, :ae)
    """), {
        "t": str(tenant_id), "gid": str(grant_id), "rid": str(uuid4()), "kind": kind,
        "pj": str(parse_job), "v": str(ver_id), "ch": completion_hash, "mh": MODEL_SPEC_HASH,
        "ue": epochs["u_ep"], "te": epochs["t_ep"], "me": epochs["m_ep"],
        "de": epochs["d_ep"], "ae": epochs["a_ep"],
    })
    admin_conn.execute(text("""
        INSERT INTO vector_index.jobs (tenant_id, id, grant_id, status)
        VALUES (:t, :jid, :gid, 'pending')
    """), {"t": str(tenant_id), "jid": str(job_id), "gid": str(grant_id)})
    admin_conn.execute(text("""
        INSERT INTO vector_index.admission (tenant_id, grant_id, job_id, issuer_name, issuer_oid)
        VALUES (:t, :gid, :jid, current_user, current_user::regrole)
    """), {"t": str(tenant_id), "gid": str(grant_id), "jid": str(job_id)})

    worker_oid = int.from_bytes(uuid4().bytes[:4], "big") & 0x7FFFFFFF
    admin_conn.execute(text("""
        INSERT INTO vector_index.worker_login_identities (login_name, login_oid, tenant_id, purpose)
        VALUES (:ln, :oid, :t, 'vector_worker')
    """), {"ln": login_role, "oid": worker_oid, "t": str(tenant_id)})
    admin_conn.execute(text("""
        INSERT INTO vector_index.worker_bindings (tenant_id, binding_id, login_name, login_oid, purpose, state)
        VALUES (:t, :bid, :ln, :oid, 'vector_worker', 'active')
    """), {"t": str(tenant_id), "bid": str(binding_id), "ln": login_role, "oid": worker_oid})
    admin_conn.execute(text("""
        INSERT INTO vector_index.builds (tenant_id, id, job_id, grant_id, source_generation, attempt_number, state)
        VALUES (:t, :bid, :jid, :gid, :g, 1, 'collecting')
    """), {"t": str(tenant_id), "bid": str(build_id), "jid": str(job_id), "gid": str(grant_id), "g": str(gen)})
    admin_conn.execute(text("""
        INSERT INTO vector_index.leases
            (tenant_id, lease_id, job_id, grant_id, build_id, lease_token, binding_id,
             source_generation, claim_nonce, attempt_number, expires_at, state)
        VALUES (:t, :lid, :jid, :gid, :bid, :tok, :bind, :g, :nonce, 1,
                clock_timestamp() + interval '5 minutes', 'active')
    """), {
        "t": str(tenant_id), "lid": str(lease_id), "jid": str(job_id), "gid": str(grant_id),
        "bid": str(build_id), "tok": str(lease_token), "bind": str(binding_id),
        "g": str(gen), "nonce": str(uuid4()),
    })

    # 以 DISABLE/ENABLE 僅在測試準備階段不破壞任何正式流程；改用合法狀態轉移：
    # builds: collecting -> frozen -> verified; jobs: pending -> completed (需 session_replication_role? 不，改用合法觸發器或測試僅需 builds=frozen->verified)
    # 檢查 0020/0021 protect_build/protect_jobs：我們用合法欄位更新：
    manifest_hash = sha256(f"manifest-{build_id}".encode()).hexdigest()
    admin_conn.execute(text("""
        UPDATE vector_index.jobs
        SET status = 'processing', attempt_count = 1,
            current_lease_id = :lid, current_build_id = :bid, updated_at = clock_timestamp()
        WHERE tenant_id = :t AND id = :jid
    """), {"t": str(tenant_id), "jid": str(job_id), "lid": str(lease_id), "bid": str(build_id)})
    admin_conn.execute(text("""
        UPDATE vector_index.builds
        SET state = 'frozen', frozen_at = clock_timestamp(), manifest_hash = :mfh
        WHERE tenant_id = :t AND id = :bid
    """), {"t": str(tenant_id), "bid": str(build_id), "mfh": manifest_hash})
    admin_conn.execute(text("""
        INSERT INTO vector_index.manifests
            (tenant_id, manifest_id, job_id, grant_id, build_id, lease_id, lease_token, binding_id,
             document_id, version_id, source_generation, model_spec_hash, source_completion_hash,
             manifest_hash, expected_point_count, parser_version, chunker_version, dimensions,
             profile_version, vocab_size)
        VALUES (:t, :mid, :jid, :gid, :bid, :lid, :tok, :bind, :d, :v, :g, :mh, :ch, :mfh, 1,
                'pdf-v1', 'chunk-v1', 1024, 'hybrid_v1', 250002)
    """), {
        "t": str(tenant_id), "mid": str(manifest_id), "jid": str(job_id), "gid": str(grant_id),
        "bid": str(build_id), "lid": str(lease_id), "tok": str(lease_token), "bind": str(binding_id),
        "d": str(doc_id), "v": str(ver_id), "g": str(gen), "mh": MODEL_SPEC_HASH,
        "ch": completion_hash, "mfh": manifest_hash,
    })
    import struct as _struct
    admin_conn.execute(text("""
        INSERT INTO vector_index.manifest_chunks
            (tenant_id, manifest_id, build_id, chunk_index,
             page_start, page_end, content_hash, point_id, vector_f32, sparse_indices, sparse_values_f32)
        VALUES (:t, :mid, :bid, 0, 1, 1, :chash, :pid, :vec, :sidx, :sval)
    """), {
        "t": str(tenant_id), "mid": str(manifest_id), "bid": str(build_id),
        "chash": content_hash, "pid": str(point_id), "vec": b"\x00" * 4096,
        "sidx": [10], "sval": _struct.pack("<f", 0.5),
    })
    admin_conn.execute(text("""
        UPDATE vector_index.builds SET state = 'verified', verified_at = clock_timestamp()
        WHERE tenant_id = :t AND id = :bid
    """), {"t": str(tenant_id), "bid": str(build_id)})
    admin_conn.execute(text("""
        UPDATE vector_index.leases
        SET state = 'completed', ended_at = clock_timestamp(), end_reason = 'completed'
        WHERE tenant_id = :t AND lease_id = :lid
    """), {"t": str(tenant_id), "lid": str(lease_id)})
    admin_conn.execute(text("""
        UPDATE vector_index.jobs
        SET status = 'completed', current_lease_id = NULL, current_build_id = NULL,
            completed_build_id = :bid, completed_at = clock_timestamp(), updated_at = clock_timestamp()
        WHERE tenant_id = :t AND id = :jid
    """), {"t": str(tenant_id), "jid": str(job_id), "bid": str(build_id)})

    if hybrid:
        admin_conn.execute(text("""
            INSERT INTO document_publication.hybrid_build_evidence
                (tenant_id, build_id, job_id, grant_id, document_id, version_id,
                 source_generation, source_completion_hash, model_spec_hash,
                 manifest_id, manifest_hash, expected_point_count)
            VALUES (:t, :bid, :jid, :gid, :d, :v, :g, :ch, :mh, :mid, :mfh, 1)
        """), {
            "t": str(tenant_id), "bid": str(build_id), "jid": str(job_id), "gid": str(grant_id),
            "d": str(doc_id), "v": str(ver_id), "g": str(gen), "ch": completion_hash,
            "mh": MODEL_SPEC_HASH, "mid": str(manifest_id), "mfh": manifest_hash,
        })

    return build_id


@pytest.fixture
def m2_04_env(monkeypatch):
    """建立含雙租戶、多角色與 agent_runtime 非超級使用者連線的隔離測試環境。"""
    runtime_role = f"agent_api_m204_{uuid4().hex[:10]}"
    runtime_pw = f"synthetic-{uuid4().hex}"
    runtime_url = make_url(str(engine.url)).set(username=runtime_role, password=runtime_pw)

    tenant_a, tenant_b = uuid4(), uuid4()
    owner_id, manager_id, viewer_id, outsider_id = (uuid4() for _ in range(4))
    owner_email = f"owner-{uuid4().hex[:8]}@example.invalid"
    manager_email = f"mgr-{uuid4().hex[:8]}@example.invalid"
    viewer_email = f"view-{uuid4().hex[:8]}@example.invalid"
    outsider_email = f"out-{uuid4().hex[:8]}@example.invalid"

    fake_minio = FakeMinio()
    monkeypatch.setattr(documents, "get_document_store", lambda: DocumentStore(fake_minio, "synthetic-bucket"))
    monkeypatch.setattr(settings, "jwt_signing_key", "synthetic-test-only-" * 3)
    app.dependency_overrides[get_login_limiter] = lambda: type("L", (), {"allow": lambda self, *_: True})()

    admin_conn = engine.connect()
    admin_conn.execution_options(isolation_level="AUTOCOMMIT")
    admin_conn.execute(text(f"CREATE ROLE {runtime_role} LOGIN PASSWORD '{runtime_pw}' IN ROLE agent_runtime"))
    runtime_engine = create_engine(runtime_url)

    def override_db():
        with Session(runtime_engine) as db:
            yield db

    app.dependency_overrides[get_db] = override_db

    try:
        admin_conn.execute(text("INSERT INTO tenants (id, name) VALUES (:id, '合成租戶A'), (:id2, '合成租戶B')"),
                           {"id": str(tenant_a), "id2": str(tenant_b)})
        pw_hash = hash_password("synthetic-password-123")
        for uid, email in (
            (owner_id, owner_email), (manager_id, manager_email),
            (viewer_id, viewer_email), (outsider_id, outsider_email),
        ):
            admin_conn.execute(text("INSERT INTO users (id, email, password_hash) VALUES (:id, :e, :p)"),
                               {"id": str(uid), "e": email, "p": pw_hash})
        admin_conn.execute(text("""
            INSERT INTO memberships (tenant_id, user_id, role) VALUES
                (:ta, :owner, 'staff'),
                (:ta, :mgr, 'manager'),
                (:ta, :view, 'viewer'),
                (:tb, :out, 'admin')
        """), {
            "ta": str(tenant_a), "tb": str(tenant_b),
            "owner": str(owner_id), "mgr": str(manager_id),
            "view": str(viewer_id), "out": str(outsider_id),
        })

        client = TestClient(app)

        def login(email: str, tenant: UUID) -> tuple[dict[str, str], UUID]:
            resp = client.post("/api/v1/auth/login", json={"email": email, "password": "synthetic-password-123"})
            assert resp.status_code == 200
            token = resp.json()["access_token"]
            me = client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {token}"})
            assert me.status_code == 200
            sess_row = admin_conn.execute(text("""
                SELECT id FROM public.sessions WHERE user_id = (SELECT id FROM users WHERE email = :e)
                ORDER BY created_at DESC LIMIT 1
            """), {"e": email}).mappings().one()
            return {"Authorization": f"Bearer {token}", "X-Tenant-ID": str(tenant)}, sess_row["id"]

        owner_h, owner_sess = login(owner_email, tenant_a)
        mgr_h, mgr_sess = login(manager_email, tenant_a)
        view_h, view_sess = login(viewer_email, tenant_a)
        out_h, out_sess = login(outsider_email, tenant_b)

        yield {
            "admin": admin_conn,
            "runtime_engine": runtime_engine,
            "runtime_role": runtime_role,
            "client": client,
            "minio": fake_minio,
            "tenant_a": tenant_a,
            "tenant_b": tenant_b,
            "owner": (owner_id, owner_h, owner_sess),
            "manager": (manager_id, mgr_h, mgr_sess),
            "viewer": (viewer_id, view_h, view_sess),
            "outsider": (outsider_id, out_h, out_sess),
        }
    finally:
        app.dependency_overrides.clear()
        runtime_engine.dispose()
        # 清理合成測試資料（不可變表僅測試環境以維護複製角色或直接保留至測試庫銷毀；此處清理非不可變表）
        admin_conn.execute(text(f"DROP ROLE IF EXISTS {runtime_role}"))
        admin_conn.close()


def test_a1_a2_version_upload_concurrency_recovery_and_isolation(m2_04_env):
    env = m2_04_env
    client = env["client"]
    admin = env["admin"]
    tenant_a, tenant_b = env["tenant_a"], env["tenant_b"]
    owner_id, owner_h, owner_sess = env["owner"]
    mgr_id, mgr_h, _ = env["manager"]
    view_id, view_h, _ = env["viewer"]
    _, out_h, _ = env["outsider"]

    # 1. 初次上傳文件 v1
    k_create = str(uuid4())
    pdf_v1 = b"%PDF-1.4\nsynthetic-v1-content"
    r1 = client.post(
        "/api/v1/documents",
        headers={**owner_h, "Idempotency-Key": k_create},
        data={"title": "合成 SOP 文件"},
        files={"file": ("v1.pdf", pdf_v1, "application/pdf")},
    )
    assert r1.status_code == 202
    doc_id = UUID(r1.json()["document_id"])
    ver1_id = UUID(r1.json()["version_id"])

    epoch_before = admin.execute(
        text("SELECT auth_epoch FROM public.documents WHERE id = :d"), {"d": str(doc_id)},
    ).scalar_one()

    # 2. A1：以原 create_document 鍵呼叫 /versions 必回 409；反之亦然
    r_cross_op = client.post(
        f"/api/v1/documents/{doc_id}/versions",
        headers={**owner_h, "Idempotency-Key": k_create},
        files={"file": ("v1.pdf", pdf_v1, "application/pdf")},
    )
    assert r_cross_op.status_code == 409

    # 3. A1：不可見／跨租戶／viewer 無 ACL 一律回 404 DOCUMENT_NOT_FOUND（禁止回 403 或洩漏他文件鍵）
    assert client.post(
        f"/api/v1/documents/{uuid4()}/versions",
        headers={**view_h, "Idempotency-Key": k_create},
        files={"file": ("v2.pdf", b"%PDF-1.4\nv2", "application/pdf")},
    ).status_code == 404
    assert client.post(
        f"/api/v1/documents/{doc_id}/versions",
        headers={**out_h, "Idempotency-Key": str(uuid4())},
        files={"file": ("v2.pdf", b"%PDF-1.4\nv2", "application/pdf")},
    ).status_code == 404

    # 授予 manager role ACL 後仍非 owner -> 403
    admin.execute(text("INSERT INTO document_acl (tenant_id, document_id, role) VALUES (:t, :d, 'manager')"),
                  {"t": str(tenant_a), "d": str(doc_id)})
    assert client.post(
        f"/api/v1/documents/{doc_id}/versions",
        headers={**mgr_h, "Idempotency-Key": str(uuid4())},
        files={"file": ("v2.pdf", b"%PDF-1.4\nv2", "application/pdf")},
    ).status_code == 403

    # 4. A1：同鍵併行上傳 v2，只會建立 1 版與 1 筆解析工作，重播回相同識別，且不推進 document auth_epoch
    k_v2 = str(uuid4())
    pdf_v2 = b"%PDF-1.4\nsynthetic-v2-content"
    barrier = Barrier(2)

    def post_v2():
        barrier.wait()
        return client.post(
            f"/api/v1/documents/{doc_id}/versions",
            headers={**owner_h, "Idempotency-Key": k_v2},
            files={"file": ("v2.pdf", pdf_v2, "application/pdf")},
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(post_v2)
        f2 = pool.submit(post_v2)
        res_a, res_b = f1.result(), f2.result()

    assert res_a.status_code == res_b.status_code == 202
    assert res_a.json() == res_b.json()
    assert res_a.json()["version"] == 2
    ver2_id = UUID(res_a.json()["version_id"])

    # 不同鍵即使位元組相同也可明確建立 v3
    k_v3 = str(uuid4())
    r3 = client.post(
        f"/api/v1/documents/{doc_id}/versions",
        headers={**owner_h, "Idempotency-Key": k_v3},
        files={"file": ("v3.pdf", pdf_v2, "application/pdf")},
    )
    assert r3.status_code == 202
    assert r3.json()["version"] == 3

    # 驗證原標題、current_version 與 auth_epoch 未被新版上傳改變
    doc_state = admin.execute(
        text("SELECT title, current_version, auth_epoch FROM public.documents WHERE id = :d"),
        {"d": str(doc_id)},
    ).mappings().one()
    assert doc_state["title"] == "合成 SOP 文件"
    assert doc_state["current_version"] is None
    assert doc_state["auth_epoch"] == epoch_before

    # 5. A2：先發布 v1，再測試未發布的 v4 在 PUT 失敗後仍可精準換鍵恢復！
    build1 = _create_verified_build_fixture(admin, tenant_id=tenant_a, doc_id=doc_id, ver_id=ver1_id, actor_id=owner_id)
    pub_resp = client.post(
        f"/api/v1/documents/{doc_id}/versions/{ver1_id}/publish",
        headers=owner_h,
        json={"build_id": str(build1), "expected_publication_revision": 0},
    )
    assert pub_resp.status_code == 200
    assert pub_resp.json()["publication_revision"] == 1

    # 已發布的 v1 絕對不可換鍵（傳入真實 attempt_id 亦必回 409）
    real_v1_attempt = admin.execute(text("""
        SELECT id FROM upload_recovery.attempts WHERE tenant_id = :t AND version_id = :v ORDER BY armed_at DESC LIMIT 1
    """), {"t": str(tenant_a), "v": str(ver1_id)}).scalar_one()
    with Session(env["runtime_engine"]) as db:
        with pytest.raises(IdempotencyConflict):
            claim_upload(db, UploadRequest(
                tenant_a, owner_id, owner_sess, UUID(k_create), "合成 SOP 文件", prepare_pdf(BytesIO(pdf_v1)),
            ), replace=real_v1_attempt)

    # A1 補充：反向跨端點（k_v2 送至 POST /documents -> 409）、同鍵異內容 -> 409、跨文件同鍵 -> 409
    assert client.post(
        "/api/v1/documents",
        headers={**owner_h, "Idempotency-Key": k_v2},
        data={"title": "合成 SOP 文件"},
        files={"file": ("v2.pdf", pdf_v2, "application/pdf")},
    ).status_code == 409
    assert client.post(
        f"/api/v1/documents/{doc_id}/versions",
        headers={**owner_h, "Idempotency-Key": k_v2},
        files={"file": ("v2.pdf", b"%PDF-1.4\ndifferent-bytes", "application/pdf")},
    ).status_code == 409
    r_doc2 = client.post(
        "/api/v1/documents",
        headers={**owner_h, "Idempotency-Key": str(uuid4())},
        data={"title": "另一份合成文件"},
        files={"file": ("d2.pdf", b"%PDF-1.4\ndoc2", "application/pdf")},
    )
    assert r_doc2.status_code == 202
    doc2_id = UUID(r_doc2.json()["document_id"])
    assert client.post(
        f"/api/v1/documents/{doc2_id}/versions",
        headers={**owner_h, "Idempotency-Key": k_v2},
        files={"file": ("v2.pdf", pdf_v2, "application/pdf")},
    ).status_code == 409

    # 未發布但已 stored 的 create_document (v1) 若物件遺失觸發 replace_attempt，亦保留 M2-01 503 StoredObjectMissing 契約
    k_stored_create = str(uuid4())
    r_stored_create = client.post(
        "/api/v1/documents",
        headers={**owner_h, "Idempotency-Key": k_stored_create},
        data={"title": "未發布已儲存文件"},
        files={"file": ("s1.pdf", pdf_v1, "application/pdf")},
    )
    assert r_stored_create.status_code == 202
    stored_create_attempt = admin.execute(text("""
        SELECT id FROM upload_recovery.attempts WHERE tenant_id = :t AND version_id = :v ORDER BY armed_at DESC LIMIT 1
    """), {"t": str(tenant_a), "v": UUID(r_stored_create.json()["version_id"])}).scalar_one()
    with Session(env["runtime_engine"]) as db:
        with pytest.raises(StoredObjectMissing):
            claim_upload(db, UploadRequest(
                tenant_a, owner_id, owner_sess, UUID(k_stored_create), "未發布已儲存文件", prepare_pdf(BytesIO(pdf_v1)),
            ), replace=stored_create_attempt)

    # 未發布但已 stored 的 v3 若儲存物件遺失觸發 replace_attempt，應保留 M2-01 503 StoredObjectMissing 契約
    real_v3_attempt = admin.execute(text("""
        SELECT id FROM upload_recovery.attempts WHERE tenant_id = :t AND version_id = :v ORDER BY armed_at DESC LIMIT 1
    """), {"t": str(tenant_a), "v": UUID(r3.json()["version_id"])}).scalar_one()
    with Session(env["runtime_engine"]) as db:
        with pytest.raises(StoredObjectMissing):
            claim_version_upload(db, VersionUploadRequest(
                tenant_a, owner_id, owner_sess, doc_id, UUID(k_v3), prepare_pdf(BytesIO(pdf_v2)),
            ), replace=real_v3_attempt)

    # 未發布的 v4：先預約並標記 PUT 失敗 (uncertain/failed)，即使文件已有 current_version=1 仍可換鍵恢復！
    k_v4 = UUID(int=uuid4().int)
    pdf_v4 = prepare_pdf(BytesIO(b"%PDF-1.4\nsynthetic-v4-recovery"))
    with Session(env["runtime_engine"]) as db:
        req4 = VersionUploadRequest(tenant_a, owner_id, owner_sess, doc_id, k_v4, pdf_v4)
        att1 = claim_version_upload(db, req4)
        assert att1.action == "put" and att1.version == 4
        finish_upload(db, req4, att1, verified=False)

        # 換鍵產生新 generation 與新 key
        att2 = claim_version_upload(db, req4, replace=att1.attempt_id)
        assert att2.action == "put" and att2.version == 4
        assert att2.generation != att1.generation
        assert att2.storage_key != att1.storage_key

        # 舊 generation 晚到 finish 必遭拒絕
        with pytest.raises(IdempotencyConflict):
            finish_upload(db, req4, att1, verified=True)

        finish_upload(db, req4, att2, verified=True)

    # A1：預約後、finish 前撤銷 direct ACL，finish 必拒且不寫入 index_auth_grant.accepted
    k_v5 = UUID(int=uuid4().int)
    pdf_v5 = prepare_pdf(BytesIO(b"%PDF-1.4\nsynthetic-v5-revoked"))
    with Session(env["runtime_engine"]) as db:
        req5 = VersionUploadRequest(tenant_a, owner_id, owner_sess, doc_id, k_v5, pdf_v5)
        att5 = claim_version_upload(db, req5)
    admin.execute(text("DELETE FROM document_user_acl WHERE tenant_id = :t AND document_id = :d AND user_id = :u"),
                  {"t": str(tenant_a), "d": str(doc_id), "u": str(owner_id)})
    with Session(env["runtime_engine"]) as db:
        with pytest.raises(IdempotencyConflict):
            finish_upload(db, req5, att5, verified=True)
    assert admin.execute(
        text("SELECT count(*) FROM index_auth_grant.accepted WHERE tenant_id = :t AND version_id = :v"),
        {"t": str(tenant_a), "v": str(att5.version_id)},
    ).scalar_one() == 0


def test_a3_a4_a5_publication_isolation_revocation_and_db_privileges(m2_04_env):
    env = m2_04_env
    client = env["client"]
    admin = env["admin"]
    tenant_a, tenant_b = env["tenant_a"], env["tenant_b"]
    owner_id, owner_h, owner_sess = env["owner"]
    mgr_id, mgr_h, mgr_sess = env["manager"]
    view_id, view_h, view_sess = env["viewer"]
    out_id, out_h, out_sess = env["outsider"]

    # 上傳 v1 與 v2
    r1 = client.post(
        "/api/v1/documents",
        headers={**owner_h, "Idempotency-Key": str(uuid4())},
        data={"title": "發布與查詢授權文件"},
        files={"file": ("v1.pdf", b"%PDF-1.4\nv1-text", "application/pdf")},
    )
    doc_id = UUID(r1.json()["document_id"])
    ver1_id = UUID(r1.json()["version_id"])

    r2 = client.post(
        f"/api/v1/documents/{doc_id}/versions",
        headers={**owner_h, "Idempotency-Key": str(uuid4())},
        files={"file": ("v2.pdf", b"%PDF-1.4\nv2-text", "application/pdf")},
    )
    ver2_id = UUID(r2.json()["version_id"])

    # 1. A3：歷史 v1 dense-only build（hybrid=False）不可發布，且 publishable_build_id 為 null
    dense_only_build = _create_verified_build_fixture(
        admin, tenant_id=tenant_a, doc_id=doc_id, ver_id=ver1_id, actor_id=owner_id,
        chunk_text="第一版核准內容", hybrid=False,
    )
    assert client.post(
        f"/api/v1/documents/{doc_id}/versions/{ver1_id}/publish",
        headers=owner_h,
        json={"build_id": str(dense_only_build), "expected_publication_revision": 0},
    ).status_code == 409

    # 2. A3：建立合法 Hybrid build（無病毒掃描收據，ADR 0007）
    hybrid_b1 = _create_verified_build_fixture(
        admin, tenant_id=tenant_a, doc_id=doc_id, ver_id=ver1_id, actor_id=owner_id,
        chunk_text="第一版核准內容", hybrid=True,
    )
    status_owner = client.get(f"/api/v1/documents/{doc_id}/status?version_id={ver1_id}", headers=owner_h).json()
    assert status_owner["publishable_build_id"] == str(hybrid_b1)
    assert status_owner["published_build_id"] is None
    assert status_owner["publication_revision"] == 0

    # 授予 manager role ACL：可見狀態但不可看 build ID、且無權探測 version_id (皆回 403)
    admin.execute(text("INSERT INTO document_acl (tenant_id, document_id, role) VALUES (:t, :d, 'manager')"),
                  {"t": str(tenant_a), "d": str(doc_id)})
    status_mgr = client.get(f"/api/v1/documents/{doc_id}/status?version_id={ver1_id}", headers=mgr_h).json()
    assert status_mgr["publishable_build_id"] is None
    assert status_mgr["published_build_id"] is None
    assert client.post(
        f"/api/v1/documents/{doc_id}/versions/{uuid4()}/publish",
        headers=mgr_h,
        json={"build_id": str(hybrid_b1), "expected_publication_revision": 0},
    ).status_code == 403

    # 3. A3：發布 v1 與 no-op 不推進 epoch
    pub1 = client.post(
        f"/api/v1/documents/{doc_id}/versions/{ver1_id}/publish",
        headers=owner_h,
        json={"build_id": str(hybrid_b1), "expected_publication_revision": 0},
    )
    assert pub1.status_code == 200
    assert pub1.json()["publication_revision"] == 1
    epoch_after_pub1 = admin.execute(text("SELECT auth_epoch FROM documents WHERE id = :d"), {"d": str(doc_id)}).scalar_one()

    # no-op 重播：revision=1 且同 version_id/build_id -> 200 且不推進 auth_epoch
    noop = client.post(
        f"/api/v1/documents/{doc_id}/versions/{ver1_id}/publish",
        headers=owner_h,
        json={"build_id": str(hybrid_b1), "expected_publication_revision": 1},
    )
    assert noop.status_code == 200
    assert noop.json()["publication_revision"] == 1
    assert admin.execute(text("SELECT auth_epoch FROM documents WHERE id = :d"), {"d": str(doc_id)}).scalar_one() == epoch_after_pub1

    # CAS 過期 revision -> 409
    assert client.post(
        f"/api/v1/documents/{doc_id}/versions/{ver1_id}/publish",
        headers=owner_h,
        json={"build_id": str(hybrid_b1), "expected_publication_revision": 0},
    ).status_code == 409

    # 4. A4：同步屏障測試「同版 rebuild 後在發布前撤銷 ACL」或競態
    hybrid_b1_rebuild = _create_verified_build_fixture(
        admin, tenant_id=tenant_a, doc_id=doc_id, ver_id=ver1_id, actor_id=owner_id,
        chunk_text="第一版核准內容", hybrid=True,
    )
    # 撤銷 owner 的 direct ACL 後重授（ABA）-> 舊 epoch 的 hybrid_b1_rebuild 必遭拒絕 409
    admin.execute(text("DELETE FROM document_user_acl WHERE tenant_id = :t AND document_id = :d AND user_id = :u"),
                  {"t": str(tenant_a), "d": str(doc_id), "u": str(owner_id)})
    admin.execute(text("INSERT INTO document_user_acl (tenant_id, document_id, user_id) VALUES (:t, :d, :u)"),
                  {"t": str(tenant_a), "d": str(doc_id), "u": str(owner_id)})
    assert client.post(
        f"/api/v1/documents/{doc_id}/versions/{ver1_id}/publish",
        headers=owner_h,
        json={"build_id": str(hybrid_b1_rebuild), "expected_publication_revision": 1},
    ).status_code == 409

    # 切換至 v2（新 epoch 下建立的 build）-> revision=2，且查詢授權介面只認 v2，排除 v1
    hybrid_b2 = _create_verified_build_fixture(
        admin, tenant_id=tenant_a, doc_id=doc_id, ver_id=ver2_id, actor_id=owner_id,
        chunk_text="第二版最新條文", hybrid=True,
    )
    pub2 = client.post(
        f"/api/v1/documents/{doc_id}/versions/{ver2_id}/publish",
        headers=owner_h,
        json={"build_id": str(hybrid_b2), "expected_publication_revision": 1},
    )
    assert pub2.status_code == 200
    assert pub2.json()["publication_revision"] == 2

    with Session(env["runtime_engine"]) as db:
        pubs = list_authorized_publications(db, tenant_a, mgr_id, mgr_sess)
        assert len(pubs) == 1
        assert pubs[0].version_id == ver2_id
        assert pubs[0].build_id == hybrid_b2
        assert pubs[0].publication_revision == 2

        # 舊版 v1 候選在 strict_all=False 被過濾、strict_all=True 回 KnowledgeContextChanged
        assert verify_query_chunks(
            db, tenant_a, mgr_id, mgr_sess,
            [ChunkAuthorizationRef(ver1_id, 0, hybrid_b1, 1)], strict_all=False,
        ) == []
        with pytest.raises(KnowledgeContextChanged):
            verify_query_chunks(
                db, tenant_a, mgr_id, mgr_sess,
                [ChunkAuthorizationRef(ver1_id, 0, hybrid_b1, 1)], strict_all=True,
            )

        # v2 正確通過核對並取回原文
        chunks = verify_query_chunks(
            db, tenant_a, mgr_id, mgr_sess,
            [ChunkAuthorizationRef(ver2_id, 0, hybrid_b2, 2)], strict_all=True,
        )
        assert len(chunks) == 1
        assert chunks[0].content == "第二版最新條文"

        # 5. A5：DB 權限閉包驗證：agent_runtime 不可直接讀敏感情資表或 SET ROLE
        for forbidden_sql in (
            "SELECT 1 FROM public.document_chunks",
            "SELECT 1 FROM public.document_storage_keys",
            "SELECT 1 FROM index_auth_grant.accepted",
            "SELECT 1 FROM vector_index.manifests",
            "SELECT 1 FROM document_publication.current_publications",
            "SELECT 1 FROM document_publication.hybrid_build_evidence",
            "SET ROLE agent_publication_owner",
        ):
            with pytest.raises(DBAPIError):
                db.execute(text(forbidden_sql))
            db.rollback()

    # 撤銷 manager role ACL 後，verify_query_chunks(strict_all=True) 立即封閉失敗
    admin.execute(text("DELETE FROM document_acl WHERE tenant_id = :t AND document_id = :d AND role = 'manager'"),
                  {"t": str(tenant_a), "d": str(doc_id)})
    with Session(env["runtime_engine"]) as db:
        assert list_authorized_publications(db, tenant_a, mgr_id, mgr_sess) == []
        with pytest.raises(KnowledgeContextChanged):
            verify_query_chunks(
                db, tenant_a, mgr_id, mgr_sess,
                [ChunkAuthorizationRef(ver2_id, 0, hybrid_b2, 2)], strict_all=True,
            )


def test_a4_a5_rebuild_barrier_revocation_and_point_id(m2_04_env):
    """驗證同版 rebuild 發布、同步屏障發布/查詢競態、錯配 point_id、失效身分與歷史 v1 隔離。"""
    env = m2_04_env
    client = env["client"]
    admin = env["admin"]
    tenant_a = env["tenant_a"]
    owner_id, owner_h, owner_sess = env["owner"]
    mgr_id, mgr_h, mgr_sess = env["manager"]

    r1 = client.post(
        "/api/v1/documents",
        headers={**owner_h, "Idempotency-Key": str(uuid4())},
        data={"title": "同版重建與競態測試"},
        files={"file": ("v1.pdf", b"%PDF-1.4\nrebuild-v1", "application/pdf")},
    )
    assert r1.status_code == 202
    doc_id = UUID(r1.json()["document_id"])
    ver1_id = UUID(r1.json()["version_id"])

    b1 = _create_verified_build_fixture(
        admin, tenant_id=tenant_a, doc_id=doc_id, ver_id=ver1_id, actor_id=owner_id,
        chunk_text="同版第一建置", hybrid=True,
    )
    assert client.post(
        f"/api/v1/documents/{doc_id}/versions/{ver1_id}/publish",
        headers=owner_h,
        json={"build_id": str(b1), "expected_publication_revision": 0},
    ).status_code == 200
    ep1 = admin.execute(text("SELECT auth_epoch FROM documents WHERE id = :d"), {"d": str(doc_id)}).scalar_one()

    # 1. A4：同版重建（在新 epoch 下建立 b1_rebuild），必須明確指定 b1_rebuild 才能發布並推進 revision & epoch
    b1_rebuild = _create_verified_build_fixture(
        admin, tenant_id=tenant_a, doc_id=doc_id, ver_id=ver1_id, actor_id=owner_id,
        chunk_text="同版第一建置", hybrid=True,
    )
    pub_rebuild = client.post(
        f"/api/v1/documents/{doc_id}/versions/{ver1_id}/publish",
        headers=owner_h,
        json={"build_id": str(b1_rebuild), "expected_publication_revision": 1},
    )
    assert pub_rebuild.status_code == 200
    assert pub_rebuild.json()["publication_revision"] == 2
    assert pub_rebuild.json()["build_id"] == str(b1_rebuild)
    ep2 = admin.execute(text("SELECT auth_epoch FROM documents WHERE id = :d"), {"d": str(doc_id)}).scalar_one()
    assert ep2 > ep1

    # 舊 build b1 遭排除，僅 b1_rebuild 可通過，且驗證 point_id 精確核對與錯配排除
    real_point_id = admin.execute(
        text("SELECT point_id FROM vector_index.manifest_chunks WHERE tenant_id = :t AND build_id = :b"),
        {"t": str(tenant_a), "b": str(b1_rebuild)},
    ).scalar_one()
    admin.execute(text("INSERT INTO document_acl (tenant_id, document_id, role) VALUES (:t, :d, 'manager')"),
                  {"t": str(tenant_a), "d": str(doc_id)})

    with Session(env["runtime_engine"]) as db:
        with pytest.raises(KnowledgeContextChanged):
            verify_query_chunks(db, tenant_a, mgr_id, mgr_sess, [ChunkAuthorizationRef(ver1_id, 0, b1, 1)], strict_all=True)

        # 正確 point_id 通過
        ok_chunks = verify_query_chunks(
            db, tenant_a, mgr_id, mgr_sess,
            [ChunkAuthorizationRef(ver1_id, 0, b1_rebuild, 2, point_id=real_point_id)], strict_all=True,
        )
        assert len(ok_chunks) == 1 and ok_chunks[0].point_id == real_point_id

        # 錯配 point_id 被排除 / strict_all=True 封閉失敗
        assert verify_query_chunks(
            db, tenant_a, mgr_id, mgr_sess,
            [ChunkAuthorizationRef(ver1_id, 0, b1_rebuild, 2, point_id=uuid4())], strict_all=False,
        ) == []
        with pytest.raises(KnowledgeContextChanged):
            verify_query_chunks(
                db, tenant_a, mgr_id, mgr_sess,
                [ChunkAuthorizationRef(ver1_id, 0, b1_rebuild, 2, point_id=uuid4())], strict_all=True,
            )

        # 重複 (version_id, chunk_index) 拒斥 (22023 -> DBAPIError)
        with pytest.raises(DBAPIError):
            verify_query_chunks(
                db, tenant_a, mgr_id, mgr_sess,
                [
                    ChunkAuthorizationRef(ver1_id, 0, b1_rebuild, 2),
                    ChunkAuthorizationRef(ver1_id, 0, b1_rebuild, 2),
                ],
                strict_all=False,
            )

    # 2. A4：同步屏障測試「並行 publish vs 撤銷 document_user_acl」
    b1_race = _create_verified_build_fixture(
        admin, tenant_id=tenant_a, doc_id=doc_id, ver_id=ver1_id, actor_id=owner_id,
        chunk_text="同版第一建置", hybrid=True,
    )
    race_barrier = Barrier(2)

    def run_publish():
        race_barrier.wait()
        return client.post(
            f"/api/v1/documents/{doc_id}/versions/{ver1_id}/publish",
            headers=owner_h,
            json={"build_id": str(b1_race), "expected_publication_revision": 2},
        )

    def run_revoke_owner_acl():
        race_barrier.wait()
        with engine.connect() as c:
            c.execution_options(isolation_level="AUTOCOMMIT")
            c.execute(text("DELETE FROM document_user_acl WHERE tenant_id = :t AND document_id = :d AND user_id = :u"),
                      {"t": str(tenant_a), "d": str(doc_id), "u": str(owner_id)})

    with ThreadPoolExecutor(max_workers=2) as pool:
        f_pub = pool.submit(run_publish)
        f_rev = pool.submit(run_revoke_owner_acl)
        pub_race_resp = f_pub.result()
        f_rev.result()

    # 無論哪一方先取得鎖：若撤權先提交，publish 必回 403/404/409 且 revision 維持 2；若發布先提交，rev=3
    assert pub_race_resp.status_code in (200, 403, 404, 409)
    final_rev = admin.execute(
        text("SELECT revision FROM document_publication.current_publications WHERE tenant_id = :t AND document_id = :d"),
        {"t": str(tenant_a), "d": str(doc_id)},
    ).scalar_one()
    assert final_rev == (3 if pub_race_resp.status_code == 200 else 2)

    # 3. A5：失效 session、撤銷 membership、停用 tenant、停權 user 一律拒絕查詢
    active_ref = [ChunkAuthorizationRef(ver1_id, 0, b1_rebuild if final_rev == 2 else b1_race, final_rev)]
    with Session(env["runtime_engine"]) as db:
        with pytest.raises(SessionUnauthorized):
            verify_query_chunks(db, tenant_a, mgr_id, uuid4(), active_ref, strict_all=True)

    admin.execute(text("DELETE FROM memberships WHERE tenant_id = :t AND user_id = :u"),
                  {"t": str(tenant_a), "u": str(mgr_id)})
    with Session(env["runtime_engine"]) as db:
        with pytest.raises(DocumentNotFound):
            verify_query_chunks(db, tenant_a, mgr_id, mgr_sess, active_ref, strict_all=True)

    admin.execute(text("UPDATE tenants SET status = 'suspended' WHERE id = :t"), {"t": str(tenant_a)})
    with Session(env["runtime_engine"]) as db:
        with pytest.raises(DocumentNotFound):
            verify_query_chunks(db, tenant_a, mgr_id, mgr_sess, active_ref, strict_all=True)
    admin.execute(text("UPDATE tenants SET status = 'active' WHERE id = :t"), {"t": str(tenant_a)})

    admin.execute(text("UPDATE users SET status = 'disabled' WHERE id = :u"), {"u": str(mgr_id)})
    with Session(env["runtime_engine"]) as db:
        with pytest.raises(SessionUnauthorized):
            verify_query_chunks(db, tenant_a, mgr_id, mgr_sess, active_ref, strict_all=True)
    admin.execute(text("UPDATE users SET status = 'active' WHERE id = :u"), {"u": str(mgr_id)})
    admin.execute(text("INSERT INTO memberships (tenant_id, user_id, role) VALUES (:t, :u, 'manager')"),
                  {"t": str(tenant_a), "u": str(mgr_id)})

    # 4. A5：歷史無 current_publications 的 documents.current_version 絕不可被查詢
    hist_doc = uuid4()
    hist_ver = uuid4()
    admin.execute(text("INSERT INTO documents (id, tenant_id, title, owner_id) VALUES (:d, :t, '歷史v1', :u)"),
                  {"d": str(hist_doc), "t": str(tenant_a), "u": str(owner_id)})
    admin.execute(text("""
        INSERT INTO document_versions
            (id, tenant_id, document_id, version, active_storage_key, sha256,
             storage_status, indexing_status, recovery_managed)
        VALUES (:v, :t, :d, 1, :k, :h, 'stored', 'ready', true)
    """), {"v": str(hist_ver), "t": str(tenant_a), "d": str(hist_doc),
           "k": f"{tenant_a}/{hist_doc}/{hist_ver}/{uuid4()}.pdf", "h": "b" * 64})
    admin.execute(text("UPDATE documents SET current_version = 1 WHERE id = :d"), {"d": str(hist_doc)})
    with Session(env["runtime_engine"]) as db:
        pub_ids = {p.document_id for p in list_authorized_publications(db, tenant_a, mgr_id, mgr_sess)}
        assert hist_doc not in pub_ids


def test_p2_acl_race_does_not_adopt_unlocked_acl_or_allow_precommit_revocation(m2_04_env):
    """重現並驗證 P2 ACL 競態修正：查詢不得採用掃描後才新增之未鎖定 ACL，亦不允許提交前撤權。"""
    env = m2_04_env
    client = env["client"]
    admin = env["admin"]
    tenant_a = env["tenant_a"]
    owner_id, owner_h, _ = env["owner"]
    mgr_id, _, mgr_sess = env["manager"]

    r1 = client.post(
        "/api/v1/documents",
        headers={**owner_h, "Idempotency-Key": str(uuid4())},
        data={"title": "P2 ACL 競態測試"},
        files={"file": ("v1.pdf", b"%PDF-1.4\np2-race", "application/pdf")},
    )
    assert r1.status_code == 202
    doc_id = UUID(r1.json()["document_id"])
    ver1_id = UUID(r1.json()["version_id"])

    b1 = _create_verified_build_fixture(
        admin, tenant_id=tenant_a, doc_id=doc_id, ver_id=ver1_id, actor_id=owner_id,
        chunk_text="機密條文內容", hybrid=True,
    )
    assert client.post(
        f"/api/v1/documents/{doc_id}/versions/{ver1_id}/publish",
        headers=owner_h,
        json={"build_id": str(b1), "expected_publication_revision": 0},
    ).status_code == 200

    # 情境一：T1 完成 document_acl 掃描（0 筆）後阻塞於 builds FOR SHARE；T2 插入新 ACL 並提交；
    # 修正後 T1 只認 L7/L8 實際鎖定之 allowed_doc_ids，絕不採用未鎖定之新 ACL，strict_all=False 回空、strict_all=True 拒斥。
    t2_conn = engine.connect()
    t2_tx = t2_conn.begin()
    t2_conn.execute(text("SELECT 1 FROM vector_index.builds WHERE tenant_id = :t AND id = :b FOR UPDATE"),
                    {"t": str(tenant_a), "b": str(b1)})

    t1_rows = {}

    def run_t1_after_insert():
        with Session(env["runtime_engine"]) as db:
            t1_rows["chunks"] = verify_query_chunks(
                db, tenant_a, mgr_id, mgr_sess,
                [ChunkAuthorizationRef(ver1_id, 0, b1, 1)], strict_all=False,
            )

    th = threading.Thread(target=run_t1_after_insert)
    th.start()
    blocked = 0
    for _ in range(50):
        blocked = t2_conn.execute(text("""
            SELECT count(*) FROM pg_stat_activity
            WHERE state = 'active' AND wait_event_type = 'Lock' AND query LIKE '%verify_query_chunks%'
        """)).scalar()
        if blocked:
            break
        time.sleep(0.05)
    assert blocked == 1
    t2_conn.execute(text("INSERT INTO public.document_acl (tenant_id, document_id, role) VALUES (:t, :d, 'manager')"),
                    {"t": str(tenant_a), "d": str(doc_id)})
    t2_tx.commit()
    t2_conn.close()
    th.join(timeout=5)
    assert t1_rows["chunks"] == []

    # 情境二：已有 ACL 時，T1 執行 verify_query_chunks 並於 commit 前持 FOR SHARE；
    # T3 嘗試於 T1 commit 前撤銷 ACL 必須被 T1 阻塞（NOWAIT 必失敗），確保撤權絕不會先於查詢提交而讓已撤權資料回傳。
    with Session(env["runtime_engine"]) as db:
        chunks = verify_query_chunks(
            db, tenant_a, mgr_id, mgr_sess,
            [ChunkAuthorizationRef(ver1_id, 0, b1, 1)], strict_all=True,
        )
        # verify_query_chunks 已於內部 commit()；另起交易直接呼叫 SQL 驗證交易提交前之鎖持有狀態
        assert len(chunks) == 1

    with Session(env["runtime_engine"]) as db_hold:
        held = db_hold.execute(text("""
            SELECT * FROM document_publication.verify_query_chunks(
                :t, :u, :s, :vs, :cs, :bs, :rs, true, NULL
            )
        """), {
            "t": tenant_a, "u": mgr_id, "s": mgr_sess,
            "vs": [ver1_id], "cs": [0], "bs": [b1], "rs": [1],
        }).mappings().all()
        assert len(held) == 1
        with engine.connect() as t3_conn:
            with t3_conn.begin():
                t3_conn.execute(text("SET LOCAL lock_timeout = '100ms'"))
                with pytest.raises(DBAPIError) as exc_info:
                    t3_conn.execute(
                        text("DELETE FROM public.document_acl WHERE tenant_id = :t AND document_id = :d AND role = 'manager'"),
                        {"t": str(tenant_a), "d": str(doc_id)},
                    )
                assert exc_info.value.orig.sqlstate == "55P03"
        db_hold.commit()

    # T1 commit 釋放鎖後，撤權 DELETE 可順利刪除 1 筆，且後續查詢立即因缺權限失敗
    with engine.begin() as revoke_conn:
        deleted = revoke_conn.execute(
            text("DELETE FROM public.document_acl WHERE tenant_id = :t AND document_id = :d AND role = 'manager'"),
            {"t": str(tenant_a), "d": str(doc_id)},
        )
        assert deleted.rowcount == 1
    with Session(env["runtime_engine"]) as db:
        with pytest.raises(KnowledgeContextChanged):
            verify_query_chunks(
                db, tenant_a, mgr_id, mgr_sess,
                [ChunkAuthorizationRef(ver1_id, 0, b1, 1)], strict_all=True,
            )

    # 情境三：對 list_authorized_publications 驗證相同競態邊界（掃描後新增未鎖定 ACL 不採用；commit 前撤權被 55P03 阻塞）
    t4_conn = engine.connect()
    t4_tx = t4_conn.begin()
    t4_conn.execute(
        text("SELECT 1 FROM document_publication.current_publications WHERE tenant_id = :t AND document_id = :d FOR UPDATE"),
        {"t": str(tenant_a), "d": str(doc_id)},
    )
    list_rows = {}

    def run_list_after_insert():
        with Session(env["runtime_engine"]) as db:
            list_rows["pubs"] = [p.document_id for p in list_authorized_publications(db, tenant_a, mgr_id, mgr_sess)]

    th_list = threading.Thread(target=run_list_after_insert)
    th_list.start()
    list_blocked = 0
    for _ in range(50):
        list_blocked = t4_conn.execute(text("""
            SELECT count(*) FROM pg_stat_activity
            WHERE state = 'active' AND wait_event_type = 'Lock' AND query LIKE '%list_authorized_publications%'
        """)).scalar()
        if list_blocked:
            break
        time.sleep(0.05)
    assert list_blocked == 1
    t4_conn.execute(
        text("INSERT INTO public.document_acl (tenant_id, document_id, role) VALUES (:t, :d, 'manager')"),
        {"t": str(tenant_a), "d": str(doc_id)},
    )
    t4_tx.commit()
    t4_conn.close()
    th_list.join(timeout=5)
    assert doc_id not in list_rows["pubs"]

    with Session(env["runtime_engine"]) as db_list_hold:
        listed = db_list_hold.execute(text("""
            SELECT document_id FROM document_publication.list_authorized_publications(:t, :u, :s)
        """), {"t": tenant_a, "u": mgr_id, "s": mgr_sess}).scalars().all()
        assert doc_id in listed
        with engine.connect() as t5_conn:
            with t5_conn.begin():
                t5_conn.execute(text("SET LOCAL lock_timeout = '100ms'"))
                with pytest.raises(DBAPIError) as list_exc:
                    t5_conn.execute(
                        text("DELETE FROM public.document_acl WHERE tenant_id = :t AND document_id = :d AND role = 'manager'"),
                        {"t": str(tenant_a), "d": str(doc_id)},
                    )
                assert list_exc.value.orig.sqlstate == "55P03"
        db_list_hold.commit()

    with engine.begin() as revoke_conn:
        deleted = revoke_conn.execute(
            text("DELETE FROM public.document_acl WHERE tenant_id = :t AND document_id = :d AND role = 'manager'"),
            {"t": str(tenant_a), "d": str(doc_id)},
        )
        assert deleted.rowcount == 1
    with Session(env["runtime_engine"]) as db:
        assert doc_id not in [p.document_id for p in list_authorized_publications(db, tenant_a, mgr_id, mgr_sess)]
