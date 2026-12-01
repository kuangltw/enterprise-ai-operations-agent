"""供真實 OS 子程序故障注入與跨程序復原測試使用的獨立 Worker CLI harness。"""

from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import time
from uuid import UUID

from sqlalchemy import create_engine, event, text

from src.embedding_provider import ModelSpec
from src.index_systemd_embedding import SystemdEmbeddingDeployment
from src.qdrant_vector_store import QdrantCollectionConfig, QdrantVectorStore
from src.vector_index_worker import VectorIndexWorker


def _bge_m3_spec() -> ModelSpec:
    return ModelSpec(
        provider="onnx-local",
        model="BAAI/bge-m3",
        revision="5617a9f61b028005a4858fdac845db406aefb181",
        dimensions=1024,
        input_policy="reject_over_limit",
        normalization="l2-float32",
    )


def main() -> int:
    args = json.loads(sys.argv[1])
    mode = args["mode"]
    db_url = args["db_url"]
    qdrant_url = args["qdrant_url"]
    qdrant_token = args["qdrant_token"]
    tenant_id = args["tenant_id"]
    collection = args["collection"]
    state_dir = Path(args["state_dir"])
    model_dir = args["model_dir"]
    manifest_path = args["manifest_path"]
    guard_so = args["guard_so"]

    spec = _bge_m3_spec()
    engine = create_engine(db_url, hide_parameters=True)
    store = QdrantVectorStore(
        base_url=qdrant_url,
        api_token=qdrant_token,
        config=QdrantCollectionConfig(collection, tenant_id, spec.spec_hash, 1024, "Dot"),
    )
    deployment = SystemdEmbeddingDeployment(
        mode="user",
        allow_user_mode_for_tests=True,
        state_dir=state_dir,
        model_dir=model_dir,
        manifest_path=manifest_path,
        guard_so=guard_so,
    )
    worker = VectorIndexWorker(
        db_engine=engine,
        model_spec=spec,
        systemd_deployment=deployment,
        qdrant_store=store,
        allow_user_mode_for_tests=True,
    )

    signal_file = Path(args["signal_file"]) if args.get("signal_file") else None
    ready_to_kill_file = Path(args["ack_file"]) if args.get("ack_file") else None

    if mode == "kill_after_upsert":
        orig_upsert = QdrantVectorStore.upsert_manifest_batch

        def _upsert_and_pause(self, manifest, start_index, end_index):
            orig_upsert(self, manifest, start_index, end_index)
            assert signal_file is not None
            signal_file.write_text("UPSERT_DONE\n", encoding="ascii")
            time.sleep(30.0)

        QdrantVectorStore.upsert_manifest_batch = _upsert_and_pause  # type: ignore[method-assign]
        worker.process_job(UUID(args["job_id"]))
        return 0

    if mode == "kill_during_embedding":
        from src.index_systemd_embedding import SystemdEmbeddingExecutor

        orig_run = SystemdEmbeddingExecutor.run_batch

        def _run_and_pause(self, *, job_id, model_spec_hash, dimensions, deadline, permit_hook=None, release_texts_hook):
            def _hook(unit, inv):
                rem = permit_hook(unit, inv) if permit_hook else 20.0
                assert signal_file is not None
                signal_file.write_text(f"{unit}\n{inv}\n", encoding="ascii")
                time.sleep(30.0)
                return rem

            return orig_run(
                self,
                job_id=job_id,
                model_spec_hash=model_spec_hash,
                dimensions=dimensions,
                deadline=deadline,
                permit_hook=_hook,
                release_texts_hook=release_texts_hook,
            )

        SystemdEmbeddingExecutor.run_batch = _run_and_pause  # type: ignore[method-assign]
        worker.process_job(UUID(args["job_id"]))
        return 0

    if mode in {"pg_terminate_before_write", "pg_terminate_after_write"}:
        target_sql = "record_manifest_with_chunks(" if mode == "pg_terminate_before_write" else "%(vh)s"
        fired = {"done": False}

        def _before_exec(conn, cursor, statement, parameters, context, executemany):
            if not fired["done"] and target_sql in statement:
                fired["done"] = True
                # 取得真實 PostgreSQL backend PID 並通知測試父程序從 PG 端執行 pg_terminate_backend
                cursor.execute("SELECT pg_backend_pid()")
                pid_row = cursor.fetchone()
                backend_pid = int(pid_row[0])
                assert signal_file is not None and ready_to_kill_file is not None
                signal_file.write_text(f"{backend_pid}\n", encoding="ascii")
                deadline = time.monotonic() + 10.0
                while not ready_to_kill_file.exists():
                    if time.monotonic() > deadline:
                        raise TimeoutError("wait for pg_terminate_backend ack timeout")
                    time.sleep(0.05)

        event.listen(engine, "before_cursor_execute", _before_exec)
        try:
            worker.process_job(UUID(args["job_id"]))
        except Exception as exc:
            print(f"EXPECTED_ERR:{type(exc).__name__}:{exc}", flush=True)
            return 3
        return 0

    if mode == "process_job":
        res = worker.process_job(UUID(args["job_id"]))
        print(json.dumps({"status": res.status if res else None}), flush=True)
        return 0

    if mode == "reconcile_unfinished":
        res = worker.reconcile_unfinished_operation(
            job_id=UUID(args["job_id"]),
            lease_token=UUID(args["lease_token"]),
            build_id=UUID(args["build_id"]),
            source_generation=UUID(args["source_generation"]),
        )
        print(json.dumps({"status": res.status, "build_id": str(res.build_id)}), flush=True)
        return 0

    raise ValueError(f"unknown mode: {mode}")


if __name__ == "__main__":
    raise SystemExit(main())
