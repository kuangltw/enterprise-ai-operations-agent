"""Python 可信 Broker / Writer / Watchdog 執行層純模擬單元測試。"""

from datetime import datetime, timedelta, timezone
import hashlib
import json
import logging
import threading
import time
import traceback
import unittest
from unittest.mock import patch
from uuid import uuid4

from src.document_index_broker import (
    BrokerLease,
    SqlBrokerDatabase,
    SqlWriterDatabase,
    StagePermit,
    WorkerAuthorizationError,
    WorkerCommitUnknownError,
    WorkerInvalidPayloadError,
    claim_broker_lease,
    commit_chunks_with_reconcile,
    compute_completion_hash,
    execute_supervised_index_job,
    issue_stage_permit,
    run_with_stage_watchdog,
    _BrokerSessionOwner,
    _renew_bounded,
)
from src.document_index_worker import UnsafeWorkerConfiguration, WorkerDatabaseError, run_job


class BrokerSessionOwnershipTests(unittest.TestCase):
    def test_completed_or_failed_renewal_closes_once_after_release(self):
        for fail in (False, True):
            with self.subTest(fail=fail):
                closed = threading.Event()
                calls = []
                class Session:
                    def close(self):
                        calls.append("close")
                        closed.set()
                class Database:
                    def renew_stage_permit(self, *args):
                        if fail:
                            raise RuntimeError("synthetic failure")
                        return datetime.now(timezone.utc)
                    def commit(self): pass
                    def rollback(self): pass
                db = Database()
                db._session_owner = _BrokerSessionOwner(Session())
                lease = type("Lease", (), {"job_id": uuid4(), "token": uuid4(), "generation": uuid4()})()
                permit = type("Permit", (), {"permit_id": uuid4()})()
                if fail:
                    with self.assertRaises(WorkerDatabaseError):
                        _renew_bounded(db, lease, permit, 30, 2)
                else:
                    self.assertIsInstance(_renew_bounded(db, lease, permit, 30, 2), datetime)
                db._session_owner.request_close()
                db._session_owner.request_close()
                self.assertTrue(closed.wait(2))
                self.assertEqual(calls, ["close"])

    def test_timed_out_renewal_keeps_session_until_background_transaction_finishes(self):
        started, release, closed = threading.Event(), threading.Event(), threading.Event()
        calls = []
        class Session:
            def close(self):
                calls.append("close")
                closed.set()
        class Database:
            def renew_stage_permit(self, *args):
                started.set()
                release.wait(5)
                calls.append("renew_done")
                return datetime.now(timezone.utc)
            def commit(self): calls.append("commit")
            def rollback(self): calls.append("rollback")
        session = Session()
        db = Database()
        db._session_owner = _BrokerSessionOwner(session)
        lease = type("Lease", (), {"job_id": uuid4(), "token": uuid4(), "generation": uuid4()})()
        permit = type("Permit", (), {"permit_id": uuid4()})()
        try:
            with self.assertRaises(TimeoutError):
                _renew_bounded(db, lease, permit, 30, 0.1)
            self.assertTrue(started.is_set())
            db._session_owner.request_close()
            self.assertFalse(closed.wait(0.05))
        finally:
            release.set()
        self.assertTrue(closed.wait(2))
        self.assertEqual(calls, ["renew_done", "commit", "close"])


class _FakeClock:
    def __init__(self, start: float = 100.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, delta: float) -> float:
        self.now += delta
        return self.now


class _FakeHandle:
    def __init__(
        self,
        *,
        exit_after: int | None = 1,
        exit_code: int = 0,
        result: bytes = b"ok",
        clock: _FakeClock | None = None,
        step_per_wait: float = 0.2,
        reap_succeeds: bool = True,
    ):
        self.exit_after = exit_after
        self.exit_code = exit_code
        self.result = result
        self.clock = clock
        self.step_per_wait = step_per_wait
        self.reap_succeeds = reap_succeeds
        self.waits = 0
        self.killed = False
        self.reaped = False
        self.discarded = False
        self._done = False

    def poll(self):
        return self.exit_code if self._done else None

    def wait(self, timeout: float):
        self.waits += 1
        if self.clock is not None:
            self.clock.advance(min(timeout, self.step_per_wait) if timeout > 0 else 0.0)
        if self.exit_after is not None and self.waits >= self.exit_after:
            self._done = True
            return self.exit_code
        return None

    def kill_and_reap(self, timeout: float) -> bool:
        self.killed = True
        self.reaped = self.reap_succeeds
        self._done = self.reap_succeeds
        return self.reap_succeeds

    def read_result(self) -> bytes:
        return self.result

    def discard(self) -> None:
        self.discarded = True
        self.result = b""


