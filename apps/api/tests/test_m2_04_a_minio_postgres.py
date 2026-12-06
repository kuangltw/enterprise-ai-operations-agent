"""在真實 PostgreSQL 與真實 MinIO 驗證 M2-04-A 新版文件上傳及故障恢復（禁止 DELETE）。"""

import os
import secrets
import time
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from urllib.error import URLError
from urllib.request import urlopen
from uuid import UUID, uuid4

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory
from fastapi.testclient import TestClient
from minio import Minio
from minio.credentials import StaticProvider
from minio.minioadmin import MinioAdmin
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session
from urllib3 import PoolManager

from src import documents
from src.auth import get_db, get_signing_key
from src.db import engine
from src.document_store import DocumentStore
from src.document_uploads import (
    IdempotencyConflict,
    UploadRequest,
    VersionUploadRequest,
    claim_version_upload,
    finish_upload,
    store_document_upload,
    store_document_version_upload,
)
from src.object_storage import prepare_pdf, store_prepared_pdf, verify_stored_pdf
from src.passwords import hash_password
from src.rate_limit import get_login_limiter
from src.main import app
from tests.test_m2_04_a_postgres import _create_verified_build_fixture

pytestmark = pytest.mark.skipif(
    os.getenv("RUN_M2_04_MINIO_TESTS") != "1",
    reason="需要真實 PostgreSQL 與真實 MinIO（設定 RUN_M2_04_MINIO_TESTS=1）",
)


@pytest.fixture
def real_minio_bucket():
    """以合成管理帳號建立一次性 Bucket 與僅具讀寫權限的存取金鑰，並全程阻擋 DELETE。"""
    endpoint = os.environ["MINIO_ENDPOINT"]
    for _ in range(40):
        try:
            with urlopen(f"http://{endpoint}/minio/health/ready", timeout=1):
                break
        except (URLError, TimeoutError):
            time.sleep(0.5)
    else:
        pytest.fail("真實 MinIO 未就緒")

    requests: list[tuple[str, str]] = []

    class NoDeleteClient(PoolManager):
        """攔截並紀錄所有 S3 HTTP 請求；任何 DELETE 立即失敗以驗證不可變物件契約。"""

        def urlopen(self, method, url, *args, **kwargs):
            assert method.upper() != "DELETE", "MinIO 測試不得發送 HTTP DELETE"
            requests.append((method.upper(), url))
            return super().urlopen(method, url, *args, **kwargs)

    http = NoDeleteClient(retries=False)
    root_user = os.environ["MINIO_ROOT_USER"]
    root_password = os.environ["MINIO_ROOT_PASSWORD"]
    bootstrap = Minio(endpoint, access_key=root_user, secret_key=root_password, secure=False, http_client=http)
    admin = MinioAdmin(
        endpoint=endpoint,
        credentials=StaticProvider(root_user, root_password),
        secure=False,
        http_client=http,
    )
    bucket = f"m204a-{uuid4().hex}"
    bootstrap.make_bucket(bucket)
    access_key = f"m204a-{uuid4().hex}"
    secret_key = secrets.token_hex(24)
    admin.user_add(access_key, secret_key)
    admin.policy_add(
        bucket,
        policy={
            "Version": "2012-10-17",
            "Statement": [
                {
                    "Effect": "Allow",
                    "Action": ["s3:ListBucket", "s3:GetBucketLocation"],
                    "Resource": [f"arn:aws:s3:::{bucket}"],
                },
                {
                    "Effect": "Allow",
                    "Action": ["s3:GetObject", "s3:PutObject"],
                    "Resource": [f"arn:aws:s3:::{bucket}/*"],
                },
            ],
        },
    )
    admin.policy_set(bucket, user=access_key)
    client = Minio(endpoint, access_key=access_key, secret_key=secret_key, secure=False, http_client=http)
    return client, bucket, requests


def _alembic_script_head() -> str:
    """回傳程式碼中 Alembic 的唯一 head revision，避免測試寫死已過期的 schema 版本。"""
    api_root = Path(__file__).resolve().parents[1]
    config = Config(str(api_root / "alembic.ini"))
    config.set_main_option("script_location", str(api_root / "migrations"))
    return ScriptDirectory.from_config(config).get_current_head()


