"""一次性 PostgreSQL 驗證 0020 向量處理、階段許可、受控區塊讀取、持久封鎖與候選完成交易。"""
import os
from pathlib import Path
import time
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import DBAPIError
from test_vector_metadata_postgres import completed_source
from test_vector_worker_claim_postgres import (
    _accept_job,
    _expect_sqlstate,
    _register_worker,
    _wait_for_no_other_clients,
)

pytestmark = pytest.mark.skipif(
    os.getenv("RUN_VECTOR_PROCESSING_ISOLATED_TESTS") != "1",
    reason="需要一次性 0019/0020 PostgreSQL",
)

SQL_0020 = Path("migrations/versions/0020_vector_processing.sql").read_text(encoding="utf-8")


def _engine():
    engine = create_engine(os.environ["DATABASE_URL"])
    assert engine.url.host == "db" and engine.url.database == "registry_head"
    return engine


def _insert_chunks(db, source: dict, count: int = 3):
    for idx in range(count):
        db.execute(
            text(
                "INSERT INTO public.document_chunks "
                "(tenant_id, document_id, document_version_id, generation, chunk_index, "
                "page_start, page_end, content, content_hash, parser_version, chunker_version) "
                "VALUES (:t, :d, :v, :g, :idx, :ps, :pe, :c, :ch, 'pypdf-1', 'chunker-1')"
            ),
            {
                "t": source["tenant_id"],
                "d": source["document_id"],
                "v": source["version_id"],
                "g": source["generation"],
                "idx": idx,
                "ps": idx + 1,
                "pe": idx + 1,
                "c": f"synthetic chunk content {idx}",
                "ch": f"{idx:064x}",
            },
        )


@pytest.fixture
def proc_env(completed_source):
    engine = _engine()
    with engine.connect() as db:
        _wait_for_no_other_clients(db)
        db.rollback()
        tx = db.begin()
        try:
            assert db.scalar(text("SELECT version_num FROM alembic_version")) == "0019_vector_worker_claim"
            _insert_chunks(db, completed_source, 3)
            db.exec_driver_sql("CREATE ROLE rt_proc LOGIN IN ROLE agent_runtime")
            _, job_id, _, _ = _accept_job(db, "rt_proc", completed_source)
            db.connection.driver_connection.execute(SQL_0020)
            binding_a = _register_worker(db, "vw_proc_a", completed_source["tenant_id"])
            tenant_b = uuid4()
            db.execute(text("INSERT INTO public.tenants(id, name, status) VALUES (:id, :n, 'active')"),
                       {"id": tenant_b, "n": f"tb-{tenant_b}"})
            binding_b = _register_worker(db, "vw_proc_b", tenant_b)
            yield db, completed_source, {
                "job_id": job_id,
                "binding_a": binding_a,
                "tenant_b": tenant_b,
                "binding_b": binding_b,
            }
        finally:
            tx.rollback()
    engine.dispose()


