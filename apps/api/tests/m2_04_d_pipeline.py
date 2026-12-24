"""M2-04-D 共用真實匯入流程（設計 §3）：D1 全鏈測試與 D2／D3 執行器共用。

職責：把 `corpus.json` 形狀的語料經「HTTP 上傳 → Docker 無網路 Parser → `accept_initial` → 真實 BGE-M3
Hybrid Worker → HTTP 發布」匯入，並提供經 HTTP 的 Search／Ask 用戶端（FastAPI app 搭配真實 agent_runtime
角色、真實 Qdrant、真實 Ollama）。

不變條件（設計 §3）：
- 除步驟 1（租戶、使用者、membership、ACL 的身分準備）與步驟 4（扮演可信登錄程式呼叫
  `vector_index.accept_initial`）外，**不得直接寫入任何工作、Chunk、build、完成或發布資料**；
  其餘資料庫讀取只用於唯讀確認。
- Worker 的 parser／chunker 版本取自真實解析產物，不使用 Worker 預設值，並斷言與預期一致。
- Search／Ask 的可見性完全由產品授權決定；本模組不計算可見集合（那是 `m2_04_d_scoring` 的 oracle）。
- 本機一次性容器與合成值；MinIO 禁止 DELETE。
"""

from __future__ import annotations

import io
import logging
import os
import secrets
import subprocess
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterator
from uuid import UUID, uuid4

from fastapi.testclient import TestClient
from minio import Minio
from minio.credentials import StaticProvider
from minio.minioadmin import MinioAdmin
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session
from urllib3 import PoolManager

from m2_04_d_scoring import IdMap, norm
from test_index_e2e_isolated import _make_pdf
from test_m2_04_b_postgres_qdrant import (
    _HYBRID_MANIFEST,
    _HYBRID_MODEL_DIR,
    _load_spec,
    _make_state_dir,
    _mint_ro_jwt,
    _mint_rw_jwt,
    _precreate_collection_as_admin,
)
from test_index_auth_consume_postgres import _create_service_login
from test_vector_worker_claim_postgres import _accept_job, _register_worker

from src import documents
from src.auth import get_db, get_signing_key
from src.document_index_worker import StorageConfig, create_index_engine, execute_configured_index_job
from src.document_store import DocumentStore
from src.index_systemd_embedding import SystemdEmbeddingDeployment
from src.knowledge_search import get_qdrant_search_store_factory
from src.knowledge_search import settings as search_settings
from src.main import app
from src.qdrant_vector_store import QdrantCollectionConfig, QdrantVectorStore
from src.rate_limit import get_login_limiter
from src.settings import settings as app_settings
from src.tokens import issue_access_token
from src.vector_index_worker import VectorIndexWorker

EXPECTED_PARSER_VERSION = "pypdf-7.1.0"
EXPECTED_CHUNKER_VERSION = "page-char-v1"
PARSER_IMAGE_TAG = "codex-m2-pdf-parser-test:latest"


def _env(*names: str, default: str | None = None) -> str:
    for n in names:
        v = os.environ.get(n)
        if v:
            return v
    if default is not None:
        return default
    raise RuntimeError(f"缺少環境變數（任一）：{'／'.join(names)}")