@pytest.fixture(scope="module")
def runtime_engine():
    """建立實際套用 agent_runtime 權限的 LOGIN 連線供 API 與上傳流程使用。

    資料庫必須已升級到 Alembic head：共用 helper（_create_verified_build_fixture）會寫入
    後續 migration 才有的欄位，固定在舊版本會使測試失效；因此改斷言等於 script head，
    不再寫死版本字串。
    """
    role_name = f"m204a_minio_rt_{uuid4().hex[:12]}"
    password = secrets.token_hex(24)
    with engine.begin() as conn:
        assert conn.scalar(text("SELECT version_num FROM alembic_version")) == _alembic_script_head()
        conn.exec_driver_sql(f"CREATE ROLE {role_name} LOGIN PASSWORD '{password}' IN ROLE agent_runtime")
    test_engine = create_engine(engine.url.set(username=role_name, password=password))
    try:
        yield test_engine
    finally:
        test_engine.dispose()
        with engine.begin() as conn:
            conn.exec_driver_sql(f"DROP ROLE IF EXISTS {role_name}")


def _seed_published_document(storage: Minio, bucket: str, runtime_engine) -> dict:
    """建立租戶、owner 使用者、已驗證 v1（含真實 MinIO 物件）及不可變已發布關聯。"""
    tenant_id = uuid4()
    user_id = uuid4()
    session_id = uuid4()
    email = f"{uuid4().hex}@example.invalid"
    password = "synthetic-password-123"
    with engine.begin() as conn:
        conn.execute(text("INSERT INTO tenants (id, name) VALUES (:id, '合成 MinIO 驗收租戶')"), {"id": tenant_id})
        conn.execute(
            text("INSERT INTO users (id, email, password_hash) VALUES (:id, :email, :hash)"),
            {"id": user_id, "email": email, "hash": hash_password(password)},
        )
        conn.execute(
            text("INSERT INTO memberships (tenant_id, user_id, role) VALUES (:tenant, :user, 'staff')"),
            {"tenant": tenant_id, "user": user_id},
        )
        conn.execute(
            text("INSERT INTO sessions (id, user_id, expires_at) VALUES (:id, :user, now() + interval '1 hour')"),
            {"id": session_id, "user": user_id},
        )

    v1_pdf = prepare_pdf(BytesIO(b"%PDF-1.4\n%v1-published\n%%EOF\n"))
    v1_request_id = uuid4()
    with Session(runtime_engine) as db:
        v1_attempt = store_document_upload(
            db,
            storage,
            bucket,
            UploadRequest(tenant_id, user_id, session_id, v1_request_id, "M2-04-A 基準文件", v1_pdf),
        )
        db.commit()

    with engine.begin() as conn:
        build_id = _create_verified_build_fixture(
            conn,
            tenant_id=tenant_id,
            doc_id=v1_attempt.document_id,
            ver_id=v1_attempt.version_id,
            actor_id=user_id,
        )

    with Session(runtime_engine) as db:
        db.execute(
            text("""
                SELECT *
                FROM document_publication.publish(:tenant, :user, :session, :doc, :ver, :build, 0)
            """),
            {
                "tenant": tenant_id,
                "user": user_id,
                "session": session_id,
                "doc": v1_attempt.document_id,
                "ver": v1_attempt.version_id,
                "build": build_id,
            },
        )
        db.commit()

    return {
        "tenant_id": tenant_id,
        "user_id": user_id,
        "session_id": session_id,
        "email": email,
        "password": password,
        "document_id": v1_attempt.document_id,
        "v1_version_id": v1_attempt.version_id,
        "v1_storage_key": v1_attempt.storage_key,
        "v1_pdf": v1_pdf,
        "v1_build_id": build_id,
    }


