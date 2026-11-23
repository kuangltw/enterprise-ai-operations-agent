"""在一次性 PostgreSQL／MinIO 驗證上傳及 ACL，不執行物件刪除。"""

import os
import secrets
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from io import BytesIO
from threading import Event
from urllib.error import URLError
from urllib.request import urlopen
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from minio import Minio
from minio.error import S3Error
from minio.credentials import StaticProvider
from minio.minioadmin import MinioAdmin
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session
from urllib3 import PoolManager

from src import documents
from src.auth import get_db, get_signing_key
from src.db import engine
from src.document_store import DocumentStore
from src.document_uploads import (
    IdempotencyConflict, StoredObjectMissing, UploadForbidden, UploadRequest,
    claim_upload, finish_upload, store_document_upload,
)
from src.object_storage import prepare_pdf, reserve_pdf_key, store_prepared_pdf
from src.main import app
from src.passwords import hash_password
from src.rate_limit import get_login_limiter

pytestmark = pytest.mark.skipif(
    os.getenv("RUN_REGISTRY_UPLOAD_ISOLATED_TESTS") != "1",
    reason="需要明確啟用一次性 PostgreSQL／MinIO；測試物件不刪除",
)


@pytest.fixture
def isolated_bucket():
    """以合成管理帳號布建，API 僅拿到測試 Bucket 的讀寫權限。"""
    endpoint = os.environ["MINIO_ENDPOINT"]
    assert endpoint == "minio:9000"
    for _ in range(40):
        try:
            with urlopen(f"http://{endpoint}/minio/health/ready", timeout=1):
                break
        except (URLError, TimeoutError):
            time.sleep(0.5)
    else:
        pytest.fail("一次性 MinIO 未就緒")

    requests = []

    class NoDeleteClient(PoolManager):
        def urlopen(self, method, url, *args, **kwargs):
            assert method.upper() != "DELETE", "專項 CI 不得發送 HTTP DELETE"
            requests.append((method, url))
            return super().urlopen(method, url, *args, **kwargs)

    http = NoDeleteClient(retries=False)
    root = os.environ["MINIO_ROOT_USER"]
    credential = os.environ["MINIO_ROOT_PASSWORD"]
    bootstrap = Minio(endpoint, access_key=root, secret_key=credential, secure=False, http_client=http)
    admin = MinioAdmin(endpoint=endpoint, credentials=StaticProvider(root, credential),
                       secure=False, http_client=http)
    bucket = f"registry-{uuid4().hex}"
    bootstrap.make_bucket(bucket)
    access, credential = f"test-{uuid4().hex}", secrets.token_hex(24)
    admin.user_add(access, credential)
    admin.policy_add(bucket, policy={"Version": "2012-10-17", "Statement": [
        {"Effect": "Allow", "Action": ["s3:ListBucket", "s3:GetBucketLocation"],
         "Resource": [f"arn:aws:s3:::{bucket}"]},
        {"Effect": "Allow", "Action": ["s3:GetObject", "s3:PutObject"],
         "Resource": [f"arn:aws:s3:::{bucket}/*"]},
    ]})
    admin.policy_set(bucket, user=access)
    return Minio(endpoint, access_key=access, secret_key=credential, secure=False, http_client=http), bucket, requests


@pytest.fixture(scope="module")
def runtime():
    """使用獨立 LOGIN 實際套用 0012 權限，管理連線只用於布建與查證。"""
    assert engine.url.host == "db" and engine.url.database == "registry_head"
    password = secrets.token_hex(24)
    with engine.begin() as db:
        assert db.scalar(text("SELECT version_num FROM alembic_version")) in (
            "0012_upload_recovery",
            "0015_index_auth_consume",
        )
        db.exec_driver_sql(f"CREATE ROLE recovery_ci LOGIN PASSWORD '{password}' IN ROLE agent_runtime")
    test_engine = create_engine(engine.url.set(username="recovery_ci", password=password))
    yield test_engine
    test_engine.dispose()