def test_0020_full_happy_path_and_publication_isolation(proc_env):
    db, source, info = proc_env
    job_id = info["job_id"]
    m_hash = "f" * 64

    db.exec_driver_sql("SET LOCAL SESSION AUTHORIZATION vw_proc_a")
    c = db.execute(text("SELECT * FROM vector_index.claim(:j, :n, 120)"), {"j": job_id, "n": uuid4()}).one()

    # 1. 分兩批申請 embed 許可並各自僅能讀取一次（重複讀取遭 42501）
    p1 = db.execute(
        text("SELECT * FROM vector_index.issue_stage_permit(:j, :tok, :bld, :gen, 'embed', 0, 1, 30)"),
        {"j": job_id, "tok": c.lease_token, "bld": c.build_id, "gen": c.source_generation},
    ).one()
    assert p1.total_chunk_count == 3 and p1.batch_start == 0 and p1.batch_end == 1

    rows1 = db.execute(
        text("SELECT * FROM vector_index.read_chunk_batch(:j, :tok, :bld, :gen, :pid)"),
        {"j": job_id, "tok": c.lease_token, "bld": c.build_id, "gen": c.source_generation, "pid": p1.permit_id},
    ).all()
    assert [r.chunk_index for r in rows1] == [0, 1]

    nested = db.begin_nested()
    try:
        _expect_sqlstate(
            lambda: db.execute(
                text("SELECT * FROM vector_index.read_chunk_batch(:j, :tok, :bld, :gen, :pid)"),
                {"j": job_id, "tok": c.lease_token, "bld": c.build_id, "gen": c.source_generation, "pid": p1.permit_id},
            ),
            "42501",
        )
    finally:
        nested.rollback()

    # 禁止申請重疊 embed 批次
    nested = db.begin_nested()
    try:
        _expect_sqlstate(
            lambda: db.execute(
                text("SELECT * FROM vector_index.issue_stage_permit(:j, :tok, :bld, :gen, 'embed', 1, 2, 30)"),
                {"j": job_id, "tok": c.lease_token, "bld": c.build_id, "gen": c.source_generation},
            ),
            "42501",
        )
    finally:
        nested.rollback()

    # 2. 第二批 embed (2..2)
    p2 = db.execute(
        text("SELECT * FROM vector_index.issue_stage_permit(:j, :tok, :bld, :gen, 'embed', 2, 5, 30)"),
        {"j": job_id, "tok": c.lease_token, "bld": c.build_id, "gen": c.source_generation},
    ).one()
    assert p2.batch_end == 2
    rows2 = db.execute(
        text("SELECT * FROM vector_index.read_chunk_batch(:j, :tok, :bld, :gen, :pid)"),
        {"j": job_id, "tok": c.lease_token, "bld": c.build_id, "gen": c.source_generation, "pid": p2.permit_id},
    ).all()
    assert [r.chunk_index for r in rows2] == [2]

    # 3. 凍結不可變清單並重播
    m1 = db.execute(
        text("SELECT * FROM vector_index.record_manifest(:j, :tok, :bld, :gen, :mh, 3)"),
        {"j": job_id, "tok": c.lease_token, "bld": c.build_id, "gen": c.source_generation, "mh": m_hash},
    ).one()
    m1_replay = db.execute(
        text("SELECT * FROM vector_index.record_manifest(:j, :tok, :bld, :gen, :mh, 3)"),
        {"j": job_id, "tok": c.lease_token, "bld": c.build_id, "gen": c.source_generation, "mh": m_hash},
    ).one()
    assert m1.outcome == "frozen" and m1_replay.outcome == "replayed"

    # 4. Qdrant 寫入許可 + 操作 + 對帳 + 完成交易
    pq = db.execute(
        text("SELECT * FROM vector_index.issue_stage_permit(:j, :tok, :bld, :gen, 'qdrant_write', 0, 2, 30)"),
        {"j": job_id, "tok": c.lease_token, "bld": c.build_id, "gen": c.source_generation},
    ).one()
    op = db.execute(
        text("SELECT * FROM vector_index.begin_qdrant_operation(:j, :tok, :bld, :gen, :pid, :ok, 'tenant_a_bge_m3', :mh, 0, 2)"),
        {"j": job_id, "tok": c.lease_token, "bld": c.build_id, "gen": c.source_generation,
         "pid": pq.permit_id, "ok": uuid4(), "mh": m_hash},
    ).one()
    db.execute(
        text("SELECT * FROM vector_index.reconcile_qdrant_operation(:j, :tok, :bld, :gen, :oid, 'submitted')"),
        {"j": job_id, "tok": c.lease_token, "bld": c.build_id, "gen": c.source_generation, "oid": op.operation_id},
    )
    db.execute(
        text("SELECT * FROM vector_index.reconcile_qdrant_operation(:j, :tok, :bld, :gen, :oid, 'reconciled', 'matched', 3, :vh)"),
        {"j": job_id, "tok": c.lease_token, "bld": c.build_id, "gen": c.source_generation, "oid": op.operation_id, "vh": "9" * 64},
    )
    done = db.execute(
        text("SELECT * FROM vector_index.complete_build(:j, :tok, :bld, :gen, :pid, :mh)"),
        {"j": job_id, "tok": c.lease_token, "bld": c.build_id, "gen": c.source_generation, "pid": pq.permit_id, "mh": m_hash},
    ).one()
    assert done.job_status == "completed" and done.build_state == "verified" and done.head_version == 1

    # 5. 斷言未觸碰 public.documents.current_version 與 document_versions.indexing_status
    db.exec_driver_sql("RESET SESSION AUTHORIZATION")
    doc_cur = db.scalar(text("SELECT current_version FROM public.documents WHERE id=:d"), {"d": source["document_id"]})
    ver_idx = db.scalar(text("SELECT indexing_status FROM public.document_versions WHERE id=:v"), {"v": source["version_id"]})
    assert doc_cur is None
    assert ver_idx != "ready"