def _assert_v1_publication_untouched(seeded: dict, storage: Minio, bucket: str) -> None:
    """確認既有已發布 v1 的資料庫關聯與真實 MinIO 物件完全未受新版上傳影響。"""
    with engine.connect() as conn:
        doc_row = conn.execute(
            text("SELECT current_version FROM documents WHERE id = :doc AND tenant_id = :tenant"),
            {"doc": seeded["document_id"], "tenant": seeded["tenant_id"]},
        ).one()
        assert doc_row.current_version == 1

        pub_row = conn.execute(
            text("""
                SELECT version_id, version, build_id, revision
                FROM document_publication.current_publications
                WHERE tenant_id = :tenant AND document_id = :doc
            """),
            {"tenant": seeded["tenant_id"], "doc": seeded["document_id"]},
        ).one()
        assert pub_row.version_id == seeded["v1_version_id"]
        assert pub_row.version == 1
        assert pub_row.build_id == seeded["v1_build_id"]
        assert pub_row.revision == 1

        v1_row = conn.execute(
            text("SELECT storage_status, active_storage_key FROM document_versions WHERE id = :ver"),
            {"ver": seeded["v1_version_id"]},
        ).one()
        assert v1_row.storage_status == "stored"
        assert v1_row.active_storage_key == seeded["v1_storage_key"]

    assert verify_stored_pdf(
        storage,
        bucket,
        seeded["tenant_id"],
        seeded["document_id"],
        seeded["v1_version_id"],
        seeded["v1_storage_key"],
        seeded["v1_pdf"].sha256,
        seeded["v1_pdf"].size,
    )


def _read_minio_object(storage: Minio, bucket: str, key: str) -> bytes:
    """從真實 MinIO 讀回完整物件位元組並關閉回應連線。"""
    resp = storage.get_object(bucket, key)
    try:
        return resp.read()
    finally:
        resp.close()
        resp.release_conn()


def _configure_api_overrides(monkeypatch, runtime_engine, storage: Minio, bucket: str) -> None:
    """將 FastAPI 依賴導向真實 agent_runtime 資料庫與真實 MinIO DocumentStore。"""
    def override_db():
        with Session(runtime_engine) as db:
            yield db

    class SyntheticLimiter:
        def allow(self, *_):
            return True

    monkeypatch.setitem(app.dependency_overrides, get_db, override_db)
    monkeypatch.setitem(app.dependency_overrides, get_signing_key, lambda: "synthetic-test-only-" * 3)
    monkeypatch.setitem(app.dependency_overrides, get_login_limiter, SyntheticLimiter)
    monkeypatch.setattr(documents, "get_document_store", lambda: DocumentStore(storage, bucket))


def test_new_version_upload_with_existing_publication_real_minio_put_and_readback(
    monkeypatch, real_minio_bucket, runtime_engine
):
    """已有發布版本 v1 時上傳 v2：真實 PUT、完整讀回校驗通過，且 v1 發布關聯與物件不受影響。"""
    storage, bucket, requests = real_minio_bucket
    seeded = _seed_published_document(storage, bucket, runtime_engine)
    _configure_api_overrides(monkeypatch, runtime_engine, storage, bucket)

    v2_bytes = b"%PDF-1.4\n%v2-real-minio\n%%EOF\n" + b"\0" * (6 * 1024 * 1024)
    v2_sha = sha256(v2_bytes).hexdigest()
    idempotency_key = uuid4()
    requests.clear()

    with TestClient(app) as client:
        login = client.post(
            "/api/v1/auth/login",
            json={"email": seeded["email"], "password": seeded["password"]},
        )
        assert login.status_code == 200
        headers = {
            "Authorization": f"Bearer {login.json()['access_token']}",
            "X-Tenant-ID": str(seeded["tenant_id"]),
            "Idempotency-Key": str(idempotency_key),
        }
        res = client.post(
            f"/api/v1/documents/{seeded['document_id']}/versions",
            headers=headers,
            files={"file": ("v2.pdf", v2_bytes, "application/pdf")},
        )
        assert res.status_code == 202
        body = res.json()
        assert body["document_id"] == str(seeded["document_id"])
        assert body["version"] == 2
        v2_id = UUID(body["version_id"])

    with engine.connect() as conn:
        v2_row = conn.execute(
            text("""
                SELECT id, version, sha256, active_storage_key, storage_status
                FROM document_versions
                WHERE id = :ver AND tenant_id = :tenant
            """),
            {"ver": v2_id, "tenant": seeded["tenant_id"]},
        ).one()
        assert v2_row.version == 2
        assert v2_row.sha256 == v2_sha
        assert v2_row.storage_status == "stored"

    assert verify_stored_pdf(
        storage,
        bucket,
        seeded["tenant_id"],
        seeded["document_id"],
        v2_id,
        v2_row.active_storage_key,
        v2_sha,
        len(v2_bytes),
    )
    readback = _read_minio_object(storage, bucket, v2_row.active_storage_key)
    assert len(readback) == len(v2_bytes)
    assert sha256(readback).hexdigest() == v2_sha

    assert any(method == "PUT" for method, _ in requests)
    assert all(method != "DELETE" for method, _ in requests)
    _assert_v1_publication_untouched(seeded, storage, bucket)