@pytest.fixture
def upload_request(runtime):
    tenant, user = uuid4(), uuid4()
    email, password = f"{uuid4().hex}@example.invalid", "synthetic-password-123"
    session = uuid4()
    with engine.begin() as connection:
        connection.execute(text("INSERT INTO tenants (id, name) VALUES (:id, '合成租戶')"), {"id": tenant})
        connection.execute(text("INSERT INTO users (id, email, password_hash) VALUES (:id, :email, :hash)"),
                           {"id": user, "email": email, "hash": hash_password(password)})
        connection.execute(text("INSERT INTO memberships (tenant_id, user_id, role) VALUES (:tenant, :user, 'staff')"),
                           {"tenant": tenant, "user": user})
        connection.execute(text("""
            INSERT INTO sessions (id, user_id, expires_at) VALUES (:id, :user, now()+interval '1 hour')
        """), {"id": session, "user": user})
    pdf = prepare_pdf(BytesIO(b"%PDF-1.4\n%%EOF\n"))
    return UploadRequest(tenant, user, session, uuid4(), "SOP", pdf), email, password


def get_state(request):
    """由獨立管理連線查證提交的版本、世代、所有嘗試及索引工作。"""
    with engine.connect() as db:
        version = db.execute(text("""
            SELECT id, document_id, version, sha256, idempotency_key,
                   active_storage_key AS storage_key, storage_status
            FROM document_versions WHERE tenant_id=:tenant AND idempotency_key=:request
        """), {"tenant": request.tenant_id, "request": request.request_id}).one()
        attempts = db.execute(text("""
            SELECT a.id, a.storage_key, a.state, k.state FROM upload_recovery.attempts a
            JOIN document_storage_keys k ON (a.namespace,a.storage_key)=(k.namespace,k.storage_key)
            WHERE a.version_id=:version ORDER BY a.armed_at
        """), {"version": version.id}).all()
        jobs = db.scalar(text("SELECT count(*) FROM document_index_jobs WHERE document_version_id=:version"),
                         {"version": version.id})
    return version, attempts, jobs


def revoke_acl(request, document_id):
    with engine.begin() as db:
        db.execute(text("DELETE FROM document_user_acl WHERE tenant_id=:tenant AND document_id=:doc"),
                   {"tenant": request.tenant_id, "doc": document_id})


def test_pdf_upload_retry_and_acl_revocation_with_registry(monkeypatch, isolated_bucket, runtime, upload_request):
    storage, bucket, requests = isolated_bucket
    request, email, password = upload_request

    def override_db():
        with Session(runtime) as db:
            yield db

    class SyntheticLimiter:
        def allow(self, *_):
            return True

    monkeypatch.setitem(app.dependency_overrides, get_db, override_db)
    monkeypatch.setitem(app.dependency_overrides, get_signing_key, lambda: "synthetic-test-only-" * 3)
    monkeypatch.setitem(app.dependency_overrides, get_login_limiter, SyntheticLimiter)
    monkeypatch.setattr(documents, "get_document_store", lambda: DocumentStore(storage, bucket))
    requests.clear()
    with TestClient(app) as client:
        login = client.post("/api/v1/auth/login", json={"email": email, "password": password})
        assert login.status_code == 200
        headers = {"Authorization": f"Bearer {login.json()['access_token']}",
                   "X-Tenant-ID": str(request.tenant_id), "Idempotency-Key": str(request.request_id)}
        # 超過 SDK 預設分段大小，仍必須成功執行單一 PUT。
        payload = request.pdf.data + b"\0" * (6 * 1024 * 1024)
        files = {"file": ("sop.pdf", payload, "application/pdf")}
        accepted = client.post("/api/v1/documents", headers=headers, files=files, data={"title": request.title})
        assert accepted.status_code == 202, accepted.text
        retry = client.post("/api/v1/documents", headers=headers, files=files, data={"title": request.title})
        assert retry.status_code == 202 and retry.json() == accepted.json()
        version, attempts, jobs = get_state(request)
        assert str(version.id) == accepted.json()["version_id"]
        assert (version.storage_status, len(attempts), jobs) == ("stored", 1, 1)
        assert attempts[0][2:] == ("stored", "live")
        assert [method for method, _ in requests].count("PUT") == 1
        assert not any("?uploads" in url for _, url in requests)
        revoke_acl(request, version.document_id)
        revoked = client.post("/api/v1/documents", headers=headers, files=files, data={"title": request.title})
        assert revoked.status_code == 409


