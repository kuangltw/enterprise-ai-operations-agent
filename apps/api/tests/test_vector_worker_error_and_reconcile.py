"""VectorIndexWorker 混合缺點/不一致對帳、Qdrant HTTP 錯誤分類與狀態轉移測試。"""

from contextlib import contextmanager
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy.exc import OperationalError

from src.embedding_provider import FakeEmbeddingProvider, ModelSpec
from src.index_systemd_embedding import EmbeddingCleanupUnconfirmed, SystemdEmbeddingDeployment
from src.qdrant_vector_store import (
    QdrantAuthorizationError,
    QdrantCollectionConfig,
    QdrantCollectionMismatchError,
    QdrantReconcileResult,
    QdrantVectorStore,
    QdrantWriteUnknownError,
)
from src.vector_index_worker import VectorIndexWorker, _classify_worker_exception
from src.vector_manifest import Chunk, build_manifest


class _FakeResult:
    def __init__(self, rows=None):
        self._rows = rows or []

    def one(self):
        return self._rows[0]

    def one_or_none(self):
        return self._rows[0] if self._rows else None

    def all(self):
        return list(self._rows)


class _RecordingEngine:
    """記錄 SQL 呼叫與參數的受控 fake Engine，驗證狀態轉移與呼叫次數。"""

    def __init__(self, manifest, spec, *, op_rows=None):
        self.manifest = manifest
        self.spec = spec
        self.op_rows = op_rows or []
        self.calls: list[tuple[str, dict]] = []
        self.echo = False
        self.hide_parameters = True
        self.logger = SimpleNamespace(level=30, isEnabledFor=lambda lvl: False)
        self.binding_row = SimpleNamespace(
            binding_id=uuid4(),
            tenant_id=manifest.tenant_id,
            model_spec_hash=spec.spec_hash,
            expected_collection_name="t_col",
            provider=spec.provider,
            model_id=spec.model,
            revision=spec.revision,
            dimensions=spec.dimensions,
            input_policy=spec.input_policy,
            normalization=spec.normalization,
            profile_version=spec.profile_version,
            vocab_size=spec.vocab_size,
        )

    @contextmanager
    def begin(self):
        yield self

    @contextmanager
    def connect(self):
        yield self

    def execute(self, stmt, params=None):
        sql = str(stmt)
        self.calls.append((sql, dict(params or {})))
        if "worker_runtime_binding" in sql:
            return _FakeResult([self.binding_row])
        if "load_manifest_for_reconcile" in sql:
            return _FakeResult(
                [
                    SimpleNamespace(
                        build_id=self.manifest.build_id,
                        tenant_id=self.manifest.tenant_id,
                        document_id=self.manifest.document_id,
                        version_id=self.manifest.version_id,
                        source_generation=self.manifest.storage_generation,
                        model_spec_hash=self.manifest.model_spec_hash,
                        source_completion_hash=self.manifest.source_completion_hash,
                        parser_version=self.manifest.parser_version,
                        chunker_version=self.manifest.chunker_version,
                        expected_point_count=len(self.manifest.chunks),
                        manifest_hash=self.manifest.manifest_hash,
                        chunk_index=c.index,
                        page_start=c.page_start,
                        page_end=c.page_end,
                        content_hash=c.content_hash,
                        point_id=c.point_id,
                        vector_f32=c.vector_bytes,
                        sparse_indices=c.sparse_indices,
                        sparse_values_f32=c.sparse_values_bytes,
                    )
                    for c in self.manifest.chunks
                ]
            )
        if "list_build_operations" in sql:
            return _FakeResult(self.op_rows)
        if "issue_stage_permit" in sql:
            return _FakeResult([SimpleNamespace(permit_id=uuid4())])
        if "begin_qdrant_operation" in sql:
            return _FakeResult([SimpleNamespace(operation_id=uuid4())])
        return _FakeResult([])


