"""M2-02 隔離端到端整合測試（Upload → MinIO GET → 無網路 Parser 容器 → PostgreSQL 寫回與伺服器端日誌脫敏）。"""

from __future__ import annotations

from dataclasses import replace
import hashlib
import io
import logging
import os
from pathlib import Path
import secrets
import select
import socket
import subprocess
import sys
import tempfile
import time
from uuid import UUID, uuid4

from minio import Minio
from minio.credentials import StaticProvider
from minio.error import S3Error
from minio.minioadmin import MinioAdmin
import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session
from urllib3 import PoolManager

from src.document_index_broker import (
    SqlBrokerDatabase,
    SqlWriterDatabase,
    WorkerAuthorizationError,
    WorkerDatabaseError,
    WorkerInvalidPayloadError,
    claim_broker_lease,
    commit_chunks_with_reconcile,
    compute_completion_hash,
    execute_supervised_index_job,
    issue_stage_permit,
)
from src.document_index_launchers import (
    create_docker_parser_launcher,
    create_minio_fetch_launcher,
)
from src.document_index_worker import (
    IndexWorkerDeployment, StorageConfig, create_index_engine, execute_configured_index_job, run_job,
)

pytestmark = pytest.mark.skipif(
    os.getenv("RUN_INDEX_E2E_ISOLATED_TESTS") != "1",
    reason="僅限 run_index_e2e_isolated.py 在一次性隔離環境執行",
)


class _NoDeletePoolManager(PoolManager):
    def urlopen(self, method, url, *args, **kwargs):
        if method.upper() == "DELETE":
            raise AssertionError("禁止索引流程或測試期間執行 MinIO DELETE")
        return super().urlopen(method, url, *args, **kwargs)


def _make_pdf(texts: list[str]) -> bytes:
    """產生含確定可抽取 ASCII 文字之最小合法多頁 PDF。"""
    objects: list[bytes | None] = [b"<< /Type /Catalog /Pages 2 0 R >>", None]
    page_ids: list[int] = []
    for txt in texts:
        page_id = len(objects) + 1
        page_ids.append(page_id)
        escaped = txt.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
        stream = f"BT /F1 12 Tf 72 720 Td ({escaped}) Tj ET".encode("ascii")
        objects.append(
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            f"/Resources << /Font << /F1 << /Type /Font /Subtype /Type1 /BaseFont /Helvetica >> >> >> "
            f"/Contents {page_id + 1} 0 R >>".encode("ascii")
        )
        objects.append(b"<< /Length " + str(len(stream)).encode("ascii") + b" >>\nstream\n" + stream + b"\nendstream")
    objects[1] = f"<< /Type /Pages /Count {len(page_ids)} /Kids [{' '.join(f'{n} 0 R' for n in page_ids)}] >>".encode("ascii")

    out = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for idx, obj in enumerate(objects, 1):
        offsets.append(len(out))
        out += f"{idx} 0 obj\n".encode("ascii") + (obj or b"") + b"\nendobj\n"
    xref_pos = len(out)
    out += f"xref\n0 {len(offsets)}\n0000000000 65535 f \n".encode("ascii")
    for off in offsets[1:]:
        out += f"{off:010d} 00000 n \n".encode("ascii")
    out += f"trailer\n<< /Size {len(offsets)} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode("ascii")
    return bytes(out)


def _sanitized_docker_env() -> dict[str, str]:
    env: dict[str, str] = {}
    for key in ("PATH", "HOME", "USER", "LOGNAME", "LANG", "LC_ALL", "XDG_RUNTIME_DIR", "TEMP", "TMP"):
        val = os.environ.get(key)
        if val is not None:
            env[key] = val
    return env


def _verify_head_migrations(admin_engine) -> None:
    with admin_engine.begin() as db:
        assert db.scalar(text("SELECT version_num FROM alembic_version")) == "0016_index_cancel_lease"
        assert db.scalar(text("SELECT to_regnamespace('index_auth_epoch')")) is not None
        assert db.scalar(text("SELECT to_regnamespace('index_auth_grant')")) is not None
        assert db.scalar(text("SELECT to_regnamespace('index_worker')")) is not None
        assert not db.scalar(text("SELECT has_function_privilege('agent_index_broker', 'index_worker.cancel_job(uuid,text)', 'EXECUTE')"))
        assert db.scalar(text("SELECT has_function_privilege('agent_index_broker', 'index_worker.cancel_lease(uuid,uuid,uuid,uuid,text)', 'EXECUTE')"))


def _assert_zero_parser_containers(docker_ctx: str) -> None:
    res = subprocess.run(
        ["docker", "--context", docker_ctx, "ps", "-aq", "--filter", "name=^/pdf-parser-"],
        check=True,
        capture_output=True,
        text=True,
        timeout=10,
        env=_sanitized_docker_env(),
    )
    assert res.stdout.strip() == "", f"偵測到殘留 Parser 容器: {res.stdout}"


def test_e2e_independent_supervisor_reaps_inert_docker_create_after_broker_death(e2e_env) -> None:
    """以原 create 的完整回覆，驗證獨立程序能在 Broker 死亡後精確清理。"""
    scope = tempfile.TemporaryDirectory(prefix="m2-e2e-inert-intent-", delete=False)
    nonce = uuid4().hex
    server, peer = socket.socketpair(type=socket.SOCK_SEQPACKET)
    with server, peer, subprocess.Popen(
        [sys.executable, "-B", str(Path(__file__).with_name("inert_docker_supervisor_probe.py")),
         str(server.fileno()), scope.name, e2e_env["docker_ctx"], e2e_env["parser_img"], nonce],
        pass_fds=(server.fileno(),), stdout=subprocess.PIPE,
        env={**_sanitized_docker_env(), "RUN_INDEX_E2E_ISOLATED_TESTS": "1",
             "PYTHONPATH": os.environ["PYTHONPATH"]},
    ) as supervisor:
        server.close()
        assert supervisor.stdout is not None
        try:
            with subprocess.Popen(
                [sys.executable, "-I", "-B", "-c",
                 "import socket,sys,time; s=socket.socket(fileno=int(sys.argv[1]));"
                 "s.sendall(b'S'); time.sleep(10)", str(peer.fileno())],
                pass_fds=(peer.fileno(),),
            ) as broker:
                peer.close()
                try:
                    assert select.select([supervisor.stdout], [], [], 8)[0], "未抵達 create 送出窗口"
                    assert supervisor.stdout.readline() == b"submitted\n"
                    assert (Path(scope.name) / "create.pending").is_file()
                    deadline = time.monotonic() + 3
                    while time.monotonic() < deadline:
                        created = subprocess.run(
                            ["docker", "--context", e2e_env["docker_ctx"], "container", "inspect",
                             "--format", "{{.Id}} {{.State.Status}}", "m2-canary-" + nonce],
                            capture_output=True, text=True, timeout=1, env=_sanitized_docker_env(),
                        )
                        if created.returncode == 0 and created.stdout.strip().endswith(" created"):
                            observed_cid = created.stdout.split()[0]
                            break
                        time.sleep(0.02)
                    else:
                        pytest.fail("未觀察到本次實際 created 容器")
                    broker.kill()
                    assert broker.wait(2) == -9
                    assert supervisor.poll() is None
                finally:
                    if broker.poll() is None:
                        broker.kill()
            output, _ = supervisor.communicate(timeout=40)
        except BaseException as failure:
            # 讓獨立程序先耗盡有界對帳時間，失敗時保留 pending。
            try:
                supervisor.communicate(timeout=40)
            except subprocess.TimeoutExpired:
                supervisor.kill()
                supervisor.communicate(timeout=2)
            failure.add_note(f"Docker 測試意圖保留於 {scope.name}")
            raise
    assert supervisor.returncode == 0, f"Docker 清理未確認，保留意圖於 {scope.name}"
    status, cid = output.decode("ascii").split()
    assert status == "reaped-after-disconnect"
    assert len(cid) == 64 and all(char in "0123456789abcdef" for char in cid)
    assert cid == observed_cid
    for selector in (f"id={cid}", f"name=^/m2-canary-{nonce}$"):
        check = subprocess.run(
            ["docker", "--context", e2e_env["docker_ctx"], "container", "ls", "--all",
             "--quiet", "--no-trunc", "--filter", selector],
            check=True, capture_output=True, text=True, timeout=5, env=_sanitized_docker_env(),
        )
        assert not check.stdout.strip(), f"Docker 清理未確認，保留意圖於 {scope.name}"
    scope.cleanup()