class FailedPut:
    """模擬 PUT 未寫入與回應丟失，GET 始終對真實 MinIO 查證。"""

    def __init__(self, storage, *, write_first):
        self.storage = storage
        self.write_first = write_first
        self.get_object = storage.get_object

    def put_object(self, **kwargs):
        if self.write_first:
            self.storage.put_object(**kwargs)
        raise OSError("合成 PUT 回應遺失")


@pytest.mark.parametrize("write_first", [False, True])
def test_failed_or_ambiguous_put_recovery(runtime, isolated_bucket, upload_request, write_first):
    storage, bucket, _ = isolated_bucket
    request, *_ = upload_request
    with Session(runtime) as db:
        failing = FailedPut(storage, write_first=write_first)
        if write_first:
            store_document_upload(db, failing, bucket, request)
        else:
            with pytest.raises(OSError):
                store_document_upload(db, failing, bucket, request)
        original, attempts, jobs = get_state(request)
        expected = ("stored", "stored", 1) if write_first else ("failed", "uncertain", 0)
        assert (original.storage_status, attempts[0][2], jobs) == expected
        result = store_document_upload(db, storage, bucket, request)
        assert result.version_id == original.id
    version, attempts, jobs = get_state(request)
    assert version[:5] == original[:5]
    assert (version.storage_status, jobs) == ("stored", 1)
    assert attempts[-1][2:] == ("stored", "live")
    if not write_first:
        assert version.storage_key != original.storage_key
        assert attempts[0][2:] == ("waiting_fence", "retired")
    else:
        assert len(attempts) == 1


@pytest.mark.parametrize("action", ["rotate", "revoke"])
def test_delayed_put_cannot_complete_after_rotation_or_acl_revocation(
    runtime, isolated_bucket, upload_request, action,
):
    storage, bucket, _ = isolated_bucket
    request, *_ = upload_request
    started, release = Event(), Event()

    class DelayedPut:
        get_object = storage.get_object

        def put_object(self, **kwargs):
            started.set()
            assert release.wait(10)
            return storage.put_object(**kwargs)

    def first():
        with Session(runtime) as db:
            return store_document_upload(db, DelayedPut(), bucket, request)

    with ThreadPoolExecutor(max_workers=1) as worker:
        pending = worker.submit(first)
        try:
            assert started.wait(10)
            version, attempts, _ = get_state(request)
            if action == "rotate":
                with Session(runtime) as db, pytest.raises(StoredObjectMissing):
                    store_document_upload(db, storage, bucket, request)
                with engine.begin() as db:
                    db.execute(text("UPDATE upload_recovery.attempts SET armed_at=now()-interval '3 minutes' WHERE id=:id"),
                               {"id": attempts[0].id})
                with Session(runtime) as db:
                    replacement = store_document_upload(db, storage, bucket, request)
                assert replacement.storage_key != version.storage_key
            else:
                revoke_acl(request, version.document_id)
        finally:
            release.set()
        with pytest.raises(IdempotencyConflict):
            pending.result(timeout=10)
    version, attempts, jobs = get_state(request)
    assert jobs == (1 if action == "rotate" else 0)
    assert attempts[0][2:] == (("waiting_fence", "retired") if action == "rotate" else ("armed", "live"))


