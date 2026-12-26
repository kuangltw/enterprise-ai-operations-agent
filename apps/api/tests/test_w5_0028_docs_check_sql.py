"""W5-0028：部署說明刊載的失效列查核 SQL，必須等於由最新 Migration 的函式本體產生的 SQL。

不需要資料庫。授權條件之後若被新的 Migration 改寫而文件沒有重新產生，資料庫管理員會拿到
算錯的失效列數；這個測試讓那種情況在 CI 失敗。只複製 apps/api 的隔離環境沒有文件，會跳過。
"""

import re
from pathlib import Path

import pytest

from test_m2_05_queue_scan_postgres import SQL_0028, invalid_rows_sql

DOC = Path(__file__).resolve().parents[3] / "docs" / "development" / "GETTING_STARTED.md"


def _normalized(sql: str) -> str:
    return " ".join(sql.replace(";", " ").split())


@pytest.mark.skipif(not DOC.is_file(), reason="此環境沒有 docs/（只複製了 apps/api）")
def test_documented_check_sql_matches_the_function_authorization_check():
    blocks = re.findall(r"```sql\n(.*?)```", DOC.read_text(encoding="utf-8"), re.S)
    documented = [block for block in blocks if "invalid_rows" in block]
    assert len(documented) == 1
    assert _normalized(documented[0]) == _normalized(invalid_rows_sql(SQL_0028.read_text(encoding="utf-8")))