@pytest.fixture(scope="module")
def e2e_env():
    db_url = os.environ["DATABASE_URL"]
    minio_ep = os.environ["E2E_MINIO_ENDPOINT"]
    minio_root = os.environ["E2E_MINIO_ROOT_USER"]
    minio_pw = os.environ["E2E_MINIO_ROOT_PASSWORD"]
    parser_img = os.environ["E2E_PARSER_IMAGE_ID"]
    pg_container = os.environ["E2E_PG_CONTAINER"]
    docker_ctx = os.environ["E2E_DOCKER_CONTEXT"]

    assert "127.0.0.1" in db_url and minio_ep.startswith("127.0.0.1:"), "只允許本機一次性隔離服務"
    assert parser_img.startswith("sha256:")

    admin_engine = create_engine(db_url, future=True)
    _verify_head_migrations(admin_engine)

    # 建立三組獨立最小權限 DB 登入（runtime / broker / writer）
    rt_login, rt_pw = f"rt_{secrets.token_hex(4)}", secrets.token_hex(24)
    b_login, b_pw = f"bk_{secrets.token_hex(4)}", secrets.token_hex(24)
    w_login, w_pw = f"wr_{secrets.token_hex(4)}", secrets.token_hex(24)

    tenant_a, user_a, session_a = uuid4(), uuid4(), uuid4()
    tenant_b, user_b, session_b = uuid4(), uuid4(), uuid4()

    with admin_engine.begin() as db:
        # 先建立合成租戶、使用者與成員身分（broker_login_identities 有 tenant 外鍵約束）
        for t_id, t_name in ((tenant_a, "e2e-tenant-a"), (tenant_b, "e2e-tenant-b")):
            db.execute(
                text("INSERT INTO public.tenants(id, name) VALUES (:id, :name)"),
                {"id": t_id, "name": t_name},
            )
        for u_id, email in ((user_a, "a@e2e.invalid"), (user_b, "b@e2e.invalid")):
            db.execute(
                text(
                    "INSERT INTO public.users(id, email, password_hash) "
                    "VALUES (:id, :email, 'synthetic-hash')"
                ),
                {"id": u_id, "email": email},
            )
        for t_id, u_id, s_id in ((tenant_a, user_a, session_a), (tenant_b, user_b, session_b)):
            db.execute(
                text(
                    "INSERT INTO public.memberships(tenant_id, user_id, role) "
                    "VALUES (:t, :u, 'staff')"
                ),
                {"t": t_id, "u": u_id},
            )
            db.execute(
                text(
                    "INSERT INTO public.sessions(id, user_id, expires_at) "
                    "VALUES (:s, :u, clock_timestamp() + interval '1 hour')"
                ),
                {"s": s_id, "u": u_id},
            )

        db.exec_driver_sql(f"CREATE ROLE {rt_login} LOGIN PASSWORD '{rt_pw}'")
        db.exec_driver_sql(f"GRANT agent_runtime TO {rt_login} WITH INHERIT TRUE, SET FALSE, ADMIN FALSE")

        db.exec_driver_sql(f"CREATE ROLE {b_login} LOGIN PASSWORD '{b_pw}'")
        db.exec_driver_sql(f"GRANT agent_index_broker TO {b_login} WITH INHERIT TRUE, SET FALSE, ADMIN FALSE")

        db.exec_driver_sql(f"CREATE ROLE {w_login} LOGIN PASSWORD '{w_pw}'")
        db.exec_driver_sql(f"GRANT agent_index_writer TO {w_login} WITH INHERIT TRUE, SET FALSE, ADMIN FALSE")

        for role_login, purpose in ((b_login, "index_broker"), (w_login, "index_writer")):
            db.execute(
                text(
                    "INSERT INTO index_worker.broker_login_identities(login_name, login_oid, tenant_id, purpose) "
                    "SELECT rolname, oid, :t, :p FROM pg_roles WHERE rolname = :l"
                ),
                {"t": tenant_a, "p": purpose, "l": role_login},
            )
            db.execute(
                text(
                    "INSERT INTO index_worker.broker_bindings(login_name, login_oid, tenant_id, purpose) "
                    "SELECT login_name, login_oid, tenant_id, purpose FROM index_worker.broker_login_identities "
                    "WHERE login_name = :l"
                ),
                {"l": role_login},
            )

    # 隔離 MinIO：建立 bucket 與僅限 tenant_a 的唯讀 s3:GetObject 憑證
    http = _NoDeletePoolManager(retries=False)
    minio_admin_client = Minio(
        minio_ep, access_key=minio_root, secret_key=minio_pw, secure=False, region="us-east-1", http_client=http
    )
    minio_iam = MinioAdmin(
        endpoint=minio_ep, credentials=StaticProvider(minio_root, minio_pw), secure=False, http_client=http
    )
    bucket = "e2e-docs-" + uuid4().hex[:10]
    minio_admin_client.make_bucket(bucket)

    ro_access = "e2e-ro-" + uuid4().hex[:10]
    ro_secret = secrets.token_hex(24)
    minio_iam.user_add(ro_access, ro_secret)
    minio_iam.policy_add(
        f"ro-{tenant_a.hex}",
        policy={
            "Version": "2012-10-17",
            "Statement": [
                {
                    "Effect": "Allow",
                    "Action": ["s3:GetObject"],
                    "Resource": [f"arn:aws:s3:::{bucket}/{tenant_a}/*"],
                }
            ],
        },
    )
    minio_iam.policy_set(f"ro-{tenant_a.hex}", user=ro_access)

    rt_engine = create_engine(admin_engine.url.set(username=rt_login, password=rt_pw), future=True)
    b_engine = create_index_engine(admin_engine.url.set(username=b_login, password=b_pw))
    w_engine = create_index_engine(admin_engine.url.set(username=w_login, password=w_pw))

    storage_cfg = StorageConfig(
        endpoint=minio_ep,
        bucket=bucket,
        access_key=ro_access,
        secret_key=ro_secret,
        secure=False,
    )

    try:
        yield {
            "admin": admin_engine,
            "runtime": rt_engine,
            "b_engine": b_engine,
            "w_engine": w_engine,
            "b_pw": b_pw,
            "w_pw": w_pw,
            "tenant_a": tenant_a,
            "user_a": user_a,
            "session_a": session_a,
            "tenant_b": tenant_b,
            "minio_admin": minio_admin_client,
            "bucket": bucket,
            "storage_cfg": storage_cfg,
            "ro_secret": ro_secret,
            "parser_img": parser_img,
            "pg_container": pg_container,
            "docker_ctx": docker_ctx,
        }
    finally:
        rt_engine.dispose()
        b_engine.dispose()
        w_engine.dispose()
        admin_engine.dispose()


