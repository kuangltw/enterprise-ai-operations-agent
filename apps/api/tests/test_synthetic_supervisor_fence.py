"""一次性 PostgreSQL 的合成 intent fence 整合測試。"""

from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import time
from uuid import UUID

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.pool import NullPool


pytestmark = pytest.mark.skipif(
    os.getenv("RUN_SYNTHETIC_SUPERVISOR_FENCE") != "1",
    reason="需要專用的一次性隔離 PostgreSQL",
)
INTENT = UUID(int=1)
BEGIN = text("SELECT synthetic_supervisor.begin_create(:intent, :epoch, :revision)")
RESTORE = text("SELECT synthetic_supervisor.restart_scope(:epoch)")
OBSERVE = text("SELECT intent_id, owner_epoch, revision, state FROM synthetic_supervisor.observation")


@pytest.fixture
def engine():
    engine = create_engine(os.environ["DATABASE_URL"], poolclass=NullPool, hide_parameters=True)
    assert engine.url.host == "db" and engine.url.database == "registry_head"
    source = Path("tests/fixtures/synthetic_supervisor_fence.sql").read_text(encoding="utf-8")
    with engine.begin() as db:
        db.exec_driver_sql(source)
    try:
        yield engine
    finally:
        with engine.begin() as db:
            db.exec_driver_sql("DROP SCHEMA synthetic_supervisor CASCADE")
        engine.dispose()


def begin(db, *, intent=INTENT, epoch=0, revision=0):
    return db.scalar(BEGIN, dict(intent=intent, epoch=epoch, revision=revision))


def restart(db):
    return db.scalar(RESTORE, {"epoch": 0})


@pytest.mark.parametrize(
    "first, second, commit_first, second_wins, final_state",
    [
        (restart, begin, True, False, (1, 1, "unknown")),
        (restart, begin, False, True, (0, 1, "create_pending")),
        (begin, restart, True, True, (1, 2, "unknown")),
        (begin, restart, False, True, (1, 1, "unknown")),
        (begin, begin, True, False, (0, 1, "create_pending")),
        (begin, begin, False, True, (0, 1, "create_pending")),
    ],
)
def test_competing_updates_respect_lock_order_and_transaction_result(
    engine, first, second, commit_first, second_wins, final_state,
):
    with engine.connect() as owner, engine.connect() as waiter, engine.connect() as observer:
        waiter.exec_driver_sql("SET statement_timeout = '8s'")
        waiter_pid = waiter.scalar(text("SELECT pg_backend_pid()"))
        owner_pid = owner.scalar(text("SELECT pg_backend_pid()"))
        assert first(owner) is True
        with ThreadPoolExecutor(max_workers=1) as pool:
            waiting = pool.submit(second, waiter)
            try:
                deadline = time.monotonic() + 4
                while time.monotonic() < deadline:
                    blockers = observer.scalar(text("SELECT pg_blocking_pids(:pid)"), {"pid": waiter_pid})
                    if owner_pid in blockers:
                        break
                    time.sleep(0.02)
                else:
                    pytest.fail("未觀察到等待 supervisor 的資料庫鎖")
            finally:
                if commit_first:
                    owner.commit()
                else:
                    owner.rollback()
            assert waiting.result(timeout=8) is second_wins
        waiter.commit()
    with engine.connect() as db:
        assert tuple(db.execute(OBSERVE).one()) == (INTENT, *final_state)


def test_recovery_observes_lost_result_and_rejects_stale_or_new_intent(engine):
    with engine.begin() as db:
        assert begin(db, intent=UUID(int=2)) is False
        assert begin(db, revision=1) is False
        assert begin(db) is True

    # 假定送出端未取得成功結果，只以另一個連線讀取已提交狀態。
    with engine.connect() as db:
        assert tuple(db.execute(OBSERVE).one()) == (INTENT, 0, 1, "create_pending")
    with engine.begin() as db:
        assert db.scalar(RESTORE, {"epoch": 0}) is True
        assert db.scalar(RESTORE, {"epoch": 0}) is False
        assert begin(db, epoch=1, revision=2) is False
        assert begin(db, intent=UUID(int=2), epoch=1, revision=2) is False
        assert tuple(db.execute(OBSERVE).one()) == (INTENT, 1, 2, "unknown")