def _make_worker(tmp_path, *, op_rows=None):
    spec = ModelSpec(provider="fake", model="bge-m3-fake", revision="rev-1", dimensions=4)
    vecs = FakeEmbeddingProvider(spec).embed(["a", "b"])
    manifest = build_manifest(
        uuid4(),
        tenant_id=str(uuid4()),
        document_id=str(uuid4()),
        version_id=str(uuid4()),
        storage_generation=str(uuid4()),
        model_spec=spec,
        source_completion_hash="a" * 64,
        parser_version="p1",
        chunker_version="c1",
        expected_indices=[0, 1],
        chunks=[Chunk(0, 1, 1, "0" * 64, vecs[0]), Chunk(1, 2, 2, "1" * 64, vecs[1])],
    )
    engine = _RecordingEngine(manifest, spec, op_rows=op_rows)
    store = QdrantVectorStore(
        base_url="http://qdrant.local:6333",
        api_token="tok",
        config=QdrantCollectionConfig("t_col", manifest.tenant_id, spec.spec_hash, 4),
    )
    import json
    manifest_file = tmp_path / "m.json"
    manifest_file.write_text(
        json.dumps(
            {
                "provider": spec.provider,
                "model_id": spec.model,
                "revision": spec.revision,
                "dimensions": spec.dimensions,
                "input_policy": spec.input_policy,
                "normalization": spec.normalization,
            }
        ),
        encoding="utf-8",
    )
    dep = SystemdEmbeddingDeployment(
        mode="user",
        allow_user_mode_for_tests=True,
        state_dir=tmp_path,
        model_dir=str(tmp_path),
        manifest_path=str(manifest_file),
    )
    worker = VectorIndexWorker(
        db_engine=engine,
        model_spec=spec,
        qdrant_store=store,
        systemd_deployment=dep,
        allow_user_mode_for_tests=True,
    )
    return worker, engine, store, manifest, engine.binding_row


def test_exception_classification_preserves_cleanup_and_42501_precedence():
    """驗證例外分類：Cleanup > 42501(含因果鏈) > Timeout > TransientDB > QdrantWriteUnknown > Permanent。"""
    assert _classify_worker_exception(EmbeddingCleanupUnconfirmed("x")) == "cleanup_unconfirmed"

    # 即使 42501 被包裝在 RuntimeError 因果鏈中，仍須判為 authorization_revoked
    inner_42501 = OperationalError("stmt", {}, Exception())
    inner_42501.orig = SimpleNamespace(sqlstate="42501")
    wrapped = RuntimeError("outer")
    wrapped.__cause__ = inner_42501
    assert _classify_worker_exception(wrapped) == "authorization_revoked"

    # Qdrant 401/403 與 CollectionMismatch 絕不為 transient_external 或 authorization_revoked (DB 撤權)
    assert _classify_worker_exception(QdrantAuthorizationError("401")) == "permanent"
    assert _classify_worker_exception(QdrantCollectionMismatchError("400")) == "permanent"
    assert _classify_worker_exception(QdrantWriteUnknownError("503")) == "transient_external"


def test_mixed_missing_and_mismatch_never_resends_or_completes_build(tmp_path, monkeypatch):
    """重啟對帳時遇混合缺點與既有點不一致，必標記 mismatch、不重送 upsert、且不完成 Build。"""
    op_id = uuid4()
    permit_id = uuid4()
    op_rows = [
        SimpleNamespace(
            operation_id=op_id,
            is_leaf=True,
            state="submitted",
            batch_start=0,
            batch_end=1,
            active_qdrant_permit_id=permit_id,
        )
    ]
    worker, engine, store, manifest, binding = _make_worker(tmp_path, op_rows=op_rows)

    upsert_calls = []
    monkeypatch.setattr(store, "upsert_manifest_batch", lambda *a, **kw: upsert_calls.append(a))
    monkeypatch.setattr(
        store,
        "reconcile_manifest_batch",
        lambda m, s, e: QdrantReconcileResult("mismatch", "point_mismatch", 1, None),
    )

    res = worker._reconcile_unfinished_body(
        binding=binding,
        job_id=uuid4(),
        lease_token=uuid4(),
        build_id=manifest.build_id,
        source_generation=uuid4(),
    )
    assert res.status == "mismatch"
    assert len(upsert_calls) == 0, "mismatch 情境絕不可呼叫 upsert 重送覆寫"
    assert any("reconcile_qdrant_operation" in sql and p["st"] == "mismatch" for sql, p in engine.calls)
    assert any("retry_job" in sql and p["ek"] == "permanent_error" for sql, p in engine.calls)
    assert not any("complete_build" in sql for sql, _ in engine.calls)


