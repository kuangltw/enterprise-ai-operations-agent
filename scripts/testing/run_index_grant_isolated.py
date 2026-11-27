"""在一次性本機 PostgreSQL 中重現未正式化的索引 grant、epoch 或 consume 草稿測試。

預設兩個 grant 集合各使用新資料庫；--epoch 改以單一新資料庫依原順序跑
獨立 epoch 全集；--consume 跑隔離消費契約測試。此腳本不修改工作區 Migration，也不操作 MinIO 物件。
"""

import argparse
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory


def main():
    """建立暫存測試副本，沿用既有 runner 的本機 daemon 驗證與資源清理。"""
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--epoch", action="store_true", help="只執行獨立授權世代全集")
    group.add_argument("--consume", action="store_true", help="只執行隔離授權消費契約全集")
    group.add_argument("--fenced", action="store_true", help="只執行隔離租約取消隔離測試")
    options = parser.parse_args()
    # 選擇僅來自固定常數；不得將 CLI 或環境輸入拼入測試 shell 指令。
    if options.epoch:
        test_file = "test_index_auth_epoch_postgres.py"
        flag = "RUN_INDEX_AUTH_EPOCH_ISOLATED_TESTS"
        selections = ("",)
    elif options.fenced:
        test_file = "test_index_auth_consume_postgres.py"
        flag = "RUN_INDEX_AUTH_CONSUME_ISOLATED_TESTS"
        selections = ("fenced_cancel",)
    elif options.consume:
        test_file = "test_index_auth_consume_postgres.py"
        flag = "RUN_INDEX_AUTH_CONSUME_ISOLATED_TESTS"
        selections = ("not preexisting_0012_stored_jobs and not fenced_cancel", "preexisting_0012_stored_jobs")
    else:
        test_file = "test_index_auth_grant_postgres.py"
        flag = "RUN_INDEX_AUTH_GRANT_ISOLATED_TESTS"
        selections = ("not preexisting_0012_stored_jobs", "preexisting_0012_stored_jobs")
    root = Path(__file__).resolve().parents[2]
    with TemporaryDirectory(prefix="index-grant-runner-") as folder:
        temporary = Path(folder)
        testing = temporary / "scripts" / "testing"
        api = temporary / "apps" / "api"
        testing.mkdir(parents=True)
        api.mkdir(parents=True)
        for name in ("run_key_registry.py", "key-registry-requirements.txt"):
            shutil.copyfile(root / "scripts" / "testing" / name, testing / name)
        for name in ("alembic.ini", "pytest.ini"):
            shutil.copyfile(root / "apps" / "api" / name, api / name)
        for name in ("migrations", "src", "tests"):
            shutil.copytree(root / "apps" / "api" / name, api / name,
                            ignore=shutil.ignore_patterns("__pycache__", ".pytest_cache", "*.pyc"))

        if options.fenced:
            drafts = root / "docs" / "development" / "drafts" / "m2-02"
            versions = api / "migrations" / "versions"
            sql_text = (drafts / "0016_index_cancel_lease.sql.draft").read_text(encoding="utf-8")
            guard = "DO $$ BEGIN\n  RAISE EXCEPTION '0016 草稿尚未驗證，禁止套用';\nEND $$;"
            if guard not in sql_text:
                raise RuntimeError("0016 草稿缺少預期固定阻擋標記")
            (versions / "0016_index_cancel_lease.sql").write_text(
                sql_text.replace(guard, "-- fenced temp copy", 1), encoding="utf-8"
            )
            shutil.copyfile(
                drafts / "0016_index_cancel_lease.py.draft",
                versions / "0016_index_cancel_lease.py",
            )

        # 每次新 process 都會建立獨立 daemon 資源與資料庫；不輸出產生的憑證。
        if options.fenced:
            commands = [
                (
                    f"export DATABASE_URL=$HEAD_DATABASE_URL {flag}=1; "
                    "alembic upgrade 0012_upload_recovery && "
                    f"python -m pytest -p no:cacheprovider -q --tb=short tests/{test_file} -k \"fenced_cancel\""
                ),
                (
                    "export DATABASE_URL=$HEAD_DATABASE_URL; "
                    "alembic upgrade 0015_index_auth_consume && "
                    "! alembic upgrade head --sql && "
                    "alembic upgrade head && alembic upgrade head && "
                    "! alembic downgrade -1"
                ),
            ]
        else:
            commands = [
                (
                    f"export DATABASE_URL=$HEAD_DATABASE_URL {flag}=1; "
                    "alembic upgrade 0012_upload_recovery; "
                    f"python -m pytest -p no:cacheprovider -q --tb=short tests/{test_file} -k \"{selection}\""
                )
                for selection in selections
            ]
        bootstrap = (
            "import importlib.util,sys; p=sys.argv[1]; cmd=sys.argv[2]; "
            "spec=importlib.util.spec_from_file_location('isolated_runner',p); "
            "r=importlib.util.module_from_spec(spec); spec.loader.exec_module(r); "
            "r.REGISTRY_CHECKS=cmd; sys.argv=[p]; r.main()"
        )
        runner = testing / "run_key_registry.py"
        for cmd in commands:
            subprocess.run([sys.executable, "-c", bootstrap, str(runner), cmd], check=True, timeout=900)


if __name__ == "__main__":
    main()
