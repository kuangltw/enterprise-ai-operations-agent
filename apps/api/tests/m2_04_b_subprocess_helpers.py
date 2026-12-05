"""M2-04-B 整合測試專用的獨立子行程入口（非測試模組，檔名刻意不以 test_ 開頭）。

用法：`python m2_04_b_subprocess_helpers.py <reconcile|api_search>`，輸入為 stdin 一個 JSON 物件，
結果以單行 JSON 寫到 stdout；任何例外只輸出型別與截斷訊息並以非零碼結束，不輸出環境變數或連線字串。

設計理由：子行程是全新的 Python 直譯器，沒有測試主行程的記憶體、閉包或環境繼承，
因此能證明結果只依賴持久資料（PostgreSQL）與外部服務設定，而非舊物件狀態或主密鑰。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import traceback
from pathlib import Path
from urllib import error as urllib_error
from urllib import request as urllib_request
from uuid import UUID

_MASTER_ENV_NAMES = ("QDRANT_JWT_SECRET",)
_MASTER_ENV_PREFIX = "QDRANT_BROKER_"


def _load_spec(manifest_path: Path):
    from src.embedding_provider import ModelSpec

    raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    return ModelSpec(
        provider=raw["provider"],
        model=raw["model_id"],
        revision=raw["revision"],
        dimensions=int(raw["dimensions"]),
        input_policy=raw.get("input_policy", "reject_over_limit"),
        normalization=raw.get("normalization", "l2-float32"),
        profile_version=raw.get("profile_version", "dense_v1"),
        vocab_size=int(raw["vocab_size"]) if raw.get("vocab_size") is not None else None,
    )


def run_reconcile(req: dict) -> dict:
    """以全新行程只靠 DATABASE_URL、QDRANT_URL 與唯讀於此行程的集合 rw 權杖重建 Worker 並對帳。

    不繼承任何舊 Worker／Store 物件；lease_token、build_id 等識別值只是「找回哪一個未完成 operation」
    的指標，Manifest 與 operation 內容全部由 PostgreSQL 讀回。
    """
    from sqlalchemy import create_engine

    from src.index_systemd_embedding import SystemdEmbeddingDeployment
    from src.qdrant_vector_store import QdrantCollectionConfig, QdrantVectorStore
    from src.vector_index_worker import VectorIndexWorker

    spec = _load_spec(Path(req["manifest_path"]))
    store = QdrantVectorStore(
        base_url=os.environ["QDRANT_URL"],
        api_token=os.environ["QDRANT_API_TOKEN"],
        config=QdrantCollectionConfig(
            collection_name=req["collection"],
            tenant_id=req["tenant_id"],
            model_spec_hash=spec.spec_hash,
            dimensions=1024,
            profile_version="hybrid_v1",
        ),
    )
    deployment = SystemdEmbeddingDeployment(
        mode="user",
        allow_user_mode_for_tests=True,
        model_dir=req["model_dir"],
        manifest_path=req["manifest_path"],
        state_dir=req["state_dir"],
        guard_so=req["guard_so"],
    )
    engine = create_engine(os.environ["DATABASE_URL"], echo=False, hide_parameters=True)
    try:
        worker = VectorIndexWorker(
            db_engine=engine,
            model_spec=spec,
            qdrant_store=store,
            systemd_deployment=deployment,
            allow_user_mode_for_tests=True,
        )
        result = worker.reconcile_unfinished_operation(
            job_id=UUID(req["job_id"]),
            lease_token=UUID(req["lease_token"]),
            build_id=UUID(req["build_id"]),
            source_generation=UUID(req["source_generation"]),
        )
    finally:
        engine.dispose()
    return {
        "pid": os.getpid(),
        "ppid": os.getppid(),
        "status": result.status,
        "build_id": str(result.build_id),
        "job_id": str(result.job_id),
        "manifest_hash": result.manifest_hash,
    }


def _http(method: str, url: str, token: str, body: dict | None) -> int:
    request = urllib_request.Request(
        url,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"api-key": token, **({"Content-Type": "application/json"} if body is not None else {})},
        method=method,
    )
    try:
        with urllib_request.urlopen(request, timeout=10) as resp:
            return resp.status
    except urllib_error.HTTPError as exc:
        return exc.code


def _check_account_isolation(req: dict) -> list[str]:
    """在 API 子行程內檢查「專用非 root、無提權」帳號模型，回傳失敗項目（空清單代表全數通過）。

    前提：三帳號模型（維運者＝測試主行程持有主密鑰；Broker 帳號；API 帳號）。
    pid／uid 由可信的主行程傳入。每個失敗以具體項目字串回報，避免只得到一個籠統的布林值。
    """
    failures: list[str] = []
    euid = os.geteuid()
    if euid == 0:
        failures.append("euid_is_root")
    if euid == int(req["main_uid"]):
        failures.append("euid_equals_test_main_process_uid")
    if euid == int(req["broker_uid"]):
        failures.append("euid_equals_broker_uid")
    leaked = sorted(k for k in os.environ if k in _MASTER_ENV_NAMES or k.startswith(_MASTER_ENV_PREFIX))
    if leaked:
        failures.append(f"master_env_present:{','.join(leaked)}")
    for label, pid in (("main", req["main_pid"]), ("broker", req["broker_pid"])):
        for name in ("environ", "mem"):
            path = f"/proc/{int(pid)}/{name}"
            try:
                with open(path, "rb") as fh:
                    fh.read(1)
                failures.append(f"{label}_proc_{name}_readable")
            except PermissionError:
                pass
            except OSError as exc:  # 行程不存在等：無法證明被拒絕，視為失敗
                failures.append(f"{label}_proc_{name}_unexpected_{type(exc).__name__}")
    try:
        sudo = subprocess.run(["sudo", "-n", "true"], capture_output=True, timeout=20)
        if sudo.returncode == 0:
            failures.append("sudo_n_true_succeeded")
    except FileNotFoundError:
        pass  # 找不到 sudo 執行檔：本項探測視為未取得 sudo；不代表已稽核所有提權途徑（capabilities、setuid 等）
    return failures


def run_api_search(req: dict) -> dict:
    """在專用 API 帳號、不持有任何 Qdrant 主密鑰的行程內，以真實 API 對真實資料執行搜尋並嘗試以 Broker 憑證寫刪。"""
    def _leaked() -> list[str]:
        return sorted(k for k in os.environ if k in _MASTER_ENV_NAMES or k.startswith(_MASTER_ENV_PREFIX))

    leaked_before_import = _leaked()
    failures = _check_account_isolation(req)
    try:
        Path(f"/proc/{int(req['broker_pid'])}/environ").read_bytes()
        broker_environ_readable = True
    except PermissionError:
        broker_environ_readable = False

    from fastapi.testclient import TestClient

    from src.knowledge_search import get_qdrant_search_store
    from src.main import app

    out: dict = {
        "euid": os.geteuid(),
        "leaked_master_env": sorted(set(leaked_before_import) | set(_leaked())),
        "broker_environ_readable": broker_environ_readable,
        "isolation_failures": failures,
        "searches": {},
    }
    client = TestClient(app)
    for name, spec in req["searches"].items():
        resp = client.post(
            "/api/v1/knowledge/search",
            headers={"Authorization": f"Bearer {spec['token']}", "X-Tenant-ID": req["tenant_id"]},
            json={"query": spec["query"], "top_k": 10},
        )
        body = resp.json() if resp.status_code == 200 else {}
        out["searches"][name] = {
            "status": resp.status_code,
            "document_ids": sorted(it["document_id"] for it in body.get("items", [])),
        }

    store = get_qdrant_search_store(UUID(req["tenant_id"]), req["model_spec_hash"])
    token = store._api_token
    base = os.environ["QDRANT_URL"]
    col = req["collection"]
    out["broker_token_attempts"] = {
        "put_points": _http("PUT", f"{base}/collections/{col}/points?wait=true", token, {"points": []}),
        "delete_points": _http(
            "POST", f"{base}/collections/{col}/points/delete?wait=true", token, {"points": [req["any_point_id"]]}
        ),
        "delete_collection": _http("DELETE", f"{base}/collections/{col}", token, None),
    }
    return out


def main() -> int:
    mode = sys.argv[1]
    req = json.loads(sys.stdin.read())
    try:
        result = {"reconcile": run_reconcile, "api_search": run_api_search}[mode](req)
    except BaseException as exc:  # noqa: BLE001 - 子行程需把任何失敗轉成可診斷的 JSON
        print(json.dumps({"error": type(exc).__name__, "message": str(exc)[:300]}))
        traceback.print_exc(file=sys.stderr)
        return 1
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