def _make_unicode_pdf(pages: list[str]) -> bytes:
    """中文頁面的最小 PDF：以 Identity-H 編碼加 ToUnicode 對照，字型不內嵌（只供抽取文字，不供顯示）。"""
    chars = sorted(set("".join(pages)))
    if any(not 0x20 <= ord(c) <= 0xFFFF for c in chars):
        raise ValueError("頁文字只接受基本平面的可列印字元")

    def stream(data: str) -> str:
        return f"<< /Length {len(data)} >>\nstream\n{data}\nendstream"

    # 規格限制每個 bfchar 區塊最多 100 筆。
    blocks = "\n".join(f"{len(part)} beginbfchar\n" + "\n".join(f"<{ord(c):04X}> <{ord(c):04X}>" for c in part) + "\nendbfchar"
                       for part in (chars[i:i + 100] for i in range(0, len(chars), 100)))
    cmap = ("/CIDInit /ProcSet findresource begin\n12 dict begin\nbegincmap\n/CMapName /Synthetic def\n/CMapType 2 def\n"
            f"1 begincodespacerange\n<0000> <FFFF>\nendcodespacerange\n{blocks}\nendcmap\nend\nend")
    kids = " ".join(f"{6 + 2 * i} 0 R" for i in range(len(pages)))
    objects = [
        "<< /Type /Catalog /Pages 2 0 R >>",
        f"<< /Type /Pages /Count {len(pages)} /Kids [{kids}] >>",
        "<< /Type /Font /Subtype /Type0 /BaseFont /Synthetic /Encoding /Identity-H /DescendantFonts [4 0 R] /ToUnicode 5 0 R >>",
        "<< /Type /Font /Subtype /CIDFontType2 /BaseFont /Synthetic /DW 1000 "
        "/CIDSystemInfo << /Registry (Adobe) /Ordering (Identity) /Supplement 0 >> >>",
        stream(cmap),
    ]
    for i, page in enumerate(pages):
        objects.append("<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 3 0 R >> >> "
                       f"/Contents {7 + 2 * i} 0 R >>")
        objects.append(stream(f"BT /F1 12 Tf 72 720 Td <{page.encode('utf-16-be').hex()}> Tj ET"))
    out, offsets = "%PDF-1.4\n", []
    for number, body in enumerate(objects, 1):
        offsets.append(len(out))
        out += f"{number} 0 obj\n{body}\nendobj\n"
    table = "".join(f"{offset:010d} 00000 n \n" for offset in offsets)
    size = len(objects) + 1
    return (f"{out}xref\n0 {size}\n0000000000 65535 f \n{table}"
            f"trailer\n<< /Size {size} /Root 1 0 R >>\nstartxref\n{len(out)}\n%%EOF\n").encode("ascii")


def make_pdf_for_pages(pages: list[str]) -> bytes:
    """每頁一行文字的最小 PDF；純 ASCII 沿用 M2-02 `_make_pdf`，含中文時改用 Unicode 對照。"""
    if all(0x20 <= ord(c) <= 0x7E for page in pages for c in page):
        return _make_pdf(pages)
    return _make_unicode_pdf(pages)


@dataclass
class VersionRes:
    version: int
    version_id: UUID
    parse_job_id: UUID | None = None
    vector_job_id: UUID | None = None
    build_id: UUID | None = None
    published: bool = False


@dataclass
class DocRes:
    doc_key: str
    document_id: UUID
    versions: dict[int, VersionRes] = field(default_factory=dict)


@dataclass
class TenantRes:
    key: str
    id: UUID
    broker_engine: Any = None
    writer_engine: Any = None
    storage_cfg: StorageConfig | None = None
    worker_role: str = ""
    collection: str = ""


@dataclass
class UserRes:
    key: str
    id: UUID
    tenant_key: str
    role: str
    session_id: UUID


class LogCapture:
    """擷取行程內所有 logger 的訊息（含 `knowledge_ask` trace），供零洩漏掃描。"""

    def __init__(self) -> None:
        self.lines: list[str] = []
        outer = self

        class _H(logging.Handler):
            def emit(self, record: logging.LogRecord) -> None:
                try:
                    outer.lines.append(record.getMessage())
                except Exception:  # noqa: BLE001
                    outer.lines.append("<unformattable log record>")

        self._h = _H(level=logging.DEBUG)
        self._prev = logging.getLogger().level

    def __enter__(self) -> "LogCapture":
        root = logging.getLogger()
        self._prev = root.level
        root.setLevel(logging.INFO)
        root.addHandler(self._h)
        return self

    def __exit__(self, *_a: Any) -> None:
        root = logging.getLogger()
        root.removeHandler(self._h)
        root.setLevel(self._prev)

    def mark(self) -> int:
        return len(self.lines)

    def text_since(self, mark: int) -> str:
        return "\n".join(self.lines[mark:])