def _upload_and_accept_pdf(env, pdf_bytes: bytes, *, override_digest: str | None = None) -> tuple[UUID, UUID, str]:
    req_id = uuid4()
    digest = override_digest or hashlib.sha256(pdf_bytes).hexdigest()
    with env["runtime"].begin() as db:
        row = db.execute(
            text(
                "SELECT * FROM upload_recovery.claim(:t, :u, :s, :r, 'e2e.pdf', :digest, :size, NULL)"
            ),
            {
                "t": env["tenant_a"],
                "u": env["user_a"],
                "s": env["session_a"],
                "r": req_id,
                "digest": digest,
                "size": len(pdf_bytes),
            },
        ).mappings().one()
        key = row["storage_key"]
        env["minio_admin"].put_object(env["bucket"], key, io.BytesIO(pdf_bytes), len(pdf_bytes))
        db.execute(
            text("SELECT upload_recovery.finish(:t, :u, :s, :r, :ver, :gen, :tok, true)"),
            {
                "t": env["tenant_a"],
                "u": env["user_a"],
                "s": env["session_a"],
                "r": req_id,
                "ver": row["version_id"],
                "gen": row["generation"],
                "tok": row["attempt_id"],
            },
        )
    with env["admin"].begin() as db:
        job_id = db.scalar(
            text("SELECT id FROM public.document_index_jobs WHERE tenant_id = :t AND document_version_id = :v"),
            {"t": env["tenant_a"], "v": row["version_id"]},
        )
    return job_id, row["version_id"], key


def _systemd_deployment(e2e_env) -> IndexWorkerDeployment:
    return IndexWorkerDeployment(
        broker_engine=e2e_env["b_engine"], writer_engine=e2e_env["w_engine"],
        storage_config=e2e_env["storage_cfg"], tenant_id=e2e_env["tenant_a"],
    )


def test_e2e_upload_fetch_networkless_parse_writer_and_server_log_redaction(e2e_env) -> None:
    """完整 E2E：Upload → MinIO 唯讀 GET → 無網路 Parser 容器 → PostgreSQL 寫回與伺服器端日誌脫敏。"""
    admin = e2e_env["admin"]
    marker = "SYNTHETIC-E2E-MARKER-7741"
    pdf_bytes = _make_pdf([f"Page1 {marker}", "Page2 ordinary"])

    # 1. 驗證隔離 PostgreSQL 伺服器端脫敏參數確已生效
    with admin.connect() as db:
        assert db.scalar(text("SHOW log_parameter_max_length")) == "0"
        assert db.scalar(text("SHOW log_parameter_max_length_on_error")) == "0"
        assert db.scalar(text("SHOW log_error_verbosity")) == "terse"
        assert db.scalar(text("SHOW log_min_error_statement")) == "error"
        assert db.scalar(text("SHOW log_statement")) == "none"
        # 發出一個不含原文的安全標記至伺服器端 stderr，證明 docker logs 確實可觀測
        db.execute(text("DO $$ BEGIN RAISE LOG 'E2E-LOG-PROBE-OK'; END $$"))

    job_id, ver_id, obj_key = _upload_and_accept_pdf(e2e_env, pdf_bytes)

    log_stream = io.StringIO()
    sa_logger = logging.getLogger("sqlalchemy.engine")
    prev_level = sa_logger.level
    handler = logging.StreamHandler(log_stream)
    sa_logger.addHandler(handler)
    sa_logger.setLevel(logging.INFO)
    try:
        if os.environ.get("E2E_SYSTEMD_PARSER") == "1":
            result = run_job(job_id, deployment=_systemd_deployment(e2e_env))
        else:
            result = execute_configured_index_job(
                broker_engine=e2e_env["b_engine"], writer_engine=e2e_env["w_engine"],
                storage_config=e2e_env["storage_cfg"], tenant_id=e2e_env["tenant_a"],
                job_id=job_id, parser_image=e2e_env["parser_img"], docker_context=e2e_env["docker_ctx"],
            )
        assert isinstance(result, str) and len(result) == 64
    finally:
        sa_logger.removeHandler(handler)
        sa_logger.setLevel(prev_level)

    # 2. 檢查資料庫結果與公開邊界（不提前發布文件版本）
    with admin.begin() as db:
        job_row = db.execute(
            text("SELECT status, error_code FROM public.document_index_jobs WHERE id = :j"),
            {"j": job_id},
        ).mappings().one()
        assert job_row["status"] == "completed" and job_row["error_code"] is None

        chunks = db.execute(
            text(
                "SELECT chunk_index, page_start, page_end, content, parser_version, chunker_version "
                "FROM public.document_chunks WHERE document_version_id = :v ORDER BY chunk_index"
            ),
            {"v": ver_id},
        ).mappings().all()
        assert len(chunks) >= 1
        combined_content = "\n".join(c["content"] for c in chunks)
        assert marker in combined_content
        assert "Page2 ordinary" in combined_content
        assert all(c["parser_version"] == "pypdf-7.1.0" for c in chunks)
        assert result == compute_completion_hash([
            {
                "page_start": c["page_start"],
                "page_end": c["page_end"],
                "content": c["content"],
                "parser_version": c["parser_version"],
                "chunker_version": c["chunker_version"],
            }
            for c in chunks
        ])

        doc_cur = db.scalar(
            text(
                "SELECT d.current_version FROM public.documents d "
                "JOIN public.document_versions v ON v.document_id = d.id WHERE v.id = :v"
            ),
            {"v": ver_id},
        )
        ver_row = db.execute(
            text("SELECT storage_status, indexing_status FROM public.document_versions WHERE id = :v"),
            {"v": ver_id},
        ).mappings().one()
        assert doc_cur is None
        assert ver_row["storage_status"] == "stored"
        assert ver_row["indexing_status"] == "pending"

    # 3. 驗證 MinIO 物件仍存在（零 DELETE）且零殘留 Parser 容器
    stat = e2e_env["minio_admin"].stat_object(e2e_env["bucket"], obj_key)
    assert stat.size == len(pdf_bytes)
    _assert_zero_parser_containers(e2e_env["docker_ctx"])

    # 4. 再刻意在 DB 觸發含 marker 之錯誤 (22023)，驗證伺服器端 stderr logs 亦完全脫敏
    with Session(e2e_env["b_engine"]) as b_sess, Session(e2e_env["w_engine"]) as w_sess:
        job_bad, _, _ = _upload_and_accept_pdf(e2e_env, pdf_bytes)
        lease = claim_broker_lease(SqlBrokerDatabase(b_sess), e2e_env["tenant_a"], job_bad)
        fp = issue_stage_permit(SqlBrokerDatabase(b_sess), lease, "fetch", ttl_seconds=20)
        pp = issue_stage_permit(SqlBrokerDatabase(b_sess), lease, "parse", ttl_seconds=20, prev_permit=fp)
        with pytest.raises(WorkerInvalidPayloadError):
            commit_chunks_with_reconcile(
                SqlWriterDatabase(w_sess),
                lease,
                pp,
                [{"page_start": 1, "page_end": 1, "content": marker, "parser_version": "p", "chunker_version": "c", "extra": 1}],
                reconcile_db_factory=lambda: SqlWriterDatabase(Session(e2e_env["w_engine"])),
            )

    pg_logs = subprocess.run(
        ["docker", "--context", e2e_env["docker_ctx"], "logs", e2e_env["pg_container"]],
        check=True,
        capture_output=True,
        text=True,
        timeout=10,
        env=_sanitized_docker_env(),
    )
    combined_pg_logs = pg_logs.stdout + "\n" + pg_logs.stderr
    assert "E2E-LOG-PROBE-OK" in combined_pg_logs
    for sensitive in (
        marker,
        marker.encode("utf-8").hex(),
        e2e_env["b_pw"],
        e2e_env["w_pw"],
        e2e_env["ro_secret"],
    ):
        assert sensitive not in combined_pg_logs
        assert sensitive not in log_stream.getvalue()