def test_qdrant_unknown_missing_points_and_mismatch_blocking(proc_env):
    db, _, info = proc_env
    job_id = info["job_id"]
    m_hash = "e" * 64

    db.exec_driver_sql("SET LOCAL SESSION AUTHORIZATION vw_proc_a")
    c = db.execute(text("SELECT * FROM vector_index.claim(:j, :n, 120)"), {"j": job_id, "n": uuid4()}).one()
    p1 = db.execute(
        text("SELECT * FROM vector_index.issue_stage_permit(:j, :tok, :bld, :gen, 'embed', 0, 2, 30)"),
        {"j": job_id, "tok": c.lease_token, "bld": c.build_id, "gen": c.source_generation},
    ).one()
    db.execute(
        text("SELECT * FROM vector_index.read_chunk_batch(:j, :tok, :bld, :gen, :pid)"),
        {"j": job_id, "tok": c.lease_token, "bld": c.build_id, "gen": c.source_generation, "pid": p1.permit_id},
    ).all()
    db.execute(
        text("SELECT * FROM vector_index.record_manifest(:j, :tok, :bld, :gen, :mh, 3)"),
        {"j": job_id, "tok": c.lease_token, "bld": c.build_id, "gen": c.source_generation, "mh": m_hash},
    ).one()
    pq = db.execute(
        text("SELECT * FROM vector_index.issue_stage_permit(:j, :tok, :bld, :gen, 'qdrant_write', 0, 2, 30)"),
        {"j": job_id, "tok": c.lease_token, "bld": c.build_id, "gen": c.source_generation},
    ).one()

    # 首次操作超時 -> unknown(unverified)，禁止盲目重送或直接完成
    op1 = db.execute(
        text("SELECT * FROM vector_index.begin_qdrant_operation(:j, :tok, :bld, :gen, :pid, :ok, 'col_a', :mh, 0, 2)"),
        {"j": job_id, "tok": c.lease_token, "bld": c.build_id, "gen": c.source_generation, "pid": pq.permit_id, "ok": uuid4(), "mh": m_hash},
    ).one()
    db.execute(
        text("SELECT * FROM vector_index.reconcile_qdrant_operation(:j, :tok, :bld, :gen, :oid, 'unknown', 'unverified')"),
        {"j": job_id, "tok": c.lease_token, "bld": c.build_id, "gen": c.source_generation, "oid": op1.operation_id},
    )
    for blocked_stmt in (
        text("SELECT * FROM vector_index.begin_qdrant_operation(:j, :tok, :bld, :gen, :pid, :ok, 'col_a', :mh, 0, 2)"),
        text("SELECT * FROM vector_index.complete_build(:j, :tok, :bld, :gen, :pid, :mh)"),
    ):
        nested = db.begin_nested()
        try:
            _expect_sqlstate(
                lambda s=blocked_stmt: db.execute(s, {
                    "j": job_id, "tok": c.lease_token, "bld": c.build_id, "gen": c.source_generation,
                    "pid": pq.permit_id, "ok": uuid4(), "mh": m_hash,
                }),
                "42501",
            )
        finally:
            nested.rollback()

    # 讀回發現 missing_points -> 允許建立接續操作；若讀回 point_mismatch -> 永久封鎖完成
    db.execute(
        text("SELECT * FROM vector_index.reconcile_qdrant_operation(:j, :tok, :bld, :gen, :oid, 'unknown', 'missing_points', 1)"),
        {"j": job_id, "tok": c.lease_token, "bld": c.build_id, "gen": c.source_generation, "oid": op1.operation_id},
    )
    op2 = db.execute(
        text("SELECT * FROM vector_index.begin_qdrant_operation(:j, :tok, :bld, :gen, :pid, :ok, 'col_a', :mh, 0, 2)"),
        {"j": job_id, "tok": c.lease_token, "bld": c.build_id, "gen": c.source_generation, "pid": pq.permit_id, "ok": uuid4(), "mh": m_hash},
    ).one()
    db.execute(
        text("SELECT * FROM vector_index.reconcile_qdrant_operation(:j, :tok, :bld, :gen, :oid, 'mismatch', 'point_mismatch', 3, :vh)"),
        {"j": job_id, "tok": c.lease_token, "bld": c.build_id, "gen": c.source_generation, "oid": op2.operation_id, "vh": "8" * 64},
    )
    nested = db.begin_nested()
    try:
        _expect_sqlstate(
            lambda: db.execute(
                text("SELECT * FROM vector_index.complete_build(:j, :tok, :bld, :gen, :pid, :mh)"),
                {"j": job_id, "tok": c.lease_token, "bld": c.build_id, "gen": c.source_generation, "pid": pq.permit_id, "mh": m_hash},
            ),
            "42501",
        )
    finally:
        nested.rollback()