def test_new_version_upload_lost_put_response_recovers_without_reput(real_minio_bucket, runtime_engine):
    """PUT 回覆遺失情境：MinIO 已落盤但未送出 finish_upload，同冪等鍵重試改走 verify 校驗並提交成功。"""
    storage, bucket, requests = real_minio_bucket
    seeded = _seed_published_document(storage, bucket, runtime_engine)

    v2_pdf = prepare_pdf(BytesIO(b"%PDF-1.4\n%v2-lost-put-response\n%%EOF\n"))
    req = VersionUploadRequest(
        seeded["tenant_id"],
        seeded["user_id"],
        seeded["session_id"],
        seeded["document_id"],
        uuid4(),
        v2_pdf,
    )

    with Session(runtime_engine) as db:
        attempt = claim_version_upload(db, req)
        db.commit()
        assert attempt.action == "put"
        assert attempt.version == 2
        # 真實 PUT 寫入 MinIO，但模擬回覆遺失未呼叫 finish_upload
        store_prepared_pdf(
            storage,
            bucket,
            seeded["tenant_id"],
            seeded["document_id"],
            attempt.version_id,
            v2_pdf,
            attempt.storage_key,
        )

    requests.clear()
    with Session(runtime_engine) as db:
        recovered = store_document_version_upload(db, storage, bucket, req)
        db.commit()

    assert recovered.version_id == attempt.version_id
    assert recovered.version == 2
    assert recovered.storage_key == attempt.storage_key
    # 重試對帳僅能校驗既有物件，不得重複 PUT 或發出 DELETE
    assert not any(method == "PUT" for method, _ in requests)
    assert all(method != "DELETE" for method, _ in requests)

    with engine.connect() as conn:
        v2_row = conn.execute(
            text("SELECT storage_status, active_storage_key FROM document_versions WHERE id = :ver"),
            {"ver": recovered.version_id},
        ).one()
        assert v2_row.storage_status == "stored"
        assert v2_row.active_storage_key == attempt.storage_key
        attempts = conn.execute(
            text("SELECT state FROM upload_recovery.attempts WHERE version_id = :ver"),
            {"ver": recovered.version_id},
        ).scalars().all()
        assert attempts == ["stored"]

    assert _read_minio_object(storage, bucket, attempt.storage_key) == v2_pdf.data
    _assert_v1_publication_untouched(seeded, storage, bucket)