def test_missing_points_only_resends_same_operation_path(tmp_path, monkeypatch):
    """僅有缺點時，允許重送一次並完成對帳，且不破壞同一 operation 邊界。"""
    op_id = uuid4()
    permit_id = uuid4()
    op_rows = [
        SimpleNamespace(
            operation_id=op_id,
            is_leaf=True,
            state="submitted",
            batch_start=0,
            batch_end=1,
            active_qdrant_permit_id=permit_id,
        )
    ]
    worker, engine, store, manifest, binding = _make_worker(tmp_path, op_rows=op_rows)

    upsert_calls = []
    rec_calls = [0]

    def fake_reconcile(m, s, e):
        rec_calls[0] += 1
        if rec_calls[0] == 1:
            return QdrantReconcileResult("unknown", "missing_points", 1, None)
        return QdrantReconcileResult("reconciled", "matched", 2, "h" * 64)

    monkeypatch.setattr(store, "upsert_manifest_batch", lambda *a, **kw: upsert_calls.append(a))
    monkeypatch.setattr(store, "reconcile_manifest_batch", fake_reconcile)

    res = worker._reconcile_unfinished_body(
        binding=binding,
        job_id=uuid4(),
        lease_token=uuid4(),
        build_id=manifest.build_id,
        source_generation=uuid4(),
    )
    assert isinstance(res, tuple) and res[1] == permit_id
    assert len(upsert_calls) == 1
    assert not any("retry_job" in sql for sql, _ in engine.calls)


def test_qdrant_error_state_transitions_across_phases(tmp_path, monkeypatch):
    """驗證寫入前 429/503 -> retry_wait；寫入時 401/403 與 400 -> permanent_error；讀回 503 -> 保留對帳。"""
    worker, engine, store, manifest, _ = _make_worker(tmp_path)
    j, tok, bld, gen, bind = uuid4(), uuid4(), manifest.build_id, uuid4(), uuid4()

    # 1. 寫入前暫時性錯誤 (429/503 -> QdrantWriteUnknownError) -> retry_job('transient_error')
    worker._handle_worker_exception(
        job_id=j, lease_token=tok, build_id=bld, source_generation=gen, binding_id=bind,
        exc=QdrantWriteUnknownError("HTTP 429"), external_write_started=False,
    )
    assert engine.calls[-1][1]["r"] == "transient_error"

    # 2. 寫入前授權失效 (401/403) -> permanent_error，絕不進 retry_wait 或 cancel_lease
    worker._handle_worker_exception(
        job_id=j, lease_token=tok, build_id=bld, source_generation=gen, binding_id=bind,
        exc=QdrantAuthorizationError("HTTP 403"), external_write_started=False,
    )
    assert "retry_job" in engine.calls[-1][0] and engine.calls[-1][1]["r"] == "permanent_error"

    # 3. 寫入階段遇 QdrantAuthorizationError -> 標記 unknown(read_failed) + permanent_error
    engine.calls.clear()
    monkeypatch.setattr(
        store, "upsert_manifest_batch", lambda *a, **kw: (_ for _ in ()).throw(QdrantAuthorizationError("401"))
    )
    with pytest.raises(QdrantAuthorizationError):
        worker._execute_prepared_qdrant_write(
            job_id=j, lease_token=tok, build_id=bld, source_generation=gen,
            manifest=manifest, q_permit_id=uuid4(), operation_id=uuid4(), batch_start=0, resolved_end=1,
        )
    assert any("retry_job" in sql and p["ek"] == "permanent_error" for sql, p in engine.calls)

    # 4. 寫入階段遇 503 (QdrantWriteUnknownError) 且讀回亦 503 (read_failed) -> 保留 processing+frozen，不呼叫 retry_job
    engine.calls.clear()
    monkeypatch.setattr(
        store, "upsert_manifest_batch", lambda *a, **kw: (_ for _ in ()).throw(QdrantWriteUnknownError("503"))
    )
    monkeypatch.setattr(
        store, "reconcile_manifest_batch", lambda *a, **kw: QdrantReconcileResult("unknown", "read_failed", None, None)
    )
    with pytest.raises(QdrantWriteUnknownError):
        worker._execute_prepared_qdrant_write(
            job_id=j, lease_token=tok, build_id=bld, source_generation=gen,
            manifest=manifest, q_permit_id=uuid4(), operation_id=uuid4(), batch_start=0, resolved_end=1,
        )
    assert any("reconcile_qdrant_operation" in sql and p["ro"] == "read_failed" for sql, p in engine.calls)
    assert not any("retry_job" in sql for sql, _ in engine.calls)