def test_qdrant_multihop_missing_points_chain_completes(proc_env):
    """連續兩次 unknown(missing_points) 後成功對帳 op3，complete_build 必須能透過遞迴鏈確認完成。"""
    db, _, info = proc_env
    job_id = info["job_id"]
    m_hash = "d" * 64

    db.exec_driver_sql("SET LOCAL SESSION AUTHORIZATION vw_proc_a")
    c = db.execute(text("SELECT * FROM vector_index.claim(:j, :n, 120)"), {"j": job_id, "n": uuid4()}).one()
    p1 = db.execute(
        text("SELECT * FROM vector_index.issue_stage_permit(:j, :tok, :bld, :gen, 'embed', 0, 2, 30)"),
        {"j": job_id, "tok": c.lease_token, "bld": c.build_id, "gen": c.source_generation},
    ).one()
    db.execute(
        text("SELECT * FROM vector_index.read_chunk_batch(:j, :tok, :bld, :gen, :pid)"),
        {"j": job_id, "tok": c.lease_token, "bld": c.build_id, "gen": c.source_generation, "pid": p1.permit_id},
    ).all()
    db.execute(
        text("SELECT * FROM vector_index.record_manifest(:j, :tok, :bld, :gen, :mh, 3)"),
        {"j": job_id, "tok": c.lease_token, "bld": c.build_id, "gen": c.source_generation, "mh": m_hash},
    ).one()
    pq = db.execute(
        text("SELECT * FROM vector_index.issue_stage_permit(:j, :tok, :bld, :gen, 'qdrant_write', 0, 2, 30)"),
        {"j": job_id, "tok": c.lease_token, "bld": c.build_id, "gen": c.source_generation},
    ).one()

    # op1 -> missing_points
    op1 = db.execute(
        text("SELECT * FROM vector_index.begin_qdrant_operation(:j, :tok, :bld, :gen, :pid, :ok, 'col_a', :mh, 0, 2)"),
        {"j": job_id, "tok": c.lease_token, "bld": c.build_id, "gen": c.source_generation, "pid": pq.permit_id, "ok": uuid4(), "mh": m_hash},
    ).one()
    db.execute(
        text("SELECT * FROM vector_index.reconcile_qdrant_operation(:j, :tok, :bld, :gen, :oid, 'unknown', 'missing_points', 1)"),
        {"j": job_id, "tok": c.lease_token, "bld": c.build_id, "gen": c.source_generation, "oid": op1.operation_id},
    )
    # 禁止拆分重疊批次（0..1）接續 0..2 的 missing_points
    nested = db.begin_nested()
    try:
        _expect_sqlstate(
            lambda: db.execute(
                text("SELECT * FROM vector_index.begin_qdrant_operation(:j, :tok, :bld, :gen, :pid, :ok, 'col_a', :mh, 0, 1)"),
                {"j": job_id, "tok": c.lease_token, "bld": c.build_id, "gen": c.source_generation, "pid": pq.permit_id, "ok": uuid4(), "mh": m_hash},
            ),
            "42501",
        )
    finally:
        nested.rollback()

    # op2 -> missing_points -> op3 -> reconciled
    op2 = db.execute(
        text("SELECT * FROM vector_index.begin_qdrant_operation(:j, :tok, :bld, :gen, :pid, :ok, 'col_a', :mh, 0, 2)"),
        {"j": job_id, "tok": c.lease_token, "bld": c.build_id, "gen": c.source_generation, "pid": pq.permit_id, "ok": uuid4(), "mh": m_hash},
    ).one()
    db.execute(
        text("SELECT * FROM vector_index.reconcile_qdrant_operation(:j, :tok, :bld, :gen, :oid, 'unknown', 'missing_points', 2)"),
        {"j": job_id, "tok": c.lease_token, "bld": c.build_id, "gen": c.source_generation, "oid": op2.operation_id},
    )
    op3 = db.execute(
        text("SELECT * FROM vector_index.begin_qdrant_operation(:j, :tok, :bld, :gen, :pid, :ok, 'col_a', :mh, 0, 2)"),
        {"j": job_id, "tok": c.lease_token, "bld": c.build_id, "gen": c.source_generation, "pid": pq.permit_id, "ok": uuid4(), "mh": m_hash},
    ).one()
    db.execute(
        text("SELECT * FROM vector_index.reconcile_qdrant_operation(:j, :tok, :bld, :gen, :oid, 'reconciled', 'matched', 3, :vh)"),
        {"j": job_id, "tok": c.lease_token, "bld": c.build_id, "gen": c.source_generation, "oid": op3.operation_id, "vh": "9" * 64},
    )
    done = db.execute(
        text("SELECT * FROM vector_index.complete_build(:j, :tok, :bld, :gen, :pid, :mh)"),
        {"j": job_id, "tok": c.lease_token, "bld": c.build_id, "gen": c.source_generation, "pid": pq.permit_id, "mh": m_hash},
    ).one()
    assert done.job_status == "completed" and done.build_state == "verified"