def test_e2e_negative_pdfs_and_cross_tenant_minio_rejection(e2e_env) -> None:
    """驗證空白/損毀/超頁 PDF 經真實無網路容器拒絕並收斂 failed，且 MinIO 拒絕跨租戶存取。"""
    admin = e2e_env["admin"]
    bad_cases = (
        b"%PDF-1.4\ncorrupt-payload",
        _make_pdf(["   "]),
        _make_pdf(["p"] * 101),
    )
    for bad_pdf in bad_cases:
        job_id, ver_id, _ = _upload_and_accept_pdf(e2e_env, bad_pdf)
        with Session(e2e_env["b_engine"]) as b_sess, Session(e2e_env["w_engine"]) as w_sess:
            with pytest.raises(WorkerInvalidPayloadError):
                execute_supervised_index_job(
                    broker_db_factory=lambda: SqlBrokerDatabase(b_sess),
                    writer_db_factory=lambda: SqlWriterDatabase(w_sess),
                    reconcile_db_factory=lambda: SqlWriterDatabase(Session(e2e_env["w_engine"])),
                    expected_tenant_id=e2e_env["tenant_a"],
                    job_id=job_id,
                    fetch_launcher=create_minio_fetch_launcher(e2e_env["storage_cfg"], e2e_env["tenant_a"]),
                    parse_launcher=create_docker_parser_launcher(
                        e2e_env["parser_img"], docker_context=e2e_env["docker_ctx"]
                    ),
                )
        with admin.begin() as db:
            row = db.execute(
                text("SELECT status, error_code FROM public.document_index_jobs WHERE id = :j"),
                {"j": job_id},
            ).mappings().one()
            assert row["status"] == "failed" and row["error_code"] == "invalid_pdf"
            cnt = db.scalar(text("SELECT count(*) FROM public.document_chunks WHERE document_version_id = :v"), {"v": ver_id})
            assert cnt == 0
            st = db.scalar(text("SELECT storage_status FROM public.document_versions WHERE id = :v"), {"v": ver_id})
            assert st == "stored"
    _assert_zero_parser_containers(e2e_env["docker_ctx"])

    # MinIO 單租戶 S3 Policy 拒絕讀取 tenant_b 物件
    foreign_key = f"{e2e_env['tenant_b']}/{uuid4()}/{uuid4()}/{uuid4()}.pdf"
    e2e_env["minio_admin"].put_object(e2e_env["bucket"], foreign_key, io.BytesIO(b"%PDF-1.4\nforeign"), 16)
    ro_client = Minio(
        e2e_env["storage_cfg"].endpoint,
        access_key=e2e_env["storage_cfg"].access_key,
        secret_key=e2e_env["storage_cfg"].secret_key,
        secure=False,
        region="us-east-1",
    )
    with pytest.raises(S3Error):
        ro_client.get_object(e2e_env["bucket"], foreign_key)

    # 摘要篡改（MinIO 物件與 DB digest 不符）-> validate_pdf 拒絕並收斂 failed
    real_pdf = _make_pdf(["tamper check"])
    tampered_job, _, _ = _upload_and_accept_pdf(e2e_env, real_pdf, override_digest="0" * 64)
    with Session(e2e_env["b_engine"]) as b_sess, Session(e2e_env["w_engine"]) as w_sess:
        with pytest.raises(WorkerInvalidPayloadError):
            execute_supervised_index_job(
                broker_db_factory=lambda: SqlBrokerDatabase(b_sess),
                writer_db_factory=lambda: SqlWriterDatabase(w_sess),
                reconcile_db_factory=lambda: SqlWriterDatabase(Session(e2e_env["w_engine"])),
                expected_tenant_id=e2e_env["tenant_a"],
                job_id=tampered_job,
                fetch_launcher=create_minio_fetch_launcher(e2e_env["storage_cfg"], e2e_env["tenant_a"]),
                parse_launcher=create_docker_parser_launcher(
                    e2e_env["parser_img"], docker_context=e2e_env["docker_ctx"]
                ),
            )
    with admin.begin() as db:
        row = db.execute(
            text("SELECT status, error_code FROM public.document_index_jobs WHERE id = :j"),
            {"j": tampered_job},
        ).mappings().one()
        assert row["status"] == "failed" and row["error_code"] == "invalid_pdf"


@pytest.mark.parametrize("fault", ["late-response", "context-timeout", "late-popen"])
def test_e2e_parser_releases_no_pdf_if_startup_times_out(e2e_env, fault) -> None:
    """對實際 Parser 啟動流程注入逾時，檢查無 PDF 寫入與租約結果。"""
    marker = "synthetic-startup-deadline"
    pdf = _make_pdf([marker])
    job, version, _ = _upload_and_accept_pdf(e2e_env, pdf)
    deadline = None
    injected = False
    parser_received_pdf = False
    started = 0
    written = 0
    created_cid = None
    start_observation_failed = False

    def cross_deadline():
        nonlocal injected
        assert deadline is not None
        delay = max(0.0, deadline + 0.05 - time.monotonic())
        assert delay <= 4.0, "測試只容許有界的啟動延遲"
        time.sleep(delay)
        assert time.monotonic() >= deadline
        injected = True

    def delayed_inspect(args, **kwargs):
        nonlocal injected
        result = subprocess.run(args, **kwargs)
        if deadline is not None and args[3:5] == ["context", "inspect"]:
            if fault == "context-timeout":
                injected = True
                raise subprocess.TimeoutExpired(args, kwargs["timeout"])
            if fault == "late-response":
                cross_deadline()
        return result

    class MeasuredInput:
        def __init__(self, pipe):
            self.pipe = pipe

        def write(self, data):
            nonlocal written
            count = self.pipe.write(data)
            written += count
            return count

        def __getattr__(self, name):
            return getattr(self.pipe, name)

    def track_start(args, **kwargs):
        nonlocal started, created_cid, start_observation_failed
        if fault == "late-popen":
            assert deadline is not None and time.monotonic() < deadline
        started += 1
        proc = subprocess.Popen(args, **kwargs)
        try:
            assert proc.stdin is not None
            proc.stdin = MeasuredInput(proc.stdin)
            if fault == "late-popen":
                cidfile = Path(args[args.index("--cidfile") + 1])
                while time.monotonic() < deadline:
                    try:
                        candidate = cidfile.read_text(encoding="ascii").strip()
                    except FileNotFoundError:
                        candidate = ""
                    if len(candidate) == 64 and all(ch in "0123456789abcdef" for ch in candidate):
                        state = subprocess.run(
                            ["docker", "--context", e2e_env["docker_ctx"], "inspect",
                             "--format", "{{.Id}} {{.State.Running}}", candidate],
                            capture_output=True, text=True, check=True, timeout=2,
                        )
                        if state.stdout.strip() != f"{candidate} true":
                            time.sleep(0.01)
                            continue
                        created_cid = candidate
                        break
                    time.sleep(0.01)
                cross_deadline()
        except Exception:
            # 記下診斷失敗，仍歸還 Popen 以取得完整 handle 及精確清理能力。
            start_observation_failed = True
        return proc

    base_parser = create_docker_parser_launcher(
        e2e_env["parser_img"], docker_context=e2e_env["docker_ctx"],
        run_fn=delayed_inspect, popen_fn=track_start,
    )

    def launch(pdf_bytes, hard_deadline):
        nonlocal deadline, parser_received_pdf
        deadline = hard_deadline
        handle = base_parser(pdf_bytes, hard_deadline)
        try:
            assert not start_observation_failed, "無法觀察本次 Parser 啟動"
            # 讓 Parser 在 launcher 返回前完成，以免 Watchdog 搶先清理而掩蓋釋出。
            result = handle.wait(5.0)
            assert result is not None, "逾期後啟動的合成 Parser 未退出"
            if result == 0:
                parser_received_pdf = marker.encode("ascii") in handle.read_result()
            return handle
        except BaseException:
            try:
                assert handle.kill_and_reap(5.0), "合成 Parser 清理未確認"
            finally:
                handle.discard()
            raise

    with Session(e2e_env["b_engine"]) as broker, Session(e2e_env["w_engine"]) as writer:
        with pytest.raises(TimeoutError):
            execute_supervised_index_job(
                broker_db_factory=lambda: SqlBrokerDatabase(broker),
                writer_db_factory=lambda: SqlWriterDatabase(writer),
                reconcile_db_factory=lambda: SqlWriterDatabase(Session(e2e_env["w_engine"])),
                expected_tenant_id=e2e_env["tenant_a"],
                job_id=job,
                fetch_launcher=create_minio_fetch_launcher(e2e_env["storage_cfg"], e2e_env["tenant_a"]),
                parse_launcher=launch,
                permit_ttl_seconds=3,
            )
    _assert_zero_parser_containers(e2e_env["docker_ctx"])
    with e2e_env["admin"].begin() as db:
        assert tuple(db.execute(
            text("SELECT status, error_code FROM public.document_index_jobs WHERE id = :j"),
            {"j": job},
        ).one()) == ("failed", "watchdog_timeout")
        assert db.scalar(
            text("SELECT count(*) FROM public.document_chunks WHERE document_version_id = :v"),
            {"v": version},
        ) == 0
    assert injected, "未打到 Parser 的目標啟動窗口"
    assert not parser_received_pdf, "截止後啟動的真實容器已解析合成 PDF"
    assert written == 0, "截止後仍向 Docker 輸入管線寫入 PDF"
    assert started == int(fault == "late-popen"), "Docker 送出了非預期的建立請求"
    if fault == "late-popen":
        assert created_cid is not None, "Docker 在截止前沒有產生實際容器識別"
        remaining = subprocess.run(
            ["docker", "--context", e2e_env["docker_ctx"], "ps", "-aq", "--no-trunc",
             "--filter", f"id={created_cid}"],
            capture_output=True, text=True, check=True, timeout=3,
        )
        assert remaining.stdout.strip() == "", "本次完整容器 ID 仍存在"


