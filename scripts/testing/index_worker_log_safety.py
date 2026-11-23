"""以一次性 PostgreSQL 與合成文字檢查索引原型的應用程式及資料庫日誌。

這不是正式部署、代理或監控服務的日誌驗收；不會呼叫 MinIO。
"""

import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
import time
from urllib.parse import urlsplit
from uuid import uuid4


MARKER = "SYNTHETIC_DOCUMENT_CONTENT_A72940"
EVENTS = ("INDEX_LOG_PROBE_SUCCESS", "INDEX_LOG_PROBE_REJECT", "INDEX_LOG_PROBE_TIMEOUT",
          "INDEX_LOG_PROBE_COMMIT_UNKNOWN")
POSTGRES = "postgres@sha256:aa6cb33cf4c19c765cefcf48d96176258800870a9a1e930ad126200f9d825139"
CLIENT = "enterprise-ai-operations-agent-api:latest"


def client_probe():
    """以真實 psycopg server bind 和 Worker 例外包裝送出合成文字。"""
    run_id = os.environ.get("INDEX_LOG_RUN", "")
    url = urlsplit(os.environ.get("DATABASE_URL", ""))
    if (not Path("/.dockerenv").exists() or not re.fullmatch(r"index_log_[0-9a-f]{16}", run_id)
            or url.scheme != "postgresql+psycopg" or url.hostname != "db"
            or url.port is not None or url.username != "postgres" or url.path != "/" + run_id
            or url.query or url.fragment):
        raise RuntimeError("probe requires its isolated synthetic database")
    import logging
    import io
    import traceback
    from sqlalchemy import text
    from sqlalchemy.orm import Session
    from src.document_index_worker import (
        Lease, SqlIndexDatabase, WorkerDatabaseError, _transaction, create_index_engine, finish_job,
    )

    engine = create_index_engine(os.environ["DATABASE_URL"])
    captured = io.StringIO()
    logger = logging.getLogger("sqlalchemy.engine")
    handler = logging.StreamHandler(captured)
    old_level = logger.level
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    try:
        with engine.begin() as db:
            db.execute(text("CREATE SCHEMA index_worker"))
            db.execute(text("CREATE TABLE index_worker.log_probe (content text NOT NULL)"))
            db.execute(text("""CREATE FUNCTION index_worker.finish(uuid,uuid,uuid,jsonb)
                RETURNS void LANGUAGE plpgsql AS $$ BEGIN
                RAISE EXCEPTION 'synthetic rejection' USING DETAIL = $4::text;
                END $$"""))
        with engine.begin() as db:
            db.execute(text("SET LOCAL log_statement = 'all'"))
            db.execute(text("DO $$ BEGIN RAISE LOG 'INDEX_LOG_PROBE_SUCCESS'; END $$"))
            assert db.execute(text("SELECT :content AS INDEX_LOG_PROBE_BIND"), {"content": MARKER}).scalar_one() == MARKER
        with Session(engine) as session:
            session.execute(text("DO $$ BEGIN RAISE LOG 'INDEX_LOG_PROBE_REJECT'; END $$"))
            uid = uuid4()
            lease = Lease(uid, uid, uid, uid, uid, f"{uid}/{uid}/{uid}/{uid}.pdf", "a" * 64, 5, uid)
            try:
                finish_job(SqlIndexDatabase(session), lease, [{"content": MARKER}])
            except WorkerDatabaseError as exc:
                if MARKER in "".join(traceback.format_exception(exc)) or exc.__context__ is not None:
                    raise AssertionError("application error leaked synthetic content") from None
            else:
                raise AssertionError("expected rejected transaction")
        with engine.connect() as db:
            db.execute(text("DO $$ BEGIN RAISE LOG 'INDEX_LOG_PROBE_TIMEOUT'; END $$"))
            db.execute(text("SET statement_timeout = '100ms'"))
            try:
                db.execute(text("SELECT :content, pg_sleep(1)"), {"content": MARKER})
            except Exception as exc:
                if getattr(getattr(exc, "orig", None), "sqlstate", None) != "57014":
                    raise AssertionError("unexpected timeout test failure") from None
                db.rollback()
            else:
                raise AssertionError("expected statement timeout")
        with Session(engine) as session:
            session.execute(text("DO $$ BEGIN RAISE LOG 'INDEX_LOG_PROBE_COMMIT_UNKNOWN'; END $$"))
            session.execute(text("INSERT INTO index_worker.log_probe(content) VALUES (:content)"),
                            {"content": MARKER})

            class CommitReplyLost:
                def commit(self):
                    session.commit()
                    raise ConnectionError("synthetic unknown commit " + MARKER)

                def rollback(self):
                    session.rollback()

            try:
                _transaction(CommitReplyLost(), lambda: None)
            except WorkerDatabaseError as exc:
                if MARKER in "".join(traceback.format_exception(exc)) or exc.__context__ is not None:
                    raise AssertionError("unknown commit leaked synthetic content") from None
            else:
                raise AssertionError("expected synthetic unknown commit")
        with engine.connect() as db:
            if db.execute(text("SELECT count(*) FROM index_worker.log_probe")).scalar_one() != 1:
                raise AssertionError("synthetic commit did not persist")
        if "INDEX_LOG_PROBE_BIND" not in captured.getvalue():
            raise AssertionError("expected application log event missing")
        if MARKER in captured.getvalue():
            raise AssertionError("application logger leaked synthetic content")
        print("application synthetic log checks passed")
    finally:
        logger.removeHandler(handler)
        logger.setLevel(old_level)
        engine.dispose()