def test_new_version_upload_delayed_put_on_retired_key_rejected_after_rotation(real_minio_bucket, runtime_engine):
    """延遲 PUT 情境：舊嘗試標記 uncertain 並換鍵完成 v2 後，遲到寫入舊鍵與重送 finish 必須被拒絕。"""
    storage, bucket, requests = real_minio_bucket
    seeded = _seed_published_document(storage, bucket, runtime_engine)

    v2_pdf = prepare_pdf(BytesIO(b"%PDF-1.4\n%v2-canonical-bytes\n%%EOF\n"))
    delayed_pdf = prepare_pdf(BytesIO(b"%PDF-1.4\n%v2-stale-delayed-put\n%%EOF\n"))
    req = VersionUploadRequest(
        seeded["tenant_id"],
        seeded["user_id"],
        seeded["session_id"],
        seeded["document_id"],
        uuid4(),
        v2_pdf,
    )

    with Session(runtime_engine) as db:
        attempt1 = claim_version_upload(db, req)
        db.commit()
        assert attempt1.action == "put"
        assert attempt1.version == 2

    with Session(runtime_engine) as db:
        finish_upload(db, req, attempt1, verified=False)
        db.commit()

    with Session(runtime_engine) as db:
        attempt2 = claim_version_upload(db, req, replace=attempt1.attempt_id)
        db.commit()
        assert attempt2.action == "put"
        assert attempt2.storage_key != attempt1.storage_key
        store_prepared_pdf(
            storage,
            bucket,
            seeded["tenant_id"],
            seeded["document_id"],
            attempt2.version_id,
            v2_pdf,
            attempt2.storage_key,
        )
        finish_upload(db, req, attempt2, verified=True)
        db.commit()

    # 模擬先前的延遲 PUT 終於寫入舊鍵 attempt1.storage_key，並嘗試提交 attempt1
    store_prepared_pdf(
        storage,
        bucket,
        seeded["tenant_id"],
        seeded["document_id"],
        attempt1.version_id,
        delayed_pdf,
        attempt1.storage_key,
    )
    with Session(runtime_engine) as db:
        with pytest.raises(IdempotencyConflict):
            finish_upload(db, req, attempt1, verified=True)

    with engine.connect() as conn:
        v2_row = conn.execute(
            text("SELECT storage_status, active_storage_key FROM document_versions WHERE id = :ver"),
            {"ver": attempt2.version_id},
        ).one()
        assert v2_row.storage_status == "stored"
        assert v2_row.active_storage_key == attempt2.storage_key

    assert _read_minio_object(storage, bucket, attempt2.storage_key) == v2_pdf.data
    assert all(method != "DELETE" for method, _ in requests)
    _assert_v1_publication_untouched(seeded, storage, bucket)


def test_new_version_upload_unknown_commit_result_reconciles_idempotently(
    monkeypatch, real_minio_bucket, runtime_engine
):
    """交易提交結果不明情境：後端已提交 v2 但回應遺失，同冪等鍵重送不應新建 v3 或重發 PUT。"""
    storage, bucket, requests = real_minio_bucket
    seeded = _seed_published_document(storage, bucket, runtime_engine)
    _configure_api_overrides(monkeypatch, runtime_engine, storage, bucket)

    v2_bytes = b"%PDF-1.4\n%v2-unknown-commit-result\n%%EOF\n"
    idempotency_key = uuid4()

    with TestClient(app) as client:
        login = client.post(
            "/api/v1/auth/login",
            json={"email": seeded["email"], "password": seeded["password"]},
        )
        assert login.status_code == 200
        headers = {
            "Authorization": f"Bearer {login.json()['access_token']}",
            "X-Tenant-ID": str(seeded["tenant_id"]),
            "Idempotency-Key": str(idempotency_key),
        }
        first = client.post(
            f"/api/v1/documents/{seeded['document_id']}/versions",
            headers=headers,
            files={"file": ("v2.pdf", v2_bytes, "application/pdf")},
        )
        assert first.status_code == 202
        first_body = first.json()

        # 清空請求紀錄後模擬用戶端因交易提交結果不明而重送同冪等鍵
        requests.clear()
        replay = client.post(
            f"/api/v1/documents/{seeded['document_id']}/versions",
            headers=headers,
            files={"file": ("v2.pdf", v2_bytes, "application/pdf")},
        )
        assert replay.status_code == 202
        assert replay.json() == first_body

    assert not any(method == "PUT" for method, _ in requests)
    assert all(method != "DELETE" for method, _ in requests)

    with engine.connect() as conn:
        versions = conn.execute(
            text("SELECT version, storage_status FROM document_versions WHERE document_id = :doc ORDER BY version"),
            {"doc": seeded["document_id"]},
        ).all()
        assert [(row.version, row.storage_status) for row in versions] == [(1, "stored"), (2, "stored")]

    _assert_v1_publication_untouched(seeded, storage, bucket)