def test_e2e_fetch_revocation_after_ready_delivers_no_credentials_or_get(e2e_env) -> None:
    """真 Linux 子程序在 PostgreSQL 撤權後不得取得憑證或連接下載端點。"""
    job, _, _ = _upload_and_accept_pdf(e2e_env, _make_pdf(["synthetic-gated-fetch"]))
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        config = replace(e2e_env["storage_cfg"], endpoint=f"127.0.0.1:{listener.getsockname()[1]}")
        launcher = create_minio_fetch_launcher(config, e2e_env["tenant_a"])
        observed = []

        def intercept_ready(lease, permit, deadline):
            handle = launcher(lease, permit, deadline)
            original = handle.wait_ready

            def ready_then_revoke(remaining):
                original(remaining)
                proc = Path(f"/proc/{handle._proc.pid}")
                snapshot = (proc / "environ").read_bytes() + (proc / "cmdline").read_bytes()
                assert all(secret.encode() not in snapshot for secret in (config.access_key, config.secret_key))
                with e2e_env["admin"].begin() as db:
                    deleted = db.execute(
                        text("DELETE FROM public.document_user_acl WHERE document_id = :d AND user_id = :u"),
                        {"d": lease.document_id, "u": e2e_env["user_a"]},
                    )
                    assert deleted.rowcount == 1
                observed.append(handle)

            handle.wait_ready = ready_then_revoke
            return handle

        with Session(e2e_env["b_engine"]) as broker, Session(e2e_env["w_engine"]) as writer:
            with pytest.raises(WorkerAuthorizationError):
                execute_supervised_index_job(
                    broker_db_factory=lambda: SqlBrokerDatabase(broker),
                    writer_db_factory=lambda: SqlWriterDatabase(writer),
                    reconcile_db_factory=lambda: SqlWriterDatabase(Session(e2e_env["w_engine"])),
                    expected_tenant_id=e2e_env["tenant_a"],
                    job_id=job,
                    fetch_launcher=intercept_ready,
                    parse_launcher=lambda *_: pytest.fail("撤權後不得解析"),
                )
        assert len(observed) == 1
        assert not observed[0]._sent
        assert observed[0]._proc.poll() is not None
        assert not select.select([listener], [], [], 0)[0], "放行前不得連到下載端點"
    with e2e_env["admin"].begin() as db:
        assert tuple(db.execute(
            text("SELECT status, error_code FROM public.document_index_jobs WHERE id = :j"), {"j": job},
        ).one()) == ("failed", "authorization_revoked")
        assert db.scalar(text(
            "SELECT count(*) FROM index_worker.stage_permits WHERE job_id = :j AND state = 'active'",
        ), {"j": job}) == 0


@pytest.mark.skipif(os.environ.get("E2E_SYSTEMD_PARSER") != "1", reason="requires systemd Parser deployment")
def test_e2e_systemd_parser_revocation_after_ready_sends_no_pdf(e2e_env, monkeypatch) -> None:
    """檢查正式 Parser READY 與資料放行間的撤權、程序回收及資料庫結果。"""
    from src.index_systemd_parser import _SystemdParser, _manager_state

    job_id, version_id, _ = _upload_and_accept_pdf(e2e_env, _make_pdf(["synthetic parser gate"]))
    original_ready = _SystemdParser.wait_ready
    observed = []

    def revoke_after_ready(handle, remaining):
        original_ready(handle, remaining)
        observed.append(handle)
        with e2e_env["admin"].begin() as db:
            outcome = db.execute(text(
                "DELETE FROM public.document_user_acl WHERE document_id = "
                "(SELECT document_id FROM public.document_versions WHERE id = :version) AND user_id = :user"
            ), {"version": version_id, "user": e2e_env["user_a"]})
            assert outcome.rowcount == 1

    monkeypatch.setattr(_SystemdParser, "wait_ready", revoke_after_ready)
    with pytest.raises(WorkerAuthorizationError):
        run_job(job_id, deployment=_systemd_deployment(e2e_env))
    (handle,) = observed
    assert handle.sent == 0 and handle.channel is None and not handle.pending
    assert handle.process.poll() is not None
    state = _manager_state(handle.unit, 3)
    assert state["ActiveState"] == "inactive" and not state["Job"] and not state["ControlGroup"]
    with e2e_env["admin"].connect() as db:
        assert tuple(db.execute(text(
            "SELECT status, error_code FROM public.document_index_jobs WHERE id = :job"
        ), {"job": job_id}).one()) == ("failed", "authorization_revoked")
        assert db.scalar(text(
            "SELECT count(*) FROM public.document_chunks WHERE document_version_id = :version"
        ), {"version": version_id}) == 0


@pytest.mark.skipif(os.environ.get("E2E_SYSTEMD_PARSER") != "1", reason="requires systemd Parser deployment")
def test_e2e_systemd_parser_rejects_start_that_cannot_fit_original_deadline(tmp_path, monkeypatch) -> None:
    """真實 systemd unit 即使已有 READY，啟動剩餘時間不足仍不得放行。"""
    import time
    from src import index_systemd_parser

    tmp_path.chmod(0o700)
    (tmp_path / "worker.lock").touch(mode=0o600)
    monkeypatch.setattr(index_systemd_parser, "_STATE", tmp_path)
    with index_systemd_parser.systemd_parser_launcher(uuid4()) as launcher:
        handle = launcher(_make_pdf(["synthetic late parser"]), time.monotonic() + 5)
        try:
            with pytest.raises(TimeoutError, match="runtime exceeds permit"):
                handle.wait_ready(5)
            with pytest.raises(RuntimeError, match="activation rejected"):
                handle.activate()
            assert handle.sent == 0
        finally:
            assert handle.kill_and_reap(5)
            handle.discard()
    assert not (tmp_path / "parser.pending").exists()