def test_execution_block_persists_across_binding_and_only_superuser_can_clear(proc_env):
    db, source, info = proc_env
    job_id = info["job_id"]

    db.exec_driver_sql("SET LOCAL SESSION AUTHORIZATION vw_proc_a")
    c = db.execute(text("SELECT * FROM vector_index.claim(:j, :n, 120)"), {"j": job_id, "n": uuid4()}).one()
    blk = db.execute(
        text("SELECT * FROM vector_index.block_execution(:j, :bld, :gen, :tok, 'resource', 'embedding_runner', 'cleanup_unknown', 'unit-1')"),
        {"j": job_id, "bld": c.build_id, "gen": c.source_generation, "tok": c.lease_token},
    ).one()
    assert blk.block_state == "blocked"
    # 一般 Worker 無權 UPDATE execution_blocks
    nested = db.begin_nested()
    try:
        _expect_sqlstate(
            lambda: db.execute(text("UPDATE vector_index.execution_blocks SET state='cleared' WHERE block_id=:b"), {"b": blk.block_id}),
            "42501",
        )
    finally:
        nested.rollback()
    db.exec_driver_sql("RESET SESSION AUTHORIZATION")

    # 即使新建另一工作與退休換代 binding，resource 級持久封鎖依然阻擋領用與候選
    _, job_2, _, _ = _accept_job(db, "rt_proc", source, model_hash="a" * 64)
    db.execute(
        text("UPDATE vector_index.worker_bindings SET state='retired', retired_at=clock_timestamp() WHERE binding_id=:b"),
        {"b": info["binding_a"]},
    )
    oid_a = db.scalar(text("SELECT oid FROM pg_roles WHERE rolname='vw_proc_a'"))
    db.execute(
        text("INSERT INTO vector_index.worker_bindings(login_name, login_oid, tenant_id, purpose) VALUES ('vw_proc_a', :o, :t, 'vector_worker')"),
        {"o": oid_a, "t": source["tenant_id"]},
    )
    db.exec_driver_sql("SET LOCAL SESSION AUTHORIZATION vw_proc_a")
    assert db.scalars(text("SELECT job_id FROM vector_index.candidates()")).all() == []
    assert db.execute(text("SELECT * FROM vector_index.claim(:j, :n, 60)"), {"j": job_2, "n": uuid4()}).all() == []
    db.exec_driver_sql("RESET SESSION AUTHORIZATION")

    # 僅限特權管理面（origin）提供驗證證據單向解除後，job_2 才可領用
    db.execute(
        text(
            "UPDATE vector_index.execution_blocks "
            "SET state='cleared', cleared_at=clock_timestamp(), cleared_by_role='ops_admin', clear_evidence_hash=:eh "
            "WHERE block_id=:b"
        ),
        {"b": blk.block_id, "eh": "7" * 64},
    )
    db.exec_driver_sql("SET LOCAL SESSION AUTHORIZATION vw_proc_a")
    c2 = db.execute(text("SELECT * FROM vector_index.claim(:j, :n, 60)"), {"j": job_2, "n": uuid4()}).one()
    assert c2.claim_outcome == "claimed"