class _FakeSqlError(Exception):
    def __init__(self, message: str, sqlstate: str | None = None) -> None:
        super().__init__(message)
        self.orig = type("Orig", (), {"sqlstate": sqlstate})() if sqlstate else None


class _FakeBrokerDB:
    def __init__(self, *, claim_row=None, renew_behavior=None, issue_behavior=None):
        self.claim_row = claim_row
        self.renew_behavior = renew_behavior or []
        self.issue_behavior = issue_behavior or []
        self.renew_calls = 0
        self.issue_calls = 0
        self.cancelled: list[tuple] = []
        self.failed: list[tuple] = []
        self.reconcile_calls: list[tuple] = []
        self.reconcile_result = "completed_match"
        self.committed = False
        self.rolled_back = False
        self.fail_commit = False
        self.closed = False

    def claim(self, job_id):
        return self.claim_row

    def issue_stage_permit(self, job_id, token, generation, stage, ttl_seconds, prev_permit_id):
        idx = self.issue_calls
        self.issue_calls += 1
        if idx < len(self.issue_behavior):
            action = self.issue_behavior[idx]
            if isinstance(action, BaseException):
                raise action
            return action
        now = datetime(2026, 11, 23, 12, 0, 0, tzinfo=timezone.utc)
        return {
            "permit_id": uuid4(),
            "stage": stage,
            "issued_at": now,
            "expires_at": now + timedelta(seconds=ttl_seconds),
        }

    def renew_stage_permit(self, job_id, token, generation, permit_id, ttl_seconds):
        idx = self.renew_calls
        self.renew_calls += 1
        if idx < len(self.renew_behavior):
            action = self.renew_behavior[idx]
            if callable(action):
                return action()
            if isinstance(action, BaseException):
                raise action
            return action
        return datetime(2026, 11, 23, 12, 0, 40, tzinfo=timezone.utc)

    def fail(self, job_id, token, generation, reason):
        self.failed.append((job_id, token, generation, reason))

    def cancel_lease(self, job_id, token, generation, binding_id, reason="cancelled"):
        self.cancelled.append((job_id, token, generation, binding_id, reason))
        return True

    def reconcile_completion(self, job_id, token, generation, expected_hash):
        self.reconcile_calls.append((job_id, token, generation, expected_hash))
        if isinstance(self.reconcile_result, BaseException):
            raise self.reconcile_result
        return self.reconcile_result

    def commit(self):
        if self.fail_commit:
            raise ConnectionError("unknown commit")
        self.committed = True

    def rollback(self):
        self.rolled_back = True

    def close(self):
        self.closed = True


class _FakeWriterDB:
    def __init__(self, *, finish_exc=None, fail_commit=False, reconcile_result="completed_match"):
        self.finish_exc = finish_exc
        self.fail_commit = fail_commit
        self.reconcile_result = reconcile_result
        self.finish_calls = 0
        self.reconcile_calls: list[tuple] = []
        self.committed = False
        self.rolled_back = False
        self.closed = False

    def finish(self, job_id, token, generation, permit_id, payload):
        self.finish_calls += 1
        if self.finish_exc is not None:
            raise self.finish_exc
        return compute_completion_hash(payload)

    def reconcile_completion(self, job_id, token, generation, expected_hash):
        self.reconcile_calls.append((job_id, token, generation, expected_hash))
        if isinstance(self.reconcile_result, BaseException):
            raise self.reconcile_result
        return self.reconcile_result

    def commit(self):
        if self.fail_commit:
            raise ConnectionError("unknown commit")
        self.committed = True

    def rollback(self):
        self.rolled_back = True

    def close(self):
        self.closed = True