@pytest.mark.skipif(os.environ.get("E2E_SYSTEMD_PARSER") != "1", reason="requires systemd Parser deployment")
@pytest.mark.parametrize("activate", [False, True], ids=["ready", "activated"])
def test_e2e_systemd_parser_broker_death_blocks_fresh_worker(tmp_path, monkeypatch, activate) -> None:
    """真實 Broker 程序死亡後，新 Worker 不得略過舊的啟動紀錄。"""
    import sys
    from src import index_systemd_parser
    from src.document_index_worker import UnsafeWorkerConfiguration

    tmp_path.chmod(0o700)
    (tmp_path / "worker.lock").touch(mode=0o600)
    script = """
import signal
import sys
import time
from pathlib import Path
from uuid import uuid4
from src import index_systemd_parser as parser

parser._STATE = Path(sys.argv[1])
with parser.systemd_parser_launcher(uuid4()) as launch:
    handle = launch(b'%PDF-synthetic', time.monotonic() + 28)
    handle.wait_ready(5)
    if sys.argv[2] == '1':
        handle.activate()
        assert 0 < handle.channel.send(handle.pdf[:5]) < len(handle.pdf)
    print(handle.instance, flush=True)
    signal.pause()
"""
    process = subprocess.Popen([sys.executable, "-c", script, str(tmp_path), str(int(activate))],
                               stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    instance = None
    try:
        assert select.select([process.stdout], [], [], 8)[0]
        instance = process.stdout.readline(33).decode("ascii").strip()
        assert len(instance) == 32 and UUID(hex=instance).hex == instance
        state = index_systemd_parser._manager_state(f"eaia-index-parser-{instance}.service", 3)
        assert state["ActiveState"] == "active" and state["ControlGroup"]
        process.kill()
        assert process.wait(timeout=5) == -9
        assert (tmp_path / "parser.pending").is_file()
        monkeypatch.setattr(index_systemd_parser, "_STATE", tmp_path)
        with pytest.raises(UnsafeWorkerConfiguration, match="previous parser cleanup unconfirmed"):
            with index_systemd_parser.systemd_parser_launcher(uuid4()):
                pytest.fail("fresh worker must not claim")
    finally:
        if process.poll() is None:
            process.kill()
        process.wait(timeout=5)
        process.stdout.close()
        if instance and len(instance) == 32:
            subprocess.run(["/usr/bin/sudo", "-n", "--", index_systemd_parser._LAUNCHER, "stop", instance],
                           capture_output=True, timeout=5, check=True)
            subprocess.run(["/usr/bin/sudo", "-n", "--", index_systemd_parser._LAUNCHER, "check-empty", instance],
                           capture_output=True, timeout=5, check=True)


@pytest.mark.skipif(os.environ.get("E2E_SYSTEMD_PARSER") != "1", reason="requires systemd Parser deployment")
def test_e2e_systemd_parser_failed_start_keeps_fence(tmp_path, monkeypatch) -> None:
    """真實 Parser 拒絕啟動身分時，回收已退出的程序並保留未知啟動紀錄。"""
    from src import index_systemd_parser

    tmp_path.chmod(0o700)
    (tmp_path / "worker.lock").touch(mode=0o600)
    monkeypatch.setattr(index_systemd_parser, "_STATE", tmp_path)
    with index_systemd_parser.systemd_parser_launcher(uuid4()) as launch:
        handle = launch(_make_pdf(["synthetic start failure"]), time.monotonic() + 28)
        handle.clock = replace(handle.clock, boot_id=str(uuid4()))
        try:
            with pytest.raises(RuntimeError, match="parser readiness unconfirmed"):
                handle.wait_ready(5)
        finally:
            assert not handle.kill_and_reap(5)
            handle.discard()
        assert handle.sent == 0 and handle.process.poll() not in (None, 0)
        subprocess.run(["/usr/bin/sudo", "-n", "--", index_systemd_parser._LAUNCHER,
                        "check-empty", handle.instance], capture_output=True, timeout=5, check=True)
    assert (tmp_path / "parser.pending").is_file()


@pytest.mark.skipif(os.environ.get("E2E_SYSTEMD_PARSER") != "1", reason="requires systemd Parser deployment")
def test_e2e_systemd_parser_observation_lost_preserves_unknown(tmp_path, monkeypatch) -> None:
    """真實 Parser 已啟動，但 Broker 失去管理查核時必須保持零 PDF 及領用封鎖。"""
    from src import index_systemd_parser
    from src.document_index_worker import UnsafeWorkerConfiguration

    tmp_path.chmod(0o700)
    (tmp_path / "worker.lock").touch(mode=0o600)
    monkeypatch.setattr(index_systemd_parser, "_STATE", tmp_path)

    def unavailable(*args):
        raise OSError("isolated manager observation unavailable")

    with index_systemd_parser.systemd_parser_launcher(uuid4()) as launch:
        handle = launch(_make_pdf(["synthetic unconfirmed parser"]), time.monotonic() + 28)
        try:
            with monkeypatch.context() as patch:
                patch.setattr(index_systemd_parser, "_manager_state", unavailable)
                with pytest.raises(OSError, match="isolated manager observation unavailable"):
                    handle.wait_ready(5)
                assert not handle.kill_and_reap(2)
            assert handle.sent == 0 and handle.channel is None and handle.pending
            with pytest.raises(RuntimeError, match="activation rejected"):
                handle.activate()
        finally:
            # Best-effort 回收可能已停止並卸載 unit。再次 stop 的退出碼不能代替精確後查。
            helper = ["/usr/bin/sudo", "-n", "--", index_systemd_parser._LAUNCHER]
            subprocess.run([*helper, "stop", handle.instance], capture_output=True, timeout=5, check=False)
            handle.process.wait(timeout=5)
            state = index_systemd_parser._manager_state(handle.unit, 3)
            assert state["ActiveState"] in ("inactive", "failed") and not state["Job"]
            subprocess.run([*helper, "check-empty", handle.instance], capture_output=True, timeout=5, check=True)
            handle.discard()
    with pytest.raises(UnsafeWorkerConfiguration, match="previous parser cleanup unconfirmed"):
        with index_systemd_parser.systemd_parser_launcher(uuid4()):
            pytest.fail("worker must not claim without the original start evidence")


def test_e2e_in_flight_revocation_and_watchdog_timeout_kill_real_container(e2e_env) -> None:
    """驗證在途 DB 撤權與 Watchdog 本地硬截止皆能強殺真實已啟動的無網路容器且零孤兒殘留。"""
    import time as _time

    admin = e2e_env["admin"]
    big_pdf = _make_pdf([f"page-{i} " + ("synthetic " * 40) for i in range(95)])
    base_parser = create_docker_parser_launcher(e2e_env["parser_img"], docker_context=e2e_env["docker_ctx"])

    def _wait_for_cid(handle) -> str:
        deadline = _time.monotonic() + 5.0
        while _time.monotonic() < deadline:
            cid = handle._read_cid()
            if cid is not None:
                return cid
            _time.sleep(0.01)
        raise AssertionError("真實 Parser 容器尚未寫出 cidfile")

    # 1. Watchdog 本地硬截止：提供充足 TTL 讓容器確實啟動並寫出 cidfile 後再推進時鐘觸發強殺
    job_timeout, ver_timeout, _ = _upload_and_accept_pdf(e2e_env, big_pdf)
    mono_state = {"now": time.monotonic()}
    def clock():
        return mono_state["now"]

    timeout_parser = create_docker_parser_launcher(
        e2e_env["parser_img"], docker_context=e2e_env["docker_ctx"], clock=clock,
    )
    timeout_trace: dict[str, object] = {"launched": 0, "cid": None, "kill_calls": []}

    def _timeout_parse_launcher(pdf_bytes: bytes, hard_deadline: float):
        timeout_trace["launched"] = int(timeout_trace["launched"]) + 1
        handle = timeout_parser(pdf_bytes, hard_deadline)
        orig_wait = handle.wait
        orig_kill = handle.kill_and_reap

        def _wrapped_kill(reap_timeout: float) -> bool:
            ok = orig_kill(reap_timeout)
            timeout_trace["kill_calls"].append(ok)  # type: ignore[union-attr]
            return ok

        def _wrapped_wait(timeout: float):
            if timeout_trace["cid"] is None:
                timeout_trace["cid"] = _wait_for_cid(handle)
                mono_state["now"] += 15.0
                return None
            return orig_wait(timeout)

        handle.kill_and_reap = _wrapped_kill  # type: ignore[method-assign]
        handle.wait = _wrapped_wait  # type: ignore[method-assign]
        return handle

    with Session(e2e_env["b_engine"]) as b_sess, Session(e2e_env["w_engine"]) as w_sess:
        with pytest.raises(TimeoutError):
            execute_supervised_index_job(
                broker_db_factory=lambda: SqlBrokerDatabase(b_sess),
                writer_db_factory=lambda: SqlWriterDatabase(w_sess),
                reconcile_db_factory=lambda: SqlWriterDatabase(Session(e2e_env["w_engine"])),
                expected_tenant_id=e2e_env["tenant_a"],
                job_id=job_timeout,
                fetch_launcher=create_minio_fetch_launcher(e2e_env["storage_cfg"], e2e_env["tenant_a"]),
                parse_launcher=_timeout_parse_launcher,
                permit_ttl_seconds=10,
                safety_margin=0.5,
                verify_interval=20.0,
                clock=clock,
            )
    assert timeout_trace["launched"] == 1
    assert isinstance(timeout_trace["cid"], str) and len(timeout_trace["cid"]) == 64
    assert timeout_trace["kill_calls"] == [True]
    _assert_zero_parser_containers(e2e_env["docker_ctx"])
    with admin.begin() as db:
        row = db.execute(
            text("SELECT status, error_code FROM public.document_index_jobs WHERE id = :j"),
            {"j": job_timeout},
        ).mappings().one()
        assert row["status"] == "failed" and row["error_code"] == "watchdog_timeout"
        assert db.scalar(text("SELECT count(*) FROM public.document_chunks WHERE document_version_id = :v"), {"v": ver_timeout}) == 0

    # 2. 在途 DB 撤權：於容器確實啟動（寫出 cidfile）後撤銷使用者，觸發 Watchdog 42501 強殺真實容器
    job_rev, ver_rev, _ = _upload_and_accept_pdf(e2e_env, big_pdf)
    rev_trace: dict[str, object] = {"launched": 0, "cid": None, "kill_calls": []}

    def _revoking_parse_launcher(pdf_bytes: bytes, hard_deadline: float):
        rev_trace["launched"] = int(rev_trace["launched"]) + 1
        handle = base_parser(pdf_bytes, hard_deadline)
        orig_wait = handle.wait
        orig_kill = handle.kill_and_reap

        def _wrapped_kill(reap_timeout: float) -> bool:
            ok = orig_kill(reap_timeout)
            rev_trace["kill_calls"].append(ok)  # type: ignore[union-attr]
            return ok

        def _wrapped_wait(timeout: float):
            if rev_trace["cid"] is None:
                rev_trace["cid"] = _wait_for_cid(handle)
                with admin.begin() as db:
                    db.execute(text("UPDATE public.users SET status = 'disabled' WHERE id = :u"), {"u": e2e_env["user_a"]})
            return orig_wait(timeout)

        handle.kill_and_reap = _wrapped_kill  # type: ignore[method-assign]
        handle.wait = _wrapped_wait  # type: ignore[method-assign]
        return handle

    try:
        with Session(e2e_env["b_engine"]) as b_sess, Session(e2e_env["w_engine"]) as w_sess:
            with pytest.raises(WorkerAuthorizationError):
                execute_supervised_index_job(
                    broker_db_factory=lambda: SqlBrokerDatabase(b_sess),
                    writer_db_factory=lambda: SqlWriterDatabase(w_sess),
                    reconcile_db_factory=lambda: SqlWriterDatabase(Session(e2e_env["w_engine"])),
                    expected_tenant_id=e2e_env["tenant_a"],
                    job_id=job_rev,
                    fetch_launcher=create_minio_fetch_launcher(e2e_env["storage_cfg"], e2e_env["tenant_a"]),
                    parse_launcher=_revoking_parse_launcher,
                    permit_ttl_seconds=10,
                    verify_interval=0.01,
                )
        assert rev_trace["launched"] == 1
        assert isinstance(rev_trace["cid"], str) and len(rev_trace["cid"]) == 64
        assert rev_trace["kill_calls"] == [True]
        _assert_zero_parser_containers(e2e_env["docker_ctx"])
        with admin.begin() as db:
            row = db.execute(
                text("SELECT status, error_code FROM public.document_index_jobs WHERE id = :j"),
                {"j": job_rev},
            ).mappings().one()
            assert row["status"] == "failed" and row["error_code"] == "authorization_revoked"
            assert db.scalar(text("SELECT count(*) FROM public.document_chunks WHERE document_version_id = :v"), {"v": ver_rev}) == 0
    finally:
        with admin.begin() as db:
            db.execute(text("UPDATE public.users SET status = 'active' WHERE id = :u"), {"u": e2e_env["user_a"]})


@pytest.mark.skipif(os.environ.get("E2E_SYSTEMD_PARSER") != "1", reason="requires systemd Parser deployment")
def test_e2e_systemd_parser_negative_pdfs_and_clean_reap(e2e_env) -> None:
    """正式 systemd 路徑驗證損毀、空白與超頁 PDF 皆遭拒絕、收斂 failed 且清除 parser.pending。"""
    from src import index_systemd_parser

    admin = e2e_env["admin"]
    bad_cases = (
        b"%PDF-1.4\ncorrupt-payload",
        _make_pdf(["   "]),
        _make_pdf(["p"] * 101),
    )
    for bad_pdf in bad_cases:
        job_id, ver_id, _ = _upload_and_accept_pdf(e2e_env, bad_pdf)
        with pytest.raises(WorkerInvalidPayloadError):
            run_job(job_id, deployment=_systemd_deployment(e2e_env))
        assert not (index_systemd_parser._STATE / "parser.pending").exists()
        with admin.begin() as db:
            row = db.execute(
                text("SELECT status, error_code FROM public.document_index_jobs WHERE id = :j"),
                {"j": job_id},
            ).mappings().one()
            assert row["status"] == "failed" and row["error_code"] == "invalid_pdf"
            assert db.scalar(
                text("SELECT count(*) FROM public.document_chunks WHERE document_version_id = :v"),
                {"v": ver_id},
            ) == 0


@pytest.mark.skipif(os.environ.get("E2E_SYSTEMD_PARSER") != "1", reason="requires systemd Parser deployment")
def test_e2e_systemd_parser_output_limit_and_clean_reap(e2e_env, monkeypatch) -> None:
    """以較低的測試上限，觀察真實 Parser 的 stdout 超限及失敗分類。"""
    from src import index_systemd_parser

    monkeypatch.setattr(index_systemd_parser, "_MAX_OUTPUT", 64)
    job_id, ver_id, _ = _upload_and_accept_pdf(e2e_env, _make_pdf(["synthetic output " * 12]))
    with pytest.raises(WorkerInvalidPayloadError):
        run_job(job_id, deployment=_systemd_deployment(e2e_env))
    assert not (index_systemd_parser._STATE / "parser.pending").exists()
    with e2e_env["admin"].connect() as db:
        assert tuple(db.execute(text(
            "SELECT status, error_code FROM public.document_index_jobs WHERE id = :job"
        ), {"job": job_id}).one()) == ("failed", "limit")
        assert db.scalar(text(
            "SELECT count(*) FROM public.document_chunks WHERE document_version_id = :version"
        ), {"version": ver_id}) == 0


def _send_parser_prefix(handle) -> None:
    """放行後只送 PDF 開頭，保持 stdin 開啟以免 Parser 在故障注入前正常完成。"""
    from src.index_systemd_parser import _manager_state

    assert handle.activated and handle.sent == 0
    handle.sent = handle.channel.send(handle.pdf[:5])
    assert 0 < handle.sent < len(handle.pdf)
    state = _manager_state(handle.unit, 3)
    assert state["ActiveState"] == "active" and state["ControlGroup"] == handle.cgroup


@pytest.mark.skipif(os.environ.get("E2E_SYSTEMD_PARSER") != "1", reason="requires systemd Parser deployment")
def test_e2e_systemd_parser_in_flight_revocation_after_activate(e2e_env, monkeypatch) -> None:
    """正式 systemd 路徑於 activate() 放行 PDF 後撤權，驗證終止、清空 cgroup 與零寫回。"""
    from src import document_index_broker, index_systemd_parser

    admin = e2e_env["admin"]
    job_id, ver_id, _ = _upload_and_accept_pdf(e2e_env, _make_pdf(["synthetic in-flight revocation"]))

    observed = []

    def _revoke_in_flight(handle, timeout: float):
        if not observed:
            _send_parser_prefix(handle)
            observed.append(handle)
            with admin.begin() as db:
                db.execute(
                    text("UPDATE public.users SET status = 'disabled' WHERE id = :u"),
                    {"u": e2e_env["user_a"]},
                )
        time.sleep(timeout)
        return None

    monkeypatch.setattr(index_systemd_parser._SystemdParser, "wait", _revoke_in_flight)

    # 使用較短 verify_interval 以確保在解析期間觸發在途重驗
    orig_exec = document_index_broker.execute_supervised_index_job

    def _fast_verify_exec(*args, **kwargs):
        kwargs["verify_interval"] = 0.01
        return orig_exec(*args, **kwargs)

    monkeypatch.setattr("src.document_index_broker.execute_supervised_index_job", _fast_verify_exec)
    try:
        with pytest.raises(WorkerAuthorizationError):
            run_job(job_id, deployment=_systemd_deployment(e2e_env))
    finally:
        with admin.begin() as db:
            db.execute(
                text("UPDATE public.users SET status = 'active' WHERE id = :u"),
                {"u": e2e_env["user_a"]},
            )

    (handle,) = observed
    assert not (index_systemd_parser._STATE / "parser.pending").exists()
    assert handle.process.poll() is not None
    state = index_systemd_parser._manager_state(handle.unit, 3)
    assert state["ActiveState"] in ("inactive", "failed") and not state["Job"] and not state["ControlGroup"]
    with admin.begin() as db:
        row = db.execute(
            text("SELECT status, error_code FROM public.document_index_jobs WHERE id = :j"),
            {"j": job_id},
        ).mappings().one()
        assert row["status"] == "failed" and row["error_code"] == "authorization_revoked"
        assert db.scalar(
            text("SELECT count(*) FROM public.document_chunks WHERE document_version_id = :v"),
            {"v": ver_id},
        ) == 0


@pytest.mark.skipif(os.environ.get("E2E_SYSTEMD_PARSER") != "1", reason="requires systemd Parser deployment")
def test_e2e_systemd_parser_watchdog_deadline_kill_after_activate(e2e_env, monkeypatch) -> None:
    """放行後暫停 Broker 查核，確認真實管理器先終止，跨過原截止後再由 Broker 收斂。"""
    from src import index_systemd_parser

    admin = e2e_env["admin"]
    job_id, ver_id, _ = _upload_and_accept_pdf(e2e_env, _make_pdf(["synthetic in-flight timeout"]))
    observed = []

    def _timeout_in_flight(handle, _timeout: float):
        _send_parser_prefix(handle)
        observed.append(handle)
        assert handle.process.wait(timeout=handle.deadline - time.monotonic()) != 0
        assert time.monotonic() < handle.deadline
        state = index_systemd_parser._manager_state(handle.unit, 3)
        assert state["ActiveState"] == "failed"
        assert state["ExecMainCode"] == "2" and state["ExecMainStatus"] == "9"
        time.sleep(max(0, handle.deadline - time.monotonic()))
        assert time.monotonic() >= handle.deadline
        return None

    monkeypatch.setattr(index_systemd_parser._SystemdParser, "wait", _timeout_in_flight)
    with pytest.raises(TimeoutError):
        run_job(job_id, deployment=_systemd_deployment(e2e_env))

    (handle,) = observed
    assert not (index_systemd_parser._STATE / "parser.pending").exists()
    state = index_systemd_parser._manager_state(handle.unit, 3)
    assert state["ActiveState"] in ("inactive", "failed") and not state["Job"] and not state["ControlGroup"]
    with admin.begin() as db:
        row = db.execute(
            text("SELECT status, error_code FROM public.document_index_jobs WHERE id = :j"),
            {"j": job_id},
        ).mappings().one()
        assert row["status"] == "failed" and row["error_code"] == "watchdog_timeout"
        assert db.scalar(
            text("SELECT count(*) FROM public.document_chunks WHERE document_version_id = :v"),
            {"v": ver_id},
        ) == 0


@pytest.mark.skipif(os.environ.get("E2E_SYSTEMD_PARSER") != "1", reason="requires systemd Parser deployment")
def test_e2e_systemd_parser_broker_clock_deadline_terminates_active_parser(e2e_env, monkeypatch) -> None:
    """只推進 Broker 時鐘，驗證逾期時主動終止仍在接收 PDF 的正式單元。"""
    from src import document_index_broker, index_systemd_parser

    job_id, version_id, _ = _upload_and_accept_pdf(e2e_env, _make_pdf(["synthetic Broker timeout"]))
    clock_shift = 0.0
    reaped = []
    original_execute = document_index_broker.execute_supervised_index_job
    original_reap = index_systemd_parser._SystemdParser.kill_and_reap

    def execute_with_injected_clock(*args, **kwargs):
        kwargs["clock"] = lambda: time.monotonic() + clock_shift
        return original_execute(*args, **kwargs)

    def expire_after_partial_input(handle, _timeout):
        nonlocal clock_shift
        _send_parser_prefix(handle)
        clock_shift = handle.deadline - time.monotonic() + 1.0
        return None

    def verify_active_before_reap(handle, timeout):
        assert clock_shift > 0 and not handle.input_closed
        state = index_systemd_parser._manager_state(handle.unit, 3)
        assert state["ActiveState"] == "active" and state["ControlGroup"] == handle.cgroup
        assert state["InvocationID"] == handle.invocation
        assert handle.process.poll() is None and time.monotonic() < handle.deadline
        outcome = original_reap(handle, timeout)
        reaped.append((handle, outcome))
        return outcome

    monkeypatch.setattr(document_index_broker, "execute_supervised_index_job", execute_with_injected_clock)
    monkeypatch.setattr(index_systemd_parser._SystemdParser, "wait", expire_after_partial_input)
    monkeypatch.setattr(index_systemd_parser._SystemdParser, "kill_and_reap", verify_active_before_reap)
    with pytest.raises(TimeoutError, match="stage permit deadline exceeded"):
        run_job(job_id, deployment=_systemd_deployment(e2e_env))

    ((handle, outcome),) = reaped
    assert outcome and handle.process.poll() is not None
    assert not (index_systemd_parser._STATE / "parser.pending").exists()
    state = index_systemd_parser._manager_state(handle.unit, 3)
    assert state["ActiveState"] in ("inactive", "failed") and not state["Job"] and not state["ControlGroup"]
    with e2e_env["admin"].connect() as db:
        assert tuple(db.execute(text(
            "SELECT status, error_code, lease_token, lease_generation, lease_expires_at, lease_binding_id "
            "FROM public.document_index_jobs WHERE id = :job"
        ), {"job": job_id}).one()) == ("failed", "watchdog_timeout", None, None, None, None)
        assert db.scalar(text(
            "SELECT count(*) FROM public.document_chunks WHERE document_version_id = :version"
        ), {"version": version_id}) == 0