def test_revocation_aborts_chunk_read_and_chunks_immutable(proc_env):
    db, source, info = proc_env
    job_id = info["job_id"]

    db.exec_driver_sql("SET LOCAL SESSION AUTHORIZATION vw_proc_a")
    c = db.execute(text("SELECT * FROM vector_index.claim(:j, :n, 120)"), {"j": job_id, "n": uuid4()}).one()
    p1 = db.execute(
        text("SELECT * FROM vector_index.issue_stage_permit(:j, :tok, :bld, :gen, 'embed', 0, 2, 30)"),
        {"j": job_id, "tok": c.lease_token, "bld": c.build_id, "gen": c.source_generation},
    ).one()
    db.exec_driver_sql("RESET SESSION AUTHORIZATION")

    # 即使持有有效 embed permit，撤權後 read_chunk_batch 必須立即回 42501 拒絶放行原文
    db.execute(
        text("DELETE FROM public.document_user_acl WHERE tenant_id=:t AND document_id=:d AND user_id=:u"),
        {"t": source["tenant_id"], "d": source["document_id"], "u": source["actor_id"]},
    )
    db.exec_driver_sql("SET LOCAL SESSION AUTHORIZATION vw_proc_a")
    nested = db.begin_nested()
    try:
        _expect_sqlstate(
            lambda: db.execute(
                text("SELECT * FROM vector_index.read_chunk_batch(:j, :tok, :bld, :gen, :pid)"),
                {"j": job_id, "tok": c.lease_token, "bld": c.build_id, "gen": c.source_generation, "pid": p1.permit_id},
            ),
            "42501",
        )
    finally:
        nested.rollback()
    db.exec_driver_sql("RESET SESSION AUTHORIZATION")

    # document_chunks 不可變觸發器（replica 模式依然阻擋）
    db.exec_driver_sql("SET LOCAL session_replication_role = replica")
    nested = db.begin_nested()
    try:
        with pytest.raises(DBAPIError):
            db.execute(text("DELETE FROM public.document_chunks WHERE tenant_id=:t"), {"t": source["tenant_id"]})
    finally:
        nested.rollback()
    db.exec_driver_sql("SET LOCAL session_replication_role = origin")


