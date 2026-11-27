"""用既有隔離 runner 驗證合成 intent fence。"""

import sys
from unittest.mock import patch

import run_key_registry


def main() -> None:
    """只建立一次性 PostgreSQL，執行固定測試，不執行 Migration。"""
    checks = (
        'export DATABASE_URL="$HEAD_DATABASE_URL" RUN_SYNTHETIC_SUPERVISOR_FENCE=1; '
        "python -m pytest -p no:cacheprovider -q --tb=short "
        "tests/test_synthetic_supervisor_fence.py"
    )
    with (
        patch.object(run_key_registry, "ROTATION_CHECKS", checks),
        patch.object(sys, "argv", [sys.argv[0], "--rotation"]),
    ):
        run_key_registry.main()


if __name__ == "__main__":
    main()
