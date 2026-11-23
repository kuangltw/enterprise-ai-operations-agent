"""在一次性本機 PostgreSQL 中重現未正式化的索引 grant 草稿測試。

兩個測試集合各使用新資料庫；此腳本不修改工作區 Migration，也不操作 MinIO 物件。
"""

from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory


def main():
    """建立暫存測試副本，沿用既有 runner 的本機 daemon 驗證與資源清理。"""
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
        drafts = root / "docs" / "development" / "drafts" / "m2-02"
        for name in ("index_auth_epoch", "index_auth_grant", "0013_index_worker"):
            shutil.copyfile(drafts / f"{name}.sql.draft", api / "migrations" / "versions" / f"{name}.sql")

        # 每次新 process 都會建立獨立 daemon 資源與資料庫；不輸出產生的憑證。
        bootstrap = (
            "import importlib.util,sys; p=sys.argv[1]; selection=sys.argv[2]; "
            "spec=importlib.util.spec_from_file_location('isolated_runner',p); "
            "r=importlib.util.module_from_spec(spec); spec.loader.exec_module(r); "
            "r.REGISTRY_CHECKS='export DATABASE_URL=$HEAD_DATABASE_URL RUN_INDEX_AUTH_GRANT_ISOLATED_TESTS=1; "
            "alembic upgrade 0012_upload_recovery; python -m pytest -p no:cacheprovider -q --tb=short "
            "tests/test_index_auth_grant_postgres.py -k \"'+selection+'\"'; "
            "sys.argv=[p]; r.main()"
        )
        runner = testing / "run_key_registry.py"
        for selection in ("not preexisting_0012_stored_jobs", "preexisting_0012_stored_jobs"):
            subprocess.run([sys.executable, "-c", bootstrap, str(runner), selection], check=True, timeout=900)


if __name__ == "__main__":
    main()