def test_candidate_heads_monotonic_no_regression_from_older_initial(proc_env):
    db, source, info = proc_env
    job_initial = info["job_id"]
    sess = uuid4()
    db.execute(
        text("INSERT INTO public.sessions(id, user_id, expires_at) VALUES (:s, :u, clock_timestamp() + interval '1 hour')"),
        {"s": sess, "u": source["actor_id"]},
    )
    _, job_rebuild, _, _ = _accept_job(db, "rt_proc", source, kind="rebuild", model_hash="b" * 64, session=sess)

    def _complete(jid, mh):
        db.exec_driver_sql("SET LOCAL SESSION AUTHORIZATION vw_proc_a")
        c = db.execute(text("SELECT * FROM vector_index.claim(:j, :n, 120)"), {"j": jid, "n": uuid4()}).one()
        pe = db.execute(
            text("SELECT * FROM vector_index.issue_stage_permit(:j, :tok, :bld, :gen, 'embed', 0, 2, 30)"),
            {"j": jid, "tok": c.lease_token, "bld": c.build_id, "gen": c.source_generation},
        ).one()
        db.execute(
            text("SELECT * FROM vector_index.read_chunk_batch(:j, :tok, :bld, :gen, :pid)"),
            {"j": jid, "tok": c.lease_token, "bld": c.build_id, "gen": c.source_generation, "pid": pe.permit_id},
        ).all()
        db.execute(
            text("SELECT * FROM vector_index.record_manifest(:j, :tok, :bld, :gen, :mh, 3)"),
            {"j": jid, "tok": c.lease_token, "bld": c.build_id, "gen": c.source_generation, "mh": mh},
        ).one()
        pq = db.execute(
            text("SELECT * FROM vector_index.issue_stage_permit(:j, :tok, :bld, :gen, 'qdrant_write', 0, 2, 30)"),
            {"j": jid, "tok": c.lease_token, "bld": c.build_id, "gen": c.source_generation},
        ).one()
        op = db.execute(
            text("SELECT * FROM vector_index.begin_qdrant_operation(:j, :tok, :bld, :gen, :pid, :ok, 'col_a', :mh, 0, 2)"),
            {"j": jid, "tok": c.lease_token, "bld": c.build_id, "gen": c.source_generation, "pid": pq.permit_id, "ok": uuid4(), "mh": mh},
        ).one()
        db.execute(
            text("SELECT * FROM vector_index.reconcile_qdrant_operation(:j, :tok, :bld, :gen, :oid, 'reconciled', 'matched', 3, :vh)"),
            {"j": jid, "tok": c.lease_token, "bld": c.build_id, "gen": c.source_generation, "oid": op.operation_id, "vh": "9" * 64},
        )
        res = db.execute(
            text("SELECT * FROM vector_index.complete_build(:j, :tok, :bld, :gen, :pid, :mh)"),
            {"j": jid, "tok": c.lease_token, "bld": c.build_id, "gen": c.source_generation, "pid": pq.permit_id, "mh": mh},
        ).one()
        db.exec_driver_sql("RESET SESSION AUTHORIZATION")
        return res

    # 先完成較新的 rebuild，再完成較舊的 initial -> candidate_heads 不得倒退覆蓋
    r_new = _complete(job_rebuild, "1" * 64)
    r_old = _complete(job_initial, "2" * 64)
    assert r_new.head_version == 1
    assert r_old.head_version == 1
    head_build = db.scalar(
        text("SELECT build_id FROM vector_index.candidate_heads WHERE tenant_id=:t AND version_id=:v AND model_spec_hash=:m"),
        {"t": source["tenant_id"], "v": source["version_id"], "m": "b" * 64},
    )
    assert head_build == r_new.build_id
