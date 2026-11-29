"""來源驗證在可信工作交易與未來隔離執行器之間的測試。"""

import hashlib
import io
import logging
import threading
import time
import traceback
import unittest
from unittest.mock import MagicMock, patch
from uuid import uuid4

from src.document_index_worker import (Lease, UnsafeWorkerConfiguration, validate_pdf,
                                       validate_source, run_job, claim_job, finish_job,
                                       _supervise_download, WorkerDatabaseError,
                                       SqlIndexDatabase, create_index_engine,
                                       execute_configured_index_job, StorageConfig)


def _sleeping_child(buffer, count, status):
    time.sleep(30)


def _successful_child(buffer, count, status):
    buffer[:5] = b"hello"
    count.value = 5
    status.value = 1


class FakeDatabase:
    def __init__(self, row, fail_commit=False):
        self.row, self.fail_commit = row, fail_commit
        self.committed = False
        self.rolled_back = False
        self.finished = False

    def claim(self, job_id):
        return self.row

    def finish(self, job_id, token, generation, payload):
        self.finished = True

    def commit(self):
        if self.fail_commit:
            raise ConnectionError("unknown commit")
        self.committed = True

    def rollback(self):
        self.rolled_back = True


class WorkerBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.tenant, self.document, self.version, self.generation = (uuid4() for _ in range(4))
        self.data = b"%PDF-1.4\nsynthetic\n%%EOF"
        self.lease = Lease(
            job_id=uuid4(), tenant_id=self.tenant, document_id=self.document,
            version_id=self.version, generation=self.generation,
            storage_key=f"{self.tenant}/{self.document}/{self.version}/{self.generation}.pdf",
            digest=hashlib.sha256(self.data).hexdigest(), expected_size=len(self.data),
            token=uuid4(),
        )

    def test_valid_source_and_pdf(self):
        validate_source(self.lease, self.tenant)
        self.assertEqual(validate_pdf(self.lease, self.data), self.data)

    def test_other_tenant_or_generation_is_rejected(self):
        from dataclasses import replace
        with self.assertRaises(ValueError):
            validate_source(self.lease, uuid4())
        with self.assertRaises(ValueError):
            validate_source(replace(self.lease, generation=uuid4()), self.tenant)

    def test_pdf_size_digest_and_header_are_checked(self):
        from dataclasses import replace
        for lease, data in (
            (self.lease, self.data + b"x"),
            (replace(self.lease, digest="0" * 64), self.data),
            (replace(self.lease, expected_size=None, digest=hashlib.sha256(b"not pdf").hexdigest()), b"not pdf"),
            (replace(self.lease, expected_size=None), b"x" * (10 * 1024 * 1024 + 1)),
        ):
            with self.subTest(size=len(data)):
                with self.assertRaises(ValueError):
                    validate_pdf(lease, data)

    def test_entry_fails_closed_without_supervised_runtime(self):
        with patch("src.document_index_worker.execute_configured_index_job") as execute:
            with self.assertRaises(UnsafeWorkerConfiguration):
                run_job(self.lease.job_id)
            with self.assertRaises(UnsafeWorkerConfiguration):
                run_job(self.lease.job_id, deployment={"tenant_id": self.tenant})
            execute.assert_not_called()

    def test_configured_execution_rejects_invalid_identity_before_starting_dependencies(self):
        config = StorageConfig("localhost:9000", "synthetic", "access", "secret")
        with patch("src.document_index_launchers.create_minio_fetch_launcher") as fetch:
            with self.assertRaises(ValueError):
                execute_configured_index_job(
                    broker_engine=object(), writer_engine=object(), storage_config=config,
                    tenant_id="invalid", job_id=self.lease.job_id,
                    parser_image="parser@sha256:" + "a" * 64,
                )
        fetch.assert_not_called()

    def test_configured_execution_uses_distinct_sessions_and_closes_them_on_failure(self):
        broker_engine, writer_engine = object(), object()
        broker_session, writer_session = MagicMock(), MagicMock()
        broker_closed = threading.Event()
        broker_session.close.side_effect = broker_closed.set
        broker_session.__enter__.return_value = broker_session
        writer_session.__enter__.return_value = writer_session
        config = StorageConfig("localhost:9000", "synthetic", "access", "secret")
        with (patch("sqlalchemy.orm.Session", side_effect=[broker_session, writer_session]) as session,
              patch("src.document_index_launchers.create_minio_fetch_launcher") as fetch,
              patch("src.document_index_launchers.create_docker_parser_launcher") as parser,
              patch("src.document_index_broker.execute_supervised_index_job",
                    side_effect=RuntimeError("synthetic failure")) as execute):
            with self.assertRaisesRegex(RuntimeError, "synthetic failure"):
                execute_configured_index_job(
                    broker_engine=broker_engine, writer_engine=writer_engine, storage_config=config,
                    tenant_id=self.tenant, job_id=self.lease.job_id,
                    parser_image="parser@sha256:" + "a" * 64, docker_context="default",
                )
        self.assertEqual([call.args[0] for call in session.call_args_list], [broker_engine, writer_engine])
        fetch.assert_called_once_with(config, self.tenant)
        parser.assert_called_once_with("parser@sha256:" + "a" * 64, docker_context="default")
        self.assertEqual(execute.call_args.kwargs["expected_tenant_id"], self.tenant)
        self.assertEqual(execute.call_args.kwargs["job_id"], self.lease.job_id)
        self.assertTrue(broker_closed.wait(2))
        broker_session.close.assert_called_once()
        writer_session.__exit__.assert_called_once()

    def test_claim_returns_lease_only_after_successful_commit(self):
        row = {key: getattr(self.lease, key) for key in (
            "job_id", "document_id", "version_id", "generation", "storage_key",
            "digest", "expected_size", "token")}
        db = FakeDatabase(row)
        self.assertEqual(claim_job(db, self.tenant, self.lease.job_id), self.lease)
        self.assertTrue(db.committed)
        db = FakeDatabase(row, fail_commit=True)
        with self.assertRaises(WorkerDatabaseError):
            claim_job(db, self.tenant, self.lease.job_id)
        self.assertTrue(db.rolled_back)

    def test_finish_commit_unknown_is_not_retried_or_converted_to_failure(self):
        db = FakeDatabase(None, fail_commit=True)
        with self.assertRaises(WorkerDatabaseError):
            finish_job(db, self.lease, [{"content": "example"}])
        self.assertTrue(db.finished)
        self.assertTrue(db.rolled_back)

    def test_download_supervisor_returns_only_after_child_exits(self):
        self.assertEqual(_supervise_download(_successful_child, (), timeout=10), b"hello")

    def test_download_supervisor_kills_child_on_timeout(self):
        with self.assertRaises(TimeoutError):
            _supervise_download(_sleeping_child, (), timeout=0.5)

    def test_database_error_and_traceback_never_expose_synthetic_content(self):
        marker = "SYNTHETIC-PRIVATE-CONTENT-9438"

        class FailingDatabase(FakeDatabase):
            def finish(self, job_id, token, generation, payload):
                raise ValueError("database detail " + marker)

        try:
            finish_job(FailingDatabase(None), self.lease, [{"content": marker}])
        except WorkerDatabaseError as exc:
            self.assertIsNone(exc.__context__)
            self.assertIsNone(exc.__cause__)
            self.assertNotIn(marker, "".join(traceback.format_exception(exc)))
        else:
            self.fail("expected sanitized database error")

    def test_unsafe_database_engine_is_rejected(self):
        class Bind:
            hide_parameters = False
        class Session:
            def get_bind(self):
                return Bind()
        with self.assertRaises(UnsafeWorkerConfiguration):
            SqlIndexDatabase(Session())

    def test_debug_result_logging_is_rejected_before_connecting(self):
        logger = logging.getLogger("sqlalchemy.engine.Engine")
        previous = logger.level
        logger.setLevel(logging.DEBUG)
        try:
            with self.assertRaises(UnsafeWorkerConfiguration):
                create_index_engine("sqlite://")
        finally:
            logger.setLevel(previous)

    def test_debug_result_logging_enabled_after_adapter_creation_is_rejected(self):
        class Bind:
            hide_parameters = True
            echo = False
            _index_worker_dedicated = True
            logger = logging.getLogger("sqlalchemy.engine.Engine")
        class Session:
            def get_bind(self):
                return Bind()
        adapter = SqlIndexDatabase(Session())
        logger = logging.getLogger("sqlalchemy.engine.Engine")
        previous = logger.level
        logger.setLevel(logging.DEBUG)
        try:
            with self.assertRaises(UnsafeWorkerConfiguration):
                adapter.finish(uuid4(), uuid4(), uuid4(), [{"content": "synthetic"}])
        finally:
            logger.setLevel(previous)

    def test_engine_redaction_settings_are_rechecked_before_each_operation(self):
        class Bind:
            hide_parameters = True
            echo = False
            _index_worker_dedicated = True
            logger = logging.getLogger("sqlalchemy.engine.Engine")
        class Session:
            def __init__(self):
                self.bind = Bind()
                self.executed = False
            def get_bind(self):
                return self.bind
            def execute(self, *args, **kwargs):
                self.executed = True
                raise AssertionError("SQL must not be executed")
        for field, value in (("hide_parameters", False), ("echo", "debug")):
            with self.subTest(field=field):
                session = Session()
                adapter = SqlIndexDatabase(session)
                setattr(session.bind, field, value)
                with self.assertRaises(UnsafeWorkerConfiguration):
                    adapter.finish(uuid4(), uuid4(), uuid4(), [{"content": "synthetic"}])
                self.assertFalse(session.executed)

    def test_process_is_killed_and_reaped_when_parent_is_interrupted(self):
        class Process:
            alive = True
            joins = 0
            killed = False
            closed = False
            def start(self): pass
            def join(self, timeout):
                self.joins += 1
                if self.joins == 1:
                    raise KeyboardInterrupt()
                self.alive = False
            def is_alive(self): return self.alive
            def kill(self): self.killed = True
            def close(self): self.closed = True
        process = Process()
        class Context:
            def RawArray(self, *args): return bytearray(1)
            def Value(self, *args): return None
            def Process(self, *args, **kwargs): return process
        with patch("src.document_index_worker.multiprocessing.get_context", return_value=Context()):
            with self.assertRaises(KeyboardInterrupt):
                _supervise_download(_sleeping_child, (), timeout=1)
        self.assertTrue(process.killed and process.closed)
        self.assertEqual(process.joins, 2)

    def test_real_sqlalchemy_logging_redacts_bound_content(self):
        try:
            from sqlalchemy.orm import Session
        except ImportError:
            self.skipTest("SQLAlchemy 僅安裝於測試容器")
        marker = "SYNTHETIC-PRIVATE-CONTENT-9438"
        output = io.StringIO()
        logger = logging.getLogger("sqlalchemy.engine")
        prior = logger.level
        handler = logging.StreamHandler(output)
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)
        engine = create_index_engine("sqlite://")
        try:
            with Session(engine) as session:
                try:
                    finish_job(SqlIndexDatabase(session), self.lease, [{"content": marker}])
                except WorkerDatabaseError as exc:
                    self.assertIsNone(exc.__context__)
                    self.assertNotIn(marker, "".join(traceback.format_exception(exc)))
                else:
                    self.fail("expected database error")
            self.assertNotIn(marker, output.getvalue())
        finally:
            engine.dispose()
            logger.removeHandler(handler)
            logger.setLevel(prior)

    def test_real_engine_and_session_bind_drift_are_rejected(self):
        try:
            from sqlalchemy.orm import Session
        except ImportError:
            self.skipTest("SQLAlchemy 僅安裝於測試容器")
        for change in ("hide_parameters", "echo", "bind"):
            with self.subTest(change=change):
                engine = create_index_engine("sqlite://")
                other = None
                try:
                    with Session(engine) as session:
                        adapter = SqlIndexDatabase(session)
                        if change == "hide_parameters":
                            engine.hide_parameters = False
                        elif change == "echo":
                            engine.echo = "debug"
                        else:
                            other = create_index_engine("sqlite://")
                            other.hide_parameters = False
                            session.bind = other
                        with patch.object(session, "execute", side_effect=AssertionError("SQL executed")) as execute:
                            with self.assertRaises(UnsafeWorkerConfiguration):
                                adapter.finish(uuid4(), uuid4(), uuid4(), [{"content": "synthetic"}])
                            execute.assert_not_called()
                finally:
                    engine.dispose()
                    if other is not None:
                        other.dispose()


if __name__ == "__main__":
    unittest.main()