@pytest.mark.parametrize("bad_result", [None, [], "ok"])
def test_upsert_malformed_2xx_triggers_reconcile_without_permanent_error(tmp_path, monkeypatch, bad_result):
    """upsert 回傳 2xx 但 result 為 null/陣列/字串時，必須保留原 operation_id 進入讀回對帳（一致/失敗/不一致）。"""
    worker, engine, store, manifest, _ = _make_worker(tmp_path)
    j, tok, bld, gen, op_id, permit_id = uuid4(), uuid4(), manifest.build_id, uuid4(), uuid4(), uuid4()

    # 1. 異常 2xx 回覆後讀回一致 -> 使用原 operation_id 完成對帳，絕不呼叫 retry_job('permanent_error')
    upsert_calls = []
    reconcile_calls = []

    def _bad_upsert_req(method, path, body=None):
        upsert_calls.append((method, path))
        return {"status": "ok", "result": bad_result}

    monkeypatch.setattr(store, "_request", _bad_upsert_req)
    monkeypatch.setattr(
        store,
        "reconcile_manifest_batch",
        lambda m, s, e: (reconcile_calls.append((s, e)), QdrantReconcileResult("reconciled", "matched", 2, "h" * 64))[1],
    )
    _, state = worker._execute_prepared_qdrant_write(
        job_id=j, lease_token=tok, build_id=bld, source_generation=gen,
        manifest=manifest, q_permit_id=permit_id, operation_id=op_id, batch_start=0, resolved_end=1,
    )
    assert state == "reconciled"
    assert len(upsert_calls) == 1 and len(reconcile_calls) == 1
    assert any("reconcile_qdrant_operation" in sql and p["oid"] == op_id and p["st"] == "reconciled" for sql, p in engine.calls)
    assert not any("retry_job" in sql for sql, _ in engine.calls)

    # 2. 異常 2xx 回覆後讀回失敗 (read_failed) -> 保留 processing/frozen 與原 operation_id，不呼叫 retry_job
    engine.calls.clear()
    reconcile_calls.clear()
    monkeypatch.setattr(
        store,
        "reconcile_manifest_batch",
        lambda m, s, e: (reconcile_calls.append((s, e)), QdrantReconcileResult("unknown", "read_failed", None, None))[1],
    )
    with pytest.raises(QdrantWriteUnknownError):
        worker._execute_prepared_qdrant_write(
            job_id=j, lease_token=tok, build_id=bld, source_generation=gen,
            manifest=manifest, q_permit_id=permit_id, operation_id=op_id, batch_start=0, resolved_end=1,
        )
    assert len(reconcile_calls) == 1
    assert any("reconcile_qdrant_operation" in sql and p["oid"] == op_id and p["ro"] == "read_failed" for sql, p in engine.calls)
    assert not any("retry_job" in sql for sql, _ in engine.calls)

    # 3. 異常 2xx 回覆後讀回不一致 (point_mismatch) -> 標記 mismatch，不重送、不覆寫、不完成 Build
    engine.calls.clear()
    upsert_calls.clear()
    reconcile_calls.clear()
    monkeypatch.setattr(
        store,
        "reconcile_manifest_batch",
        lambda m, s, e: (reconcile_calls.append((s, e)), QdrantReconcileResult("mismatch", "point_mismatch", 2, None))[1],
    )
    _, state_mis = worker._execute_prepared_qdrant_write(
        job_id=j, lease_token=tok, build_id=bld, source_generation=gen,
        manifest=manifest, q_permit_id=permit_id, operation_id=op_id, batch_start=0, resolved_end=1,
    )
    assert state_mis == "mismatch"
    assert len(upsert_calls) == 1 and len(reconcile_calls) == 1
    assert any("reconcile_qdrant_operation" in sql and p["oid"] == op_id and p["st"] == "mismatch" for sql, p in engine.calls)
    assert any("retry_job" in sql and p["ek"] == "permanent_error" for sql, p in engine.calls)
    assert not any("complete_build" in sql for sql, _ in engine.calls)