def main():
    root = Path(__file__).resolve().parents[2]
    context = "desktop-linux" if os.name == "nt" else "default"
    cli = ["docker", "--context", context]
    name = "index-log-" + secrets.token_hex(8)
    run_id = "index_log_" + secrets.token_hex(8)
    env = dict(os.environ, POSTGRES_PASSWORD=secrets.token_hex(24),
               POSTGRES_DB=run_id, INDEX_LOG_RUN=run_id)
    env.pop("DOCKER_HOST", None)
    env["DATABASE_URL"] = "postgresql+psycopg://postgres:" + env["POSTGRES_PASSWORD"] + "@db/" + run_id
    containers = []
    network = None

    def docker(*args, **kwargs):
        return subprocess.run([*cli, *args], env=env, check=True, timeout=120, **kwargs)

    endpoint = docker("context", "inspect", context, "--format", "{{.Endpoints.docker.Host}}",
                      capture_output=True, text=True).stdout.strip()
    if endpoint not in {"npipe:////./pipe/dockerDesktopLinuxEngine", "unix:///var/run/docker.sock"}:
        raise RuntimeError("isolated test requires a local Docker engine")
    try:
        network = docker("network", "create", "--internal", name, capture_output=True, text=True).stdout.strip()
        db = docker("run", "-d", "--pull=never", "--network", network, "--network-alias", "db",
                    "--tmpfs", "/var/lib/postgresql/data", "-e", "POSTGRES_PASSWORD", "-e", "POSTGRES_DB",
                    POSTGRES, "-c", "log_destination=stderr", "-c", "logging_collector=off",
                    "-c", "log_min_messages=info", "-c", "log_statement=none",
                    "-c", "log_min_error_statement=error", "-c", "log_parameter_max_length=0",
                    "-c", "log_parameter_max_length_on_error=0", "-c", "log_error_verbosity=terse",
                    capture_output=True, text=True).stdout.strip()
        containers.append(db)
        for _ in range(60):
            result = subprocess.run([*cli, "exec", db, "pg_isready", "-U", "postgres", "-d", run_id],
                                    env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10)
            if result.returncode == 0:
                break
            time.sleep(1)
        else:
            raise RuntimeError("isolated PostgreSQL did not start")
        client = docker("create", "--pull=never", "--network", network, "--user", "65534:65534",
                        "--workdir", "/app", "--entrypoint", "python", "-e", "DATABASE_URL", "-e", "INDEX_LOG_RUN",
                        "-e", "PYTHONDONTWRITEBYTECODE=1", "-e", "PYTHONPATH=/app",
                        "--mount", f"type=bind,source={root / 'apps/api/src'},target=/app/src,readonly",
                        "--mount", f"type=bind,source={Path(__file__).resolve()},target=/probe.py,readonly",
                        CLIENT, "/probe.py", "--client", capture_output=True, text=True).stdout.strip()
        containers.append(client)
        docker("start", "--attach", client)
        logs = docker("logs", db, capture_output=True, text=True)
        combined = logs.stdout + logs.stderr
        if any(event not in combined for event in EVENTS):
            raise AssertionError("expected synthetic database events missing")
        if "INDEX_LOG_PROBE_BIND" not in combined:
            raise AssertionError("expected bound SELECT database log missing")
        if "synthetic rejection" not in combined or "statement timeout" not in combined:
            raise AssertionError("expected database rejection or timeout log missing")
        if MARKER in combined or MARKER.encode().hex() in combined.lower():
            raise AssertionError("database logs contain synthetic document content")
        print("isolated PostgreSQL synthetic log checks passed")
    finally:
        if containers:
            subprocess.run([*cli, "rm", "-f", *reversed(containers)], env=env, timeout=60,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
        if network:
            subprocess.run([*cli, "network", "rm", network], env=env, timeout=60,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)


if __name__ == "__main__":
    client_probe() if sys.argv[1:] == ["--client"] else main()
