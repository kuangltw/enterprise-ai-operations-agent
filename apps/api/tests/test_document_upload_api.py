"""文件上傳的 HTTP 契約與請求邊界。"""

from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import DBAPIError

from src import documents
from src.auth import Principal, get_current_user, get_db, get_signing_key
from src.document_store import DocumentStore, DocumentStoreUnavailable
from src.main import app
from src.tenant_context import TenantContext, get_tenant_context

PATH = "/api/v1/documents"


@pytest.fixture
def upload_client(monkeypatch):
    tenant_id, user_id = uuid4(), uuid4()
    monkeypatch.setitem(app.dependency_overrides, get_db, lambda: None)
    monkeypatch.setitem(app.dependency_overrides, get_tenant_context,
                        lambda: TenantContext(tenant_id, user_id, "合成租戶", "staff"))
    monkeypatch.setitem(app.dependency_overrides, get_current_user,
                        lambda: Principal(user_id, uuid4(), "synthetic@example.invalid"))

    def unavailable():
        raise DocumentStoreUnavailable("合成測試環境無儲存設定")

    monkeypatch.setattr(documents, "get_document_store", unavailable)
    with TestClient(app) as client:
        yield client, {"Idempotency-Key": str(uuid4())}


def test_upload_openapi_declares_multipart_and_security():
    schema = app.openapi()["paths"][PATH]["post"]
    assert set(schema["requestBody"]["content"]) == {"multipart/form-data"}
    assert {p["name"] for p in schema["parameters"]} == {"X-Tenant-ID", "Idempotency-Key"}
    assert {"HTTPBearer": []} in schema["security"]
    assert {"202", "401", "403", "404", "409", "413", "415", "422", "503"} <= schema["responses"].keys()


def test_upload_requires_authentication_before_parsing(monkeypatch):
    monkeypatch.setitem(app.dependency_overrides, get_signing_key,
                        lambda: "synthetic-test-only-" * 3)
    with TestClient(app) as client:
        response = client.post(PATH, headers={"Idempotency-Key": str(uuid4())})
    assert response.status_code == 401


@pytest.mark.parametrize(("fields", "filename", "payload", "expected"), [
    ({}, "sop.pdf", b"%PDF-1.4", 422),
    ({"title": "  "}, "sop.pdf", b"%PDF-1.4", 422),
    ({"title": "SOP"}, "sop.pdf", b"not a PDF", 415),
    ({"title": "SOP"}, "sop.pdf", b"%PDF-1.4", 503),
])
def test_upload_rejects_invalid_input_or_unconfigured_store(
    upload_client, fields, filename, payload, expected,
):
    client, headers = upload_client
    response = client.post(PATH, headers=headers, data=fields,
                           files={"file": (filename, payload, "application/pdf")})
    assert response.status_code == expected
    assert set(response.json()["error"]) == {"code", "message", "details", "trace_id"}


def test_upload_rejects_oversized_stream_without_content_length(upload_client, monkeypatch):
    client, headers = upload_client
    monkeypatch.setattr(documents, "_MAX_UPLOAD_BODY", 8)
    response = client.post(PATH, headers={
        **headers, "Content-Type": "multipart/form-data; boundary=upload",
    }, content=iter([b"12345", b"67890"]))
    assert response.status_code == 413


def test_upload_returns_503_without_database_error_details(upload_client, monkeypatch):
    client, headers = upload_client
    monkeypatch.setattr(documents, "get_document_store", lambda: DocumentStore(object(), "synthetic"))

    def fail_reservation(*args):
        raise DBAPIError("synthetic query", {}, Exception("synthetic database detail"))

    monkeypatch.setattr(documents, "store_document_upload", fail_reservation)
    response = client.post(PATH, headers=headers, data={"title": "合成文件"},
                           files={"file": ("sop.pdf", b"%PDF-1.4", "application/pdf")})
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "DOCUMENT_UPLOAD_UNAVAILABLE"
    assert "synthetic database detail" not in response.text


def test_m2_04_version_and_publish_openapi_contract():
    paths = app.openapi()["paths"]
    version_post = paths["/api/v1/documents/{document_id}/versions"]["post"]
    assert set(version_post["requestBody"]["content"]) == {"multipart/form-data"}
    assert {"X-Tenant-ID", "Idempotency-Key"} <= {p["name"] for p in version_post["parameters"]}
    assert {"HTTPBearer": []} in version_post["security"]
    assert {"202", "401", "403", "404", "409", "413", "415", "422", "503"} <= version_post["responses"].keys()

    publish_post = paths["/api/v1/documents/{document_id}/versions/{version_id}/publish"]["post"]
    assert set(publish_post["requestBody"]["content"]) == {"application/json"}
    assert {"200", "401", "403", "404", "409", "422", "503"} <= publish_post["responses"].keys()

    status_get = paths["/api/v1/documents/{document_id}/status"]["get"]
    assert "version_id" in {p["name"] for p in status_get["parameters"]}


@pytest.mark.parametrize("extra_field", ["title", "trusted", "scanned"])
def test_version_upload_rejects_extra_multipart_fields(upload_client, extra_field):
    client, headers = upload_client
    doc_id = uuid4()
    response = client.post(
        f"/api/v1/documents/{doc_id}/versions",
        headers=headers,
        data={extra_field: "true"},
        files={"file": ("sop.pdf", b"%PDF-1.4", "application/pdf")},
    )
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "VALIDATION_ERROR"


@pytest.mark.parametrize("payload", [
    {"build_id": str(uuid4()), "expected_publication_revision": 0, "trusted": True},
    {"build_id": str(uuid4()), "expected_publication_revision": 0, "scanned": True},
    {"build_id": str(uuid4()), "expected_publication_revision": -1},
    {"build_id": str(uuid4()), "expected_publication_revision": True},
    {"build_id": str(uuid4()), "expected_publication_revision": 9_223_372_036_854_775_808},
])
def test_publish_rejects_untrusted_source_policy_or_negative_revision(upload_client, payload):
    client, headers = upload_client
    response = client.post(
        f"/api/v1/documents/{uuid4()}/versions/{uuid4()}/publish",
        headers=headers,
        json=payload,
    )
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "VALIDATION_ERROR"