class BrokerAndWatchdogTests(unittest.TestCase):
    def setUp(self):
        self.tenant = uuid4()
        self.doc = uuid4()
        self.ver = uuid4()
        self.gen = uuid4()
        self.job_id = uuid4()
        self.token = uuid4()
        self.binding_id = uuid4()
        self.pdf = b"%PDF-1.4\nsynthetic\n%%EOF"
        self.claim_row = {
            "job_id": self.job_id,
            "document_id": self.doc,
            "version_id": self.ver,
            "generation": self.gen,
            "storage_key": f"{self.tenant}/{self.doc}/{self.ver}/{self.gen}.pdf",
            "digest": hashlib.sha256(self.pdf).hexdigest(),
            "expected_size": len(self.pdf),
            "token": self.token,
            "binding_id": self.binding_id,
            "expires_at": datetime(2026, 11, 23, 12, 2, 0, tzinfo=timezone.utc),
        }

    def test_renewed_parse_permit_allows_finish_after_initial_deadline(self):
        clock = _FakeClock(100.0)
        db = _FakeBrokerDB(claim_row=self.claim_row)
        lease = claim_broker_lease(db, self.tenant, self.job_id, clock=clock)
        fetch_permit = issue_stage_permit(db, lease, "fetch", ttl_seconds=30, clock=clock)
        permit = issue_stage_permit(db, lease, "parse", ttl_seconds=30, prev_permit=fetch_permit, clock=clock)
        handle = _FakeHandle(exit_after=34, result=b"parsed", clock=clock, step_per_wait=1.0)
        result = run_with_stage_watchdog(db, lease, permit, lambda _: handle, verify_interval=5.0, clock=clock)
        self.assertGreater(clock(), permit.deadline_mono)
        self.assertGreater(db.renew_calls, 0)
        self.assertGreater(result.permit.deadline_mono, permit.deadline_mono)
        self.assertLessEqual(result.permit.deadline_mono, lease.lease_deadline_mono)
        writer = _FakeWriterDB()
        chunks = [{"page_start": 1, "page_end": 1, "content": "合成內容", "parser_version": "p", "chunker_version": "c"}]
        commit_chunks_with_reconcile(writer, lease, result.permit, chunks,
                                     reconcile_db_factory=lambda: _FakeWriterDB(), clock=clock)
        self.assertEqual(writer.finish_calls, 1)
        clock.now = lease.lease_deadline_mono
        expired_writer = _FakeWriterDB()
        with self.assertRaises(TimeoutError):
            commit_chunks_with_reconcile(expired_writer, lease, result.permit, chunks,
                                         reconcile_db_factory=lambda: _FakeWriterDB(), clock=clock)
        self.assertEqual(expired_writer.finish_calls, 0)

    def test_stage_result_references_are_cleared_on_failure(self):
        now = datetime(2026, 11, 23, 12, 0, 0, tzinfo=timezone.utc)
        for mode in ("revoked", "bad_parse"):
            clock = _FakeClock(100.0)
            behavior = ([{"permit_id": uuid4(), "stage": "fetch", "issued_at": now,
                          "expires_at": now + timedelta(seconds=20)},
                         _FakeSqlError("revoked", sqlstate="42501")] if mode == "revoked" else None)
            broker = _FakeBrokerDB(claim_row=self.claim_row, issue_behavior=behavior)
            try:
                execute_supervised_index_job(
                    broker_db_factory=lambda: broker, writer_db_factory=_FakeWriterDB,
                    reconcile_db_factory=_FakeWriterDB, expected_tenant_id=self.tenant,
                    job_id=self.job_id, clock=clock,
                    fetch_launcher=lambda *_: _FakeHandle(result=self.pdf, clock=clock),
                    parse_launcher=lambda *_: _FakeHandle(
                        result=json.dumps({"parser_version": "p", "pages": ["bad\u0000text"]}).encode(), clock=clock),
                )
                self.fail("synthetic failure expected")
            except (WorkerAuthorizationError, WorkerInvalidPayloadError) as exc:
                tb = exc.__traceback__
                while tb and tb.tb_frame.f_code.co_name != "execute_supervised_index_job":
                    tb = tb.tb_next
                self.assertIsNotNone(tb)
                values = tb.tb_frame.f_locals
                self.assertIsNone(values.get("fetch_result"))
                self.assertIsNone(values.get("parse_result"))

    def test_watchdog_reaps_even_if_wait_reports_unknown_cleanup(self):
        clock = _FakeClock(100.0)
        db = _FakeBrokerDB(claim_row=self.claim_row)
        lease = claim_broker_lease(db, self.tenant, self.job_id, clock=clock)
        permit = issue_stage_permit(db, lease, "fetch", ttl_seconds=10, clock=clock)

        class FailedCleanupHandle(_FakeHandle):
            def wait(self, timeout):
                raise RuntimeError("parser cleanup unconfirmed")

            def poll(self):
                raise AssertionError("poll cannot establish daemon cleanup")

        for reap_succeeds in (True, False):
            handle = FailedCleanupHandle(reap_succeeds=reap_succeeds)
            with self.subTest(reap_succeeds=reap_succeeds):
                with self.assertRaisesRegex(RuntimeError, "cleanup unconfirmed"):
                    run_with_stage_watchdog(db, lease, permit, lambda _: handle, clock=clock)
                self.assertTrue(handle.killed)
                self.assertTrue(handle.discarded)

    def test_watchdog_reports_unknown_when_reap_or_discard_raises(self):
        clock = _FakeClock(100.0)
        db = _FakeBrokerDB(claim_row=self.claim_row)
        lease = claim_broker_lease(db, self.tenant, self.job_id, clock=clock)
        permit = issue_stage_permit(db, lease, "fetch", ttl_seconds=10, clock=clock)

        class BrokenCleanupHandle(_FakeHandle):
            def __init__(self, broken):
                super().__init__()
                self.broken = broken

            def wait(self, timeout):
                raise ValueError("synthetic stage error")

            def kill_and_reap(self, timeout):
                self.killed = True
                if self.broken == "reap":
                    raise OSError("synthetic reap error")
                return True

            def discard(self):
                self.discarded = True
                if self.broken == "discard":
                    raise OSError("synthetic discard error")

        for broken in ("reap", "discard"):
            handle = BrokenCleanupHandle(broken)
            with self.subTest(broken=broken):
                with self.assertRaisesRegex(RuntimeError, "supervised stage cleanup unconfirmed"):
                    run_with_stage_watchdog(db, lease, permit, lambda _: handle, clock=clock)
                self.assertTrue(handle.killed)
                self.assertTrue(handle.discarded)

    def test_watchdog_does_not_retry_reap_after_cleanup_failure(self):
        clock = _FakeClock(100.0)
        db = _FakeBrokerDB(claim_row=self.claim_row)
        lease = claim_broker_lease(db, self.tenant, self.job_id, clock=clock)
        permit = issue_stage_permit(db, lease, "fetch", ttl_seconds=10, clock=clock)

        class UnreapableHandle(_FakeHandle):
            def __init__(self):
                super().__init__()
                self.reap_calls = []

            def wait(self, timeout):
                clock.advance(30.0)
                return None

            def kill_and_reap(self, timeout):
                self.reap_calls.append(timeout)
                clock.advance(timeout)
                return False

        handle = UnreapableHandle()
        with self.assertRaises(RuntimeError):
            run_with_stage_watchdog(db, lease, permit, lambda _: handle, clock=clock, reap_timeout=1.0)
        self.assertEqual(handle.reap_calls, [1.0])
        self.assertTrue(handle.discarded)

    def test_interface_segregation_and_engine_drift_rejected(self):
        class Bind:
            hide_parameters = True
            echo = False
            _index_worker_dedicated = True
            logger = logging.getLogger("sqlalchemy.engine.Engine")

        class Session:
            def __init__(self):
                self.bind = Bind()

            def get_bind(self):
                return self.bind

            def execute(self, *args, **kwargs):
                raise AssertionError("must not execute SQL on drifted engine")

        broker = SqlBrokerDatabase(Session())
        writer = SqlWriterDatabase(Session())
        self.assertFalse(hasattr(broker, "finish"))
        self.assertFalse(hasattr(broker, "cancel_job"))
        self.assertFalse(hasattr(writer, "claim"))
        self.assertFalse(hasattr(writer, "issue_stage_permit"))
        self.assertFalse(hasattr(writer, "cancel_job"))
        self.assertFalse(hasattr(writer, "cancel_lease"))

        broker.session.bind.hide_parameters = False
        with self.assertRaises(UnsafeWorkerConfiguration):
            broker.issue_stage_permit(self.job_id, self.token, self.gen, "fetch")
        with self.assertRaises(UnsafeWorkerConfiguration):
            broker.cancel_lease(self.job_id, self.token, self.gen, self.binding_id, "cancelled")
        writer.session.bind.echo = True
        with self.assertRaises(UnsafeWorkerConfiguration):
            writer.finish(self.job_id, self.token, self.gen, uuid4(), [])

        with self.assertRaises(UnsafeWorkerConfiguration):
            execute_supervised_index_job(
                broker_db_factory=lambda: broker,
                writer_db_factory=lambda: broker,
                reconcile_db_factory=lambda: writer,
                expected_tenant_id=self.tenant,
                job_id=self.job_id,
                fetch_launcher=lambda *_: None,
                parse_launcher=lambda *_: None,
            )

    def test_claim_rejects_mismatched_tenant_storage_key_prefix(self):
        bad_row = {**self.claim_row, "storage_key": f"{uuid4()}/{self.doc}/{self.ver}/{self.gen}.pdf"}
        db = _FakeBrokerDB(claim_row=bad_row)
        with self.assertRaises(ValueError):
            claim_broker_lease(db, self.tenant, self.job_id)

    def test_compute_completion_hash_rejects_malformed_nul_and_supports_utf8(self):
        chunks = [{
            "page_start": 1,
            "page_end": 1,
            "content": "合成中文內容",
            "parser_version": "解析-v1",
            "chunker_version": "切分-c1",
        }]
        h = compute_completion_hash(chunks)
        self.assertEqual(len(h), 64)

        for bad in (
            [],
            [{"content": "SYNTHETIC-SECRET", "parser_version": "p", "chunker_version": "c"}],
            [{"page_start": True, "page_end": 1, "content": "SYNTHETIC-SECRET", "parser_version": "p", "chunker_version": "c"}],
            [{"page_start": 1.5, "page_end": 1, "content": "SYNTHETIC-SECRET", "parser_version": "p", "chunker_version": "c"}],
            [{"page_start": 2, "page_end": 1, "content": "SYNTHETIC-SECRET", "parser_version": "p", "chunker_version": "c"}],
            [{"page_start": 1, "page_end": 1, "content": "   ", "parser_version": "p", "chunker_version": "c"}],
            [{"page_start": 1, "page_end": 1, "content": "bad\x00nul", "parser_version": "p", "chunker_version": "c"}],
            [{"page_start": 1, "page_end": 1, "content": "SYNTHETIC-SECRET", "parser_version": "p", "chunker_version": "c", "extra": 1}],
        ):
            with self.subTest(bad=bad), self.assertRaises(WorkerInvalidPayloadError) as exc:
                compute_completion_hash(bad)
            self.assertNotIn("SYNTHETIC-SECRET", str(exc.exception))

    def test_watchdog_bounded_renew_wall_clock_jump_blocking_db_and_reap_failure(self):
        # 1. 成功續發一次並於退出後呼叫 handle.discard()；牆上時鐘大幅跳變不影響單調時鐘
        clock = _FakeClock(100.0)
        db = _FakeBrokerDB(claim_row=self.claim_row)
        lease = claim_broker_lease(db, self.tenant, self.job_id, clock=clock)
        permit = issue_stage_permit(db, lease, "fetch", ttl_seconds=10, clock=clock)
        db.renew_behavior = [permit.issued_at + timedelta(seconds=20)]
        h_ok = _FakeHandle(exit_after=7, result=b"pdf-data", clock=clock, step_per_wait=0.2)
        with patch("src.document_index_broker.time.time", side_effect=[1000.0, 9999999.0, 1.0]):
            out = run_with_stage_watchdog(
                db, lease, permit, lambda _: h_ok, verify_interval=1.0, renew_ttl_seconds=10, clock=clock
            )
        self.assertEqual(out.output, b"pdf-data")
        self.assertEqual(db.renew_calls, 1)
        self.assertTrue(h_ok.discarded)

        # 2. 續發收到 42501 撤權 -> 強殺、丟棄、cancel_lease("authorization_revoked")
        clock2 = _FakeClock(200.0)
        db2 = _FakeBrokerDB(
            claim_row=self.claim_row,
            renew_behavior=[_FakeSqlError("revoked SYNTHETIC-SECRET", sqlstate="42501")],
        )
        lease2 = claim_broker_lease(db2, self.tenant, self.job_id, clock=clock2)
        permit2 = issue_stage_permit(db2, lease2, "parse", prev_permit=permit, ttl_seconds=20, clock=clock2)
        h_rev = _FakeHandle(exit_after=None, result=b"secret-output", clock=clock2, step_per_wait=0.5)
        with self.assertRaises(WorkerAuthorizationError) as exc:
            run_with_stage_watchdog(db2, lease2, permit2, lambda _: h_rev, verify_interval=1.0, clock=clock2)
        self.assertTrue(h_rev.killed and h_rev.reaped and h_rev.discarded)
        self.assertIsNone(exc.exception.__context__)
        self.assertNotIn("SYNTHETIC-SECRET", "".join(traceback.format_exception(exc.exception)))
        self.assertEqual(
            db2.cancelled,
            [(self.job_id, self.token, self.gen, self.binding_id, "authorization_revoked")],
        )

        # 3. renew_stage_permit 阻塞超過 hard_deadline -> 背景執行緒逾時，絕不阻塞主迴圈、強殺子程序且不併發碰同 Session
        clock3 = _FakeClock(300.0)
        db3 = _FakeBrokerDB(
            claim_row=self.claim_row,
            renew_behavior=[lambda: (time.sleep(1.5), datetime(2026, 11, 23, 12, 5, 0, tzinfo=timezone.utc))[1]],
        )
        lease3 = claim_broker_lease(db3, self.tenant, self.job_id, clock=clock3)
        permit3 = issue_stage_permit(db3, lease3, "fetch", ttl_seconds=1, clock=clock3, safety_margin=0.2)
        h_hang = _FakeHandle(exit_after=None, result=b"secret", clock=clock3, step_per_wait=0.3)
        start_wall = time.monotonic()
        with self.assertRaises(TimeoutError):
            run_with_stage_watchdog(
                db3, lease3, permit3, lambda _: h_hang, verify_interval=0.2, safety_margin=0.2, clock=clock3
            )
        self.assertLess(time.monotonic() - start_wall, 1.0)
        self.assertTrue(h_hang.killed and h_hang.discarded)
        self.assertEqual(db3.cancelled, [])

        # 4. 子程序剛好於 hard_deadline 之後自然退出 -> 一律丟棄輸出並以逾時拒絕
        clock4 = _FakeClock(400.0)
        db4 = _FakeBrokerDB(claim_row=self.claim_row)
        lease4 = claim_broker_lease(db4, self.tenant, self.job_id, clock=clock4)
        permit4 = issue_stage_permit(db4, lease4, "fetch", ttl_seconds=1, clock=clock4, safety_margin=0.8)
        h_late = _FakeHandle(exit_after=1, result=b"late-secret", clock=clock4, step_per_wait=0.25)
        with self.assertRaises(TimeoutError):
            run_with_stage_watchdog(db4, lease4, permit4, lambda _: h_late, verify_interval=5.0, safety_margin=0.8, clock=clock4)
        self.assertTrue(h_late.discarded)
        self.assertEqual(
            db4.cancelled,
            [(self.job_id, self.token, self.gen, self.binding_id, "watchdog_timeout")],
        )

        # 5. kill_and_reap 回 False -> 拋 RuntimeError 並仍丟棄輸出
        clock5 = _FakeClock(500.0)
        db5 = _FakeBrokerDB(claim_row=self.claim_row)
        lease5 = claim_broker_lease(db5, self.tenant, self.job_id, clock=clock5)
        permit5 = issue_stage_permit(db5, lease5, "fetch", ttl_seconds=1, clock=clock5, safety_margin=0.5)
        h_unreaped = _FakeHandle(exit_after=None, clock=clock5, step_per_wait=0.6, reap_succeeds=False)
        with self.assertRaises(RuntimeError):
            run_with_stage_watchdog(db5, lease5, permit5, lambda _: h_unreaped, verify_interval=5.0, clock=clock5)
        self.assertTrue(h_unreaped.discarded)

        # 6. BaseException 中斷仍強制殺掉並清理
        class _InterruptHandle(_FakeHandle):
            def wait(self, timeout):
                raise KeyboardInterrupt()

        h_int = _InterruptHandle()
        clock6 = _FakeClock(600.0)
        db6 = _FakeBrokerDB(claim_row=self.claim_row)
        lease6 = claim_broker_lease(db6, self.tenant, self.job_id, clock=clock6)
        permit6 = issue_stage_permit(db6, lease6, "fetch", ttl_seconds=10, clock=clock6)
        with self.assertRaises(KeyboardInterrupt):
            run_with_stage_watchdog(db6, lease6, permit6, lambda _: h_int, clock=clock6)
        self.assertTrue(h_int.killed and h_int.reaped and h_int.discarded)

    def test_finish_commit_unknown_reconcile_mismatch_isolation_and_close(self):
        clock = _FakeClock(100.0)
        broker = _FakeBrokerDB(claim_row=self.claim_row)
        lease = claim_broker_lease(broker, self.tenant, self.job_id, clock=clock)
        fp = issue_stage_permit(broker, lease, "fetch", ttl_seconds=20, clock=clock)
        pp = issue_stage_permit(broker, lease, "parse", prev_permit=fp, ttl_seconds=20, clock=clock)
        chunks = [{"page_start": 1, "page_end": 1, "content": "SYNTHETIC-SECRET", "parser_version": "p1", "chunker_version": "c1"}]
        expected_hash = compute_completion_hash(chunks)

        # completed_match -> 使用獨立新 reconcile_db，不重試 finish，且結束後關閉 reconcile_db
        writer = _FakeWriterDB(fail_commit=True)
        reconcile_writer = _FakeWriterDB(reconcile_result="completed_match")
        res = commit_chunks_with_reconcile(
            writer, lease, pp, chunks, reconcile_db_factory=lambda: reconcile_writer, broker_db=broker, clock=clock
        )
        self.assertEqual(res, expected_hash)
        self.assertEqual(writer.finish_calls, 1)
        self.assertTrue(reconcile_writer.closed)
        self.assertEqual(reconcile_writer.reconcile_calls, [(self.job_id, self.token, self.gen, expected_hash)])

        # 拒絕共用同一 writer_db 作為 reconcile_db
        writer_same = _FakeWriterDB(fail_commit=True)
        with self.assertRaises(UnsafeWorkerConfiguration):
            commit_chunks_with_reconcile(
                writer_same, lease, pp, chunks, reconcile_db_factory=lambda: writer_same, broker_db=broker, clock=clock
            )

        # completed_mismatch -> 拒絕且關閉 reconcile_db
        writer_mm = _FakeWriterDB(fail_commit=True)
        reconcile_mm = _FakeWriterDB(reconcile_result="completed_mismatch")
        with self.assertRaises(WorkerDatabaseError):
            commit_chunks_with_reconcile(
                writer_mm, lease, pp, chunks, reconcile_db_factory=lambda: reconcile_mm, broker_db=broker, clock=clock
            )
        self.assertTrue(reconcile_mm.closed)

        # finish 回傳 42501 -> 觸發 cancel_lease("authorization_revoked")
        writer_42501 = _FakeWriterDB(finish_exc=_FakeSqlError("revoked", sqlstate="42501"))
        with self.assertRaises(WorkerAuthorizationError):
            commit_chunks_with_reconcile(
                writer_42501, lease, pp, chunks, reconcile_db_factory=lambda: _FakeWriterDB(), broker_db=broker, clock=clock
            )
        self.assertEqual(
            broker.cancelled[-1],
            (self.job_id, self.token, self.gen, self.binding_id, "authorization_revoked"),
        )

        # 剩餘時間不足 -> TimeoutError + cancel_lease("watchdog_timeout")
        clock.advance(25.0)
        with self.assertRaises(TimeoutError):
            commit_chunks_with_reconcile(
                _FakeWriterDB(), lease, pp, chunks, reconcile_db_factory=lambda: _FakeWriterDB(), broker_db=broker, clock=clock
            )
        self.assertEqual(
            broker.cancelled[-1],
            (self.job_id, self.token, self.gen, self.binding_id, "watchdog_timeout"),
        )

        # _best_effort_cancel 遇到 UnsafeWorkerConfiguration 絕不吞噬
        class _DriftedCancelDB(_FakeBrokerDB):
            def cancel_lease(self, *args, **kwargs):
                raise UnsafeWorkerConfiguration("drifted")

        with self.assertRaises(UnsafeWorkerConfiguration):
            commit_chunks_with_reconcile(
                _FakeWriterDB(),
                lease,
                pp,
                chunks,
                reconcile_db_factory=lambda: _FakeWriterDB(),
                broker_db=_DriftedCancelDB(claim_row=self.claim_row),
                clock=clock,
            )

        with self.assertRaises(UnsafeWorkerConfiguration):
            run_job(self.job_id)

        # _best_effort_fail 遇到 UnsafeWorkerConfiguration 絕不吞噬
        class _DriftedFailDB(_FakeBrokerDB):
            def fail(self, *args, **kwargs):
                raise UnsafeWorkerConfiguration("drifted")

        from src.document_index_broker import _best_effort_fail

        with self.assertRaises(UnsafeWorkerConfiguration):
            _best_effort_fail(_DriftedFailDB(claim_row=self.claim_row), lease, "invalid_pdf")

    def test_execute_supervised_index_job_parser_isolation_nul_rejection_and_fail_convergence(self):
        clock = _FakeClock(100.0)
        broker = _FakeBrokerDB(claim_row=self.claim_row)
        writer = _FakeWriterDB()
        reconcile_w = _FakeWriterDB()
        seen_parser_args = []

        def fetch_launcher(lease, permit, deadline):
            return _FakeHandle(exit_after=1, result=self.pdf, clock=clock)

        def parse_launcher(raw_pdf, deadline):
            seen_parser_args.append((raw_pdf, deadline))
            payload = json.dumps({"parser_version": "pypdf-7.1.0", "pages": ["synthetic page text"]}).encode("ascii")
            return _FakeHandle(exit_after=1, result=payload, clock=clock)

        res = execute_supervised_index_job(
            broker_db_factory=lambda: broker,
            writer_db_factory=lambda: writer,
            reconcile_db_factory=lambda: reconcile_w,
            expected_tenant_id=self.tenant,
            job_id=self.job_id,
            fetch_launcher=fetch_launcher,
            parse_launcher=parse_launcher,
            clock=clock,
        )
        self.assertEqual(len(res), 64)
        self.assertEqual(seen_parser_args[0][0], self.pdf)

        # fetch 後 issue_stage_permit("parse") 遭 42501 撤權 -> 絕不呼叫 parse_launcher 且呼叫 cancel_lease
        now = datetime(2026, 11, 23, 12, 0, 0, tzinfo=timezone.utc)
        broker_rev = _FakeBrokerDB(
            claim_row=self.claim_row,
            issue_behavior=[
                {"permit_id": uuid4(), "stage": "fetch", "issued_at": now, "expires_at": now + timedelta(seconds=20)},
                _FakeSqlError("revoked", sqlstate="42501"),
            ],
        )
        with self.assertRaises(WorkerAuthorizationError):
            execute_supervised_index_job(
                broker_db_factory=lambda: broker_rev,
                writer_db_factory=lambda: writer,
                reconcile_db_factory=lambda: reconcile_w,
                expected_tenant_id=self.tenant,
                job_id=self.job_id,
                fetch_launcher=fetch_launcher,
                parse_launcher=lambda *_: (_ for _ in ()).throw(AssertionError("parse_launcher must not run")),
                clock=_FakeClock(100.0),
            )
        self.assertEqual(
            broker_rev.cancelled,
            [(self.job_id, self.token, self.gen, self.binding_id, "authorization_revoked")],
        )

        # Parser 輸出含 NUL 位元組或無文字 -> 呼叫 fail(..., "invalid_pdf" / "no_text") 且無 __cause__ 洩漏
        for bad_pages, expected_reason in (
            (["bad\x00nul"], "invalid_pdf"),
            (["   "], "no_text"),
        ):
            b_bad = _FakeBrokerDB(claim_row=self.claim_row)
            with self.subTest(expected_reason=expected_reason), self.assertRaises(WorkerInvalidPayloadError) as exc:
                execute_supervised_index_job(
                    broker_db_factory=lambda: b_bad,
                    writer_db_factory=lambda: _FakeWriterDB(),
                    reconcile_db_factory=lambda: _FakeWriterDB(),
                    expected_tenant_id=self.tenant,
                    job_id=self.job_id,
                    fetch_launcher=fetch_launcher,
                    parse_launcher=lambda *_: _FakeHandle(
                        exit_after=1,
                        result=json.dumps({"parser_version": "pypdf-7.1.0", "pages": bad_pages}).encode("ascii"),
                        clock=clock,
                    ),
                    clock=_FakeClock(100.0),
                )
            self.assertIsNone(exc.exception.__cause__)
            self.assertEqual(b_bad.failed, [(self.job_id, self.token, self.gen, expected_reason)])


if __name__ == "__main__":
    unittest.main()
