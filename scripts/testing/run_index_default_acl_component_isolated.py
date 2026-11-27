"""只在一次性隔離 PostgreSQL 測試 0016 草稿的 default ACL 判斷式。

此啟動器不執行完整草稿、不更改其固定阻擋，也不將草稿放入 Alembic
versions。它沿用 key registry runner 的本機 daemon 驗證與資源回收。
"""

from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory


def main() -> None:
    """複製最小測試來源，執行正式 0015 升級後測試獨立判斷式。"""
    root = Path(__file__).resolve().parents[2]
    with TemporaryDirectory(prefix="index-default-acl-component-") as folder:
        temporary = Path(folder)
        testing = temporary / "scripts" / "testing"
        api = temporary / "apps" / "api"
        tests = api / "tests"
        fixtures = tests / "fixtures"
        testing.mkdir(parents=True)
        fixtures.mkdir(parents=True)
        # 共用 runner 的 PostgreSQL-only 路徑會唯讀掛載這兩個目錄。
        for name in ("key_rotation", "storage_safety"):
            (testing / name).mkdir()

        for name in ("run_key_registry.py", "key-registry-requirements.txt"):
            shutil.copyfile(root / "scripts" / "testing" / name, testing / name)
        for name in ("alembic.ini", "pytest.ini"):
            shutil.copyfile(root / "apps" / "api" / name, api / name)
        for name in ("migrations", "src"):
            shutil.copytree(root / "apps" / "api" / name, api / name,
                            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        shutil.copyfile(root / "apps" / "api" / "tests" / "test_index_cancel_default_acl_component.py",
                        tests / "test_index_cancel_default_acl_component.py")
        shutil.copyfile(root / "docs" / "development" / "drafts" / "m2-02" /
                        "0016_index_cancel_lease.sql.draft",
                        fixtures / "0016_index_cancel_lease.sql.draft")

        # --rotation 路徑只建立 PostgreSQL，不啟動 MinIO；測試命令固定，不拼接外部輸入。
        checks = (
            'export DATABASE_URL="$HEAD_DATABASE_URL" RUN_INDEX_CANCEL_ACL_COMPONENT_TESTS=1; '
            'alembic upgrade 0015_index_auth_consume; '
            'python -m pytest -p no:cacheprovider -q --tb=short '
            'tests/test_index_cancel_default_acl_component.py'
        )
        bootstrap = (
            "import importlib.util,sys; p=sys.argv[1]; "
            "spec=importlib.util.spec_from_file_location('isolated_runner',p); "
            "runner=importlib.util.module_from_spec(spec); spec.loader.exec_module(runner); "
            "runner.ROTATION_CHECKS=sys.argv[2]; sys.argv=[p,'--rotation']; runner.main()"
        )
        # 共用 runner 持有本次 Docker 資源識別；外層強殺會跳過它的 finally 清理。
        # 各 Docker 呼叫本身仍有 timeout；daemon 回覆未知時不能據此宣稱零殘留。
        subprocess.run([sys.executable, "-c", bootstrap, str(testing / "run_key_registry.py"), checks],
                       check=True)


if __name__ == "__main__":
    main()