def test_rotation_rolls_back_on_transaction_failure(runtime, upload_request, monkeypatch):
    request, *_ = upload_request
    with Session(runtime) as db:
        old = claim_upload(db, request)
        finish_upload(db, request, old, verified=False)
    before = get_state(request)
    with Session(runtime) as db:
        def fail_commit():
            raise OSError("合成換鍵交易失敗")
        monkeypatch.setattr(db, "commit", fail_commit)
        with pytest.raises(OSError):
            claim_upload(db, request, replace=old.attempt_id)
    assert get_state(request) == before
    with engine.connect() as db:
        assert db.scalar(text("SELECT count(*) FROM document_storage_keys WHERE document_version_id=:v"),
                         {"v": old.version_id}) == 1


def test_old_statements_and_wrong_scope_are_rejected(runtime, upload_request):
    request, *_ = upload_request
    with Session(runtime) as db:
        old = claim_upload(db, request)
        with pytest.raises(UploadForbidden):
            claim_upload(db, replace(request, tenant_id=uuid4()))
        with pytest.raises(IdempotencyConflict):
            claim_upload(db, replace(request, title="另一標題"))
        for statement in (
            "SELECT active_storage_key FROM document_versions WHERE tenant_id=:tenant",
            "UPDATE document_versions SET storage_status='stored' WHERE tenant_id=:tenant",
            "INSERT INTO document_index_jobs (tenant_id,document_version_id) VALUES (:tenant,:version)",
            "SET ROLE agent_upload_owner",
        ):
            with pytest.raises(DBAPIError) as error:
                db.execute(text(statement), {"tenant": request.tenant_id,
                                             "request": request.request_id, "version": old.version_id})
            assert error.value.orig.sqlstate == "42501"
            db.rollback()
    with Session(engine) as db, pytest.raises(StoredObjectMissing):
        claim_upload(db, request)
    # 原 0011 uploader 的 SQL 即使持有舊管理登入，也無法讀取 0012 的新鍵。
    with engine.connect() as db, pytest.raises(DBAPIError) as old_sql:
        db.execute(text("SELECT storage_key FROM document_versions WHERE tenant_id=:tenant"),
                   {"tenant": request.tenant_id})
    assert old_sql.value.orig.sqlstate == "42703"


@pytest.mark.parametrize("phase", ["claim", "commit_before_finish", "commit_after_finish"])
def test_unknown_commit_is_reconciled_without_resending_put(runtime, isolated_bucket, upload_request, phase):
    storage, bucket, requests = isolated_bucket
    request, *_ = upload_request
    requests.clear()
    with Session(runtime) as db:
        commit = db.commit
        target = 1 if phase == "claim" else 2
        commits = 0

        def interrupted():
            nonlocal commits
            commits += 1
            if commits != target or phase != "commit_before_finish":
                commit()
            if commits == target:
                raise TimeoutError("合成 COMMIT 回應中斷")

        db.commit = interrupted
        with pytest.raises(TimeoutError):
            store_document_upload(db, storage, bucket, request)
    before = get_state(request)
    with Session(runtime) as db:
        if phase == "claim":
            with pytest.raises(StoredObjectMissing):
                store_document_upload(db, storage, bucket, request)
        else:
            result = store_document_upload(db, storage, bucket, request)
            assert result.version_id == before[0].id
    assert [method for method, _ in requests].count("PUT") == (0 if phase == "claim" else 1)
    assert get_state(request)[2] == (0 if phase == "claim" else 1)