def test_worker_float32_readback_overflow_records_point_mismatch(tmp_path, monkeypatch):
    """P3 溢位修正回歸：Qdrant 讀回 1e40 時，Worker 於同一 operation 記 mismatch(point_mismatch)、零重送且不完成 Build。"""
    from src.qdrant_vector_store import expected_point_payload

    worker, engine, store, manifest, _ = _make_worker(tmp_path)
    j, tok, bld, gen = uuid4(), uuid4(), manifest.build_id, uuid4()
    permit_id, op_id = uuid4(), uuid4()

    upsert_calls = []

    def _req(method, path, body=None):
        if method == "PUT" and "/points" in path:
            upsert_calls.append(path)
            return {"status": "ok", "result": {"status": "completed"}}
        if method == "GET":
            return {
                "status": "ok",
                "result": {"config": {"params": {"vectors": {"size": 4, "distance": "Dot"}}}},
            }
        if method == "POST" and "/points" in path:
            c0, c1 = manifest.chunks[0], manifest.chunks[1]
            return {
                "status": "ok",
                "result": [
                    {
                        "id": str(c0.point_id),
                        "payload": expected_point_payload(manifest, c0),
                        "vector": [1e40, 0.0, 0.0, 0.0],
                    },
                    {
                        "id": str(c1.point_id),
                        "payload": expected_point_payload(manifest, c1),
                        "vector": [0.0, 1.0, 0.0, 0.0],
                    },
                ],
            }
        raise AssertionError(f"unexpected {method} {path}")

    monkeypatch.setattr(store, "_request", _req)
    _, state = worker._execute_prepared_qdrant_write(
        job_id=j, lease_token=tok, build_id=bld, source_generation=gen,
        manifest=manifest, q_permit_id=permit_id, operation_id=op_id, batch_start=0, resolved_end=1,
    )
    assert state == "mismatch"
    assert len(upsert_calls) == 1
    assert any(
        "reconcile_qdrant_operation" in sql and p["oid"] == op_id and p["st"] == "mismatch" and p["ro"] == "point_mismatch"
        for sql, p in engine.calls
    )
    assert any("retry_job" in sql and p["ek"] == "permanent_error" for sql, p in engine.calls)
    assert not any("complete_build" in sql for sql, _ in engine.calls)