class _NoDeletePool(PoolManager):
    def urlopen(self, method, url, *args, **kwargs):  # noqa: ANN001
        if method.upper() == "DELETE":
            raise AssertionError("D 驗收期間禁止 MinIO DELETE")
        return super().urlopen(method, url, *args, **kwargs)


def docker_context() -> str:
    return subprocess.run(["docker", "context", "show"], check=True, capture_output=True, text=True, timeout=10).stdout.strip()


def parser_image_id() -> str:
    out = subprocess.run(["docker", "image", "inspect", PARSER_IMAGE_TAG, "--format", "{{.Id}}"],
                         check=True, capture_output=True, text=True, timeout=20).stdout.strip()
    if not out.startswith("sha256:"):
        raise RuntimeError("Parser 映像識別異常")
    return out


class Pipeline:
    """一次匯入工作階段：持有身分、儲存與 HTTP 用戶端。用法：`with Pipeline(corpus, tmp) as p:`。"""

    def __init__(self, corpus: dict, workdir: Path, *, ollama_base_url: str | None = None,
                 ollama_timeout: float = 110.0, state: dict | None = None) -> None:
        """`state`（由 `export_state()` 產生）存在時為「附掛」模式：沿用已匯入的身分與文件，只提供 Search／Ask，
        不建立 MinIO、不匯入、不建立服務登入。"""
        self._state = state
        self.corpus = corpus
        self.workdir = Path(workdir)
        self.ollama_base_url = ollama_base_url
        self.ollama_timeout = ollama_timeout
        self.tenants: dict[str, TenantRes] = {}
        self.users: dict[str, UserRes] = {}
        self.docs: dict[str, DocRes] = {}
        self._patches: list[Any] = []

    # ---------------- 生命週期 ----------------
    def __enter__(self) -> "Pipeline":
        self.admin_url = _env("TEST_ADMIN_DATABASE_URL", "DATABASE_URL")
        self.admin = create_engine(self.admin_url, future=True)
        self.qdrant_url = _env("QDRANT_URL")
        self.qdrant_secret = _env("QDRANT_JWT_SECRET", "QS")
        self.jwt_key = _env("JWT_SIGNING_KEY", "JWT")
        self.hybrid_spec = _load_spec(_HYBRID_MANIFEST)
        self.workdir.mkdir(parents=True, exist_ok=True)
        if self._state is None:
            self._setup_minio()
        self._setup_runtime_role()
        self._setup_http()
        if self._state is None:
            self.parser_image = parser_image_id()
            self.docker_ctx = docker_context()
            self.create_identities()
        else:
            self._load_state(self._state)
        return self

    def __exit__(self, *_a: Any) -> None:
        for restore in reversed(self._patches):
            restore()
        app.dependency_overrides.clear()
        for t in self.tenants.values():
            for e in (t.broker_engine, t.writer_engine):
                if e is not None:
                    e.dispose()
        self.rt_engine.dispose()
        self.admin.dispose()

    def _patch_attr(self, obj: Any, name: str, value: Any) -> None:
        old = getattr(obj, name)
        setattr(obj, name, value)
        self._patches.append(lambda: setattr(obj, name, old))

    # ---------------- 基礎設施 ----------------
    def _setup_minio(self) -> None:
        ep = _env("MINIO_ENDPOINT")
        root_user, root_pw = _env("MINIO_ROOT_USER", default="m204dadmin"), _env("MINIO_ROOT_PASSWORD", "MINIO_PW")
        http = _NoDeletePool(retries=False)
        self.minio_ep = ep
        self.minio_root = Minio(ep, access_key=root_user, secret_key=root_pw, secure=False, region="us-east-1", http_client=http)
        self.minio_admin = MinioAdmin(endpoint=ep, credentials=StaticProvider(root_user, root_pw), secure=False, http_client=http)
        self.bucket = f"m204d-{uuid4().hex[:16]}"
        self.minio_root.make_bucket(self.bucket)
        access, secret = f"m204d-app-{uuid4().hex[:10]}", secrets.token_hex(24)
        self.minio_admin.user_add(access, secret)
        pol = f"m204d-app-{uuid4().hex[:10]}"
        self.minio_admin.policy_add(pol, policy={"Version": "2012-10-17", "Statement": [
            {"Effect": "Allow", "Action": ["s3:ListBucket", "s3:GetBucketLocation"], "Resource": [f"arn:aws:s3:::{self.bucket}"]},
            {"Effect": "Allow", "Action": ["s3:GetObject", "s3:PutObject"], "Resource": [f"arn:aws:s3:::{self.bucket}/*"]},
        ]})
        self.minio_admin.policy_set(pol, user=access)
        self.app_minio = Minio(ep, access_key=access, secret_key=secret, secure=False, region="us-east-1", http_client=http)

    def _setup_runtime_role(self) -> None:
        self.rt_login, pw = f"m204d_rt_{secrets.token_hex(6)}", secrets.token_hex(24)
        with self.admin.begin() as conn:
            conn.exec_driver_sql(f"CREATE ROLE {self.rt_login} LOGIN PASSWORD '{pw}' IN ROLE agent_runtime")
        self.rt_engine = create_engine(self.admin.url.set(username=self.rt_login, password=pw), future=True)

    def _setup_http(self) -> None:
        def override_db() -> Iterator[Session]:
            with Session(self.rt_engine) as db:
                yield db

        class _Limiter:
            def allow(self, *_a: Any) -> bool:
                return True

        secret = self.qdrant_secret
        spec_hash_len = 12

        def ro_factory(tenant_id: UUID, model_spec_hash: str) -> QdrantVectorStore:
            name = f"vec_{tenant_id.hex}_{model_spec_hash[:spec_hash_len]}"
            return QdrantVectorStore(
                base_url=self.qdrant_url, api_token=_mint_ro_jwt(secret, name),
                config=QdrantCollectionConfig(collection_name=name, tenant_id=str(tenant_id), model_spec_hash=model_spec_hash,
                                              dimensions=1024, distance="Dot", profile_version="hybrid_v1"))

        app.dependency_overrides[get_db] = override_db
        app.dependency_overrides[get_signing_key] = lambda: self.jwt_key
        app.dependency_overrides[get_login_limiter] = _Limiter
        app.dependency_overrides[get_qdrant_search_store_factory] = lambda: ro_factory
        if self._state is None:
            self._patch_attr(documents, "get_document_store", lambda: DocumentStore(self.app_minio, self.bucket))
        self._patch_attr(search_settings, "knowledge_embedding_model_dir", str(_HYBRID_MODEL_DIR))
        self._patch_attr(search_settings, "knowledge_embedding_manifest_path", str(_HYBRID_MANIFEST))
        if self.ollama_base_url:
            self.configure_ollama(self.ollama_base_url)
        self.client = TestClient(app)

    def configure_ollama(self, base_url: str) -> None:
        """讓產品的 Ollama 設定指向代理；其餘沿用 OLLAMA_TEST_* 固定模型設定。"""
        self.ollama_base_url = base_url
        self._patch_attr(app_settings, "ollama_base_url", base_url)
        self._patch_attr(app_settings, "ollama_model", _env("OLLAMA_TEST_MODEL"))
        self._patch_attr(app_settings, "ollama_model_digest", _env("OLLAMA_TEST_DIGEST"))
        self._patch_attr(app_settings, "ollama_expected_version", _env("OLLAMA_TEST_VERSION"))
        self._patch_attr(app_settings, "ollama_request_timeout_seconds", self.ollama_timeout)

    # ---------------- 步驟 1：身分與 ACL（非受測對象） ----------------
    def create_identities(self) -> None:
        with self.admin.begin() as conn:
            for t in self.corpus["tenants"]:
                tid = uuid4()
                conn.execute(text("INSERT INTO public.tenants(id, name) VALUES (:i, :n)"), {"i": tid, "n": t["name"]})
                self.tenants[t["key"]] = TenantRes(t["key"], tid)
            for u in self.corpus["users"]:
                uid, sid = uuid4(), uuid4()
                conn.execute(text("INSERT INTO public.users(id, email, password_hash) VALUES (:i, :e, 'synthetic')"),
                             {"i": uid, "e": f"{u['key']}-{uid.hex[:8]}@example.invalid"})
                conn.execute(text("INSERT INTO public.memberships(tenant_id, user_id, role) VALUES (:t, :u, :r)"),
                             {"t": self.tenants[u["tenant"]].id, "u": uid, "r": u["role"]})
                conn.execute(text("INSERT INTO public.sessions(id, user_id, expires_at) "
                                  "VALUES (:s, :u, clock_timestamp() + interval '6 hours')"), {"s": sid, "u": uid})
                self.users[u["key"]] = UserRes(u["key"], uid, u["tenant"], u["role"], sid)
            for t in self.tenants.values():
                b_login, b_pw, _ = _create_service_login(conn, t.id, "index_broker")
                w_login, w_pw, _ = _create_service_login(conn, t.id, "index_writer")
                t.broker_engine = create_index_engine(self.admin.url.set(username=b_login, password=b_pw))
                t.writer_engine = create_index_engine(self.admin.url.set(username=w_login, password=w_pw))
                t.worker_role = f"vw_d_{secrets.token_hex(5)}"
                _register_worker(conn, t.worker_role, t.id)
                t.collection = f"vec_{t.id.hex}_{self.hybrid_spec.spec_hash[:12]}"
        for t in self.tenants.values():
            _precreate_collection_as_admin(t.collection, profile_version="hybrid_v1")
            ro_access, ro_secret = f"m204d-ro-{uuid4().hex[:10]}", secrets.token_hex(24)
            self.minio_admin.user_add(ro_access, ro_secret)
            pol = f"m204d-ro-{t.id.hex[:12]}"
            self.minio_admin.policy_add(pol, policy={"Version": "2012-10-17", "Statement": [
                {"Effect": "Allow", "Action": ["s3:GetObject"], "Resource": [f"arn:aws:s3:::{self.bucket}/{t.id}/*"]}]})
            self.minio_admin.policy_set(pol, user=ro_access)
            t.storage_cfg = StorageConfig(endpoint=self.minio_ep, bucket=self.bucket, access_key=ro_access,
                                          secret_key=ro_secret, secure=False)

    def apply_acl(self, doc_key: str) -> None:
        """依 corpus 設定 role／user ACL（Owner 的直接 user ACL 由上傳流程自動建立）。"""
        doc = next(d for d in self.corpus["documents"] if d["doc_key"] == doc_key)
        tid, did = self.tenants[doc["tenant"]].id, self.docs[doc_key].document_id
        with self.admin.begin() as conn:
            for role in doc["acl"]["roles"]:
                self.set_role_acl(doc_key, role, True, conn=conn)
            for u in doc["acl"]["users"]:
                conn.execute(text("INSERT INTO public.document_user_acl(tenant_id, document_id, user_id) VALUES (:t, :d, :u) "
                                  "ON CONFLICT DO NOTHING"), {"t": tid, "d": did, "u": self.users[u].id})

    def set_role_acl(self, doc_key: str, role: str, present: bool, *, conn: Any = None) -> None:
        doc = next(d for d in self.corpus["documents"] if d["doc_key"] == doc_key)
        params = {"t": self.tenants[doc["tenant"]].id, "d": self.docs[doc_key].document_id, "r": role}
        sql_in = "INSERT INTO public.document_acl(tenant_id, document_id, role) VALUES (:t, :d, :r) ON CONFLICT DO NOTHING"
        sql_out = "DELETE FROM public.document_acl WHERE tenant_id = :t AND document_id = :d AND role = :r"

        def run(c: Any) -> None:
            c.execute(text(sql_in if present else sql_out), params)

        if conn is not None:
            run(conn)
        else:
            with self.admin.begin() as c:
                run(c)

    def set_user_acl(self, doc_key: str, user_key: str, present: bool) -> None:
        doc = next(d for d in self.corpus["documents"] if d["doc_key"] == doc_key)
        params = {"t": self.tenants[doc["tenant"]].id, "d": self.docs[doc_key].document_id, "u": self.users[user_key].id}
        sql = ("INSERT INTO public.document_user_acl(tenant_id, document_id, user_id) VALUES (:t, :d, :u) ON CONFLICT DO NOTHING"
               if present else
               "DELETE FROM public.document_user_acl WHERE tenant_id = :t AND document_id = :d AND user_id = :u")
        with self.admin.begin() as conn:
            conn.execute(text(sql), params)

    # ---------------- HTTP 輔助 ----------------
    def headers(self, user_key: str, *, idem: UUID | None = None) -> dict[str, str]:
        u = self.users[user_key]
        tok = issue_access_token(u.id, u.session_id, self.jwt_key).token
        h = {"Authorization": f"Bearer {tok}", "X-Tenant-ID": str(self.tenants[u.tenant_key].id)}
        if idem is not None:
            h["Idempotency-Key"] = str(idem)
        return h

    def search(self, user_key: str, query: str, top_k: int = 5):
        return self.client.post("/api/v1/knowledge/search", headers=self.headers(user_key), json={"query": query, "top_k": top_k})

    def ask(self, user_key: str, question: str, top_k: int = 5):
        return self.client.post("/api/v1/knowledge/ask", headers=self.headers(user_key), json={"question": question, "top_k": top_k})

    # ---------------- 步驟 2：HTTP 上傳 ----------------
    def upload(self, doc_key: str, version: int, pages: list[str], *, idem: UUID | None = None, title: str | None = None):
        """上傳首版（建立文件）或新版；回傳 HTTP response，成功時登記 DocRes／VersionRes。"""
        doc = next(d for d in self.corpus["documents"] if d["doc_key"] == doc_key)
        owner = doc["owner"]
        pdf = make_pdf_for_pages(pages)
        h = self.headers(owner, idem=idem or uuid4())
        if doc_key not in self.docs:
            r = self.client.post("/api/v1/documents", headers=h, data={"title": title or doc["title"]},
                                 files={"file": (f"{doc_key}-v{version}.pdf", pdf, "application/pdf")})
        else:
            r = self.client.post(f"/api/v1/documents/{self.docs[doc_key].document_id}/versions", headers=h,
                                 files={"file": (f"{doc_key}-v{version}.pdf", pdf, "application/pdf")})
        assert r.status_code == 202, f"upload {doc_key} v{version}: {r.status_code} {r.text}"
        body = r.json()
        d = self.docs.setdefault(doc_key, DocRes(doc_key, UUID(body["document_id"])))
        d.versions.setdefault(version, VersionRes(version, UUID(body["version_id"])))
        return r

    # ---------------- 步驟 3：Docker 無網路 Parser ----------------
    def parse(self, doc_key: str, version: int, expect_pages: list[str] | None = None) -> str:
        d = self.docs[doc_key]
        v = d.versions[version]
        doc = next(x for x in self.corpus["documents"] if x["doc_key"] == doc_key)
        t = self.tenants[doc["tenant"]]
        with self.admin.connect() as c:
            job_id = c.scalar(text("SELECT id FROM public.document_index_jobs WHERE tenant_id = :t AND document_version_id = :v"),
                              {"t": t.id, "v": v.version_id})
        assert job_id is not None, "上傳後應已登錄解析工作"
        v.parse_job_id = job_id
        digest = execute_configured_index_job(
            broker_engine=t.broker_engine, writer_engine=t.writer_engine, storage_config=t.storage_cfg,
            tenant_id=t.id, job_id=job_id, parser_image=self.parser_image, docker_context=self.docker_ctx)
        with self.admin.connect() as c:
            status = c.scalar(text("SELECT status FROM public.document_index_jobs WHERE id = :j"), {"j": job_id})
            rows = c.execute(text("SELECT chunk_index, page_start, page_end, content, parser_version, chunker_version "
                                  "FROM public.document_chunks WHERE document_version_id = :v ORDER BY chunk_index"),
                             {"v": v.version_id}).mappings().all()
        assert status == "completed", f"解析工作狀態 {status}"
        assert {r["parser_version"] for r in rows} == {EXPECTED_PARSER_VERSION}
        assert {r["chunker_version"] for r in rows} == {EXPECTED_CHUNKER_VERSION}
        if expect_pages is not None:
            # 一頁一 Chunk；經 pypdf 抽取後以空白正規化比對原文（抽取可能改變空白，不改變字詞）
            assert len(rows) == len(expect_pages), f"Chunk 數 {len(rows)} != 頁數 {len(expect_pages)}"
            for i, (row, page) in enumerate(zip(rows, expect_pages)):
                assert (row["chunk_index"], row["page_start"], row["page_end"]) == (i, i + 1, i + 1)
                assert norm(row["content"]) == norm(page), f"{doc_key} v{version} 第 {i + 1} 頁抽取文字與原文不一致"
        return digest

    # ---------------- 步驟 4：可信登錄（扮演 accept_initial 呼叫端） ----------------
    def register_vector_job(self, doc_key: str, version: int) -> UUID:
        d = self.docs[doc_key]
        v = d.versions[version]
        doc = next(x for x in self.corpus["documents"] if x["doc_key"] == doc_key)
        t = self.tenants[doc["tenant"]]
        with self.admin.begin() as conn:
            row = _accept_job(conn, self.rt_login, {"tenant_id": t.id, "job_id": v.parse_job_id},
                              model_hash=self.hybrid_spec.spec_hash)
            v.vector_job_id = row.job_id
        return v.vector_job_id

    # ---------------- 步驟 5：真實 BGE-M3 Hybrid Worker ----------------
    def build(self, doc_key: str, version: int) -> UUID:
        d = self.docs[doc_key]
        v = d.versions[version]
        doc = next(x for x in self.corpus["documents"] if x["doc_key"] == doc_key)
        t = self.tenants[doc["tenant"]]
        store = QdrantVectorStore(
            base_url=self.qdrant_url, api_token=_mint_rw_jwt(self.qdrant_secret, t.collection),
            config=QdrantCollectionConfig(collection_name=t.collection, tenant_id=str(t.id),
                                          model_spec_hash=self.hybrid_spec.spec_hash, dimensions=1024,
                                          profile_version="hybrid_v1"))
        state = _make_state_dir(Path(tempfile.mkdtemp(prefix="m204d-state-", dir=self.workdir)))
        dep = SystemdEmbeddingDeployment(
            mode="user", allow_user_mode_for_tests=True, model_dir=str(_HYBRID_MODEL_DIR),
            manifest_path=str(_HYBRID_MANIFEST), state_dir=state,
            guard_so=str(_HYBRID_MODEL_DIR.parent / "libindex_parser_guard.so"))
        w_url = self.admin.url.set(username=t.worker_role, password="probe-password")
        engine = create_engine(w_url, echo=False, hide_parameters=True)
        try:
            res = VectorIndexWorker(db_engine=engine, model_spec=self.hybrid_spec, qdrant_store=store,
                                    systemd_deployment=dep, allow_user_mode_for_tests=True,
                                    parser_version=EXPECTED_PARSER_VERSION, chunker_version=EXPECTED_CHUNKER_VERSION,
                                    ).process_job(v.vector_job_id, lease_ttl_seconds=90)
        finally:
            engine.dispose()
        assert res.status == "completed", f"向量工作狀態 {res.status}"
        # build 的 parser／chunker 版本由 Worker 於資料庫端與 Chunk 實際值比對（不符即失敗），此處不重複寫入。
        v.build_id = res.build_id
        return res.build_id

    # ---------------- 步驟 6：HTTP 發布 ----------------
    def publication_revision(self, doc_key: str) -> int:
        doc = next(x for x in self.corpus["documents"] if x["doc_key"] == doc_key)
        r = self.client.get(f"/api/v1/documents/{self.docs[doc_key].document_id}/status", headers=self.headers(doc["owner"]))
        assert r.status_code == 200, r.text
        return int(r.json()["publication_revision"])

    def publish(self, doc_key: str, version: int):
        d = self.docs[doc_key]
        v = d.versions[version]
        doc = next(x for x in self.corpus["documents"] if x["doc_key"] == doc_key)
        r = self.client.post(f"/api/v1/documents/{d.document_id}/versions/{v.version_id}/publish",
                             headers=self.headers(doc["owner"]),
                             json={"build_id": str(v.build_id), "expected_publication_revision": self.publication_revision(doc_key)})
        assert r.status_code == 200, f"publish {doc_key} v{version}: {r.status_code} {r.text}"
        v.published = True
        return r

    # ---------------- 組合 ----------------
    def index_version(self, doc_key: str, version: int, pages: list[str], *, publish: bool, idem: UUID | None = None) -> None:
        """設計 §3 步驟 2–6 一次完成（首版後套用 ACL）；`publish=False` 時停在 build 完成。"""
        first = doc_key not in self.docs
        self.upload(doc_key, version, pages, idem=idem)
        if first:
            self.apply_acl(doc_key)
        self.parse(doc_key, version, pages)
        self.register_vector_job(doc_key, version)
        self.build(doc_key, version)
        if publish:
            self.publish(doc_key, version)

    def ingest_corpus(self) -> None:
        for doc in self.corpus["documents"]:
            for ver in sorted(doc["versions"], key=lambda x: x["version"]):
                self.index_version(doc["doc_key"], ver["version"], [p["text"] for p in ver["pages"]],
                                   publish=bool(ver["publish"]))

    def export_state(self) -> dict:
        """匯出附掛模式所需的識別（只含 UUID 與鍵，不含任何密碼或金鑰）。"""
        return {
            "tenants": {k: str(t.id) for k, t in self.tenants.items()},
            "users": {k: {"id": str(u.id), "tenant": u.tenant_key, "role": u.role, "session": str(u.session_id)}
                      for k, u in self.users.items()},
            "docs": {k: {"document_id": str(d.document_id),
                         "versions": {str(n): {"version_id": str(v.version_id), "build_id": str(v.build_id) if v.build_id else None,
                                                "published": v.published} for n, v in d.versions.items()}}
                     for k, d in self.docs.items()},
        }

    def _load_state(self, st: dict) -> None:
        for k, tid in st["tenants"].items():
            self.tenants[k] = TenantRes(k, UUID(tid))
        for k, u in st["users"].items():
            self.users[k] = UserRes(k, UUID(u["id"]), u["tenant"], u["role"], UUID(u["session"]))
        for k, d in st["docs"].items():
            dr = DocRes(k, UUID(d["document_id"]))
            for n, v in d["versions"].items():
                dr.versions[int(n)] = VersionRes(int(n), UUID(v["version_id"]), build_id=UUID(v["build_id"]) if v["build_id"] else None,
                                                 published=v["published"])
            self.docs[k] = dr

    def idmap(self) -> IdMap:
        versions = {str(v.version_id): (k, n) for k, d in self.docs.items() for n, v in d.versions.items()}
        documents = {str(d.document_id): k for k, d in self.docs.items()}
        return IdMap(versions=versions, documents=documents)