def test_missing_stored_object_cannot_rotate(runtime, isolated_bucket, upload_request, monkeypatch):
    storage, bucket, requests = isolated_bucket
    request, *_ = upload_request
    with Session(runtime) as db:
        store_document_upload(db, storage, bucket, request)
        before = get_state(request)
        requests.clear()

        def missing(*args, **kwargs):
            raise S3Error(response=None, code="NoSuchKey", message="合成缺少物件",
                          resource=None, request_id=None, host_id=None)

        monkeypatch.setattr(storage, "get_object", missing)
        with pytest.raises(StoredObjectMissing):
            store_document_upload(db, storage, bucket, request)
    assert get_state(request) == before
    assert not any(method == "PUT" for method, _ in requests)


def test_existing_0011_rows_keep_keys_and_only_complete_legacy_replays(isolated_bucket):
    storage, bucket, requests = isolated_bucket
    tenant, actor, session = uuid4(), uuid4(), uuid4()
    pdf = prepare_pdf(BytesIO(b"%PDF-1.4\nlegacy\n%%EOF\n"))
    seeded = []
    with engine.begin() as db:
        assert db.scalar(text("SELECT version_num FROM alembic_version")) == "0011_document_key_registry"
        db.execute(text("INSERT INTO tenants (id,name) VALUES (:t,'合成租戶')"), {"t": tenant})
        db.execute(text("INSERT INTO users (id,email,password_hash) VALUES (:u,:email,'synthetic')"),
                   {"u": actor, "email": f"{actor}@example.invalid"})
        db.execute(text("INSERT INTO memberships (tenant_id,user_id,role) VALUES (:t,:u,'staff')"),
                   {"t": tenant, "u": actor})
        db.execute(text("INSERT INTO sessions (id,user_id,expires_at) VALUES (:s,:u,now()+interval '1 hour')"),
                   {"s": session, "u": actor})
        for status, has_job in (("stored", True), ("stored", False), ("failed", False)):
            doc, ver, idem = uuid4(), uuid4(), uuid4()
            key = reserve_pdf_key(tenant, doc, ver)
            args = {"t": tenant, "u": actor, "d": doc, "v": ver, "key": key, "idem": idem,
                    "digest": pdf.sha256, "status": status}
            db.execute(text("INSERT INTO documents (id,tenant_id,title,owner_id) VALUES (:d,:t,'legacy',:u)"), args)
            db.execute(text("""
                INSERT INTO document_versions (id,tenant_id,document_id,version,storage_key,sha256,
                                               idempotency_key,storage_status)
                VALUES (:v,:t,:d,1,:key,:digest,:idem,:status)
            """), args)
            db.execute(text("INSERT INTO document_user_acl (tenant_id,document_id,user_id) VALUES (:t,:d,:u)"), args)
            if has_job:
                db.execute(text("INSERT INTO document_index_jobs (tenant_id,document_version_id) VALUES (:t,:v)"), args)
            seeded.append((UploadRequest(tenant, actor, session, idem, "legacy", pdf), doc, ver, key, status, has_job))
    for _, doc, ver, key, status, _ in seeded:
        if status == "stored":
            store_prepared_pdf(storage, bucket, tenant, doc, ver, pdf, key)
    command.upgrade(Config("alembic.ini"), "0012_upload_recovery")
    password = secrets.token_hex(24)
    with engine.begin() as db:
        db.exec_driver_sql(f"CREATE ROLE recovery_legacy_ci LOGIN PASSWORD '{password}' IN ROLE agent_runtime")
    login = create_engine(engine.url.set(username="recovery_legacy_ci", password=password))
    requests.clear()
    try:
        with Session(login) as db:
            for request, _, ver, key, status, has_job in seeded:
                if has_job:
                    result = store_document_upload(db, storage, bucket, request)
                    assert (result.version_id, result.storage_key) == (ver, key)
                else:
                    with pytest.raises(StoredObjectMissing):
                        store_document_upload(db, storage, bucket, request)
                row, attempts, jobs = get_state(request)
                assert (row.storage_key, row.storage_status, attempts, jobs) == (key, status, [], int(has_job))
    finally:
        login.dispose()
    assert not any(method == "PUT" for method, _ in requests)
