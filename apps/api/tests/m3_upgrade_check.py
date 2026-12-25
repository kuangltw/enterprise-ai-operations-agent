"""以真實 Alembic 驗證 0026 → 0027：錯誤的 Worker 登入與被竄改的授權都必須中止並維持 0026。

由 `scripts/testing/run_m3_isolated.py` 在 pytest 之前執行；Migration 要求沒有其他連線，因此不能放進 pytest。
"""

import os
from pathlib import Path
import subprocess
import sys
import time

import psycopg

URL = os.environ["DATABASE_URL"].replace("+psycopg", "")
SQL = Path(__file__).resolve().parents[1] / "migrations/versions/0027_agent_worker_privilege.sql"
OPTIONS = {"usage": "INHERIT TRUE, SET FALSE, ADMIN FALSE", "set": "INHERIT FALSE, SET TRUE, ADMIN FALSE",
           "admin": "INHERIT FALSE, SET FALSE, ADMIN TRUE"}


def execute(*statements: str) -> None:
    with psycopg.connect(URL, autocommit=True) as connection:
        for statement in statements:
            connection.execute(statement)


def value(query: str):
    with psycopg.connect(URL) as connection:
        return connection.execute(query).fetchone()[0]


def upgrade(revision: str) -> subprocess.CompletedProcess:
    time.sleep(0.3)  # 等前一個連線的後端行程結束，否則會被維護視窗檢查擋下。
    return subprocess.run([sys.executable, "-m", "alembic", "upgrade", revision], capture_output=True, text=True)


def must_stay_at_0026(name: str, expected: str, output: str) -> None:
    time.sleep(0.3)
    assert expected in output, f"{name}：預期訊息不符\n{output[-1500:]}"
    assert value("SELECT version_num FROM alembic_version") == "0026_agent_runs", name
    assert value("SELECT to_regprocedure('agent_ops.list_run_publications(uuid,uuid)') IS NULL"), name
    print(f"通過：{name} → 中止並維持 0026")


def main() -> None:
    first = upgrade("0026_agent_runs")
    assert first.returncode == 0, first.stderr[-1500:]
    execute("CREATE ROLE up_worker LOGIN", f"GRANT agent_run_worker TO up_worker WITH {OPTIONS['usage']}",
            "CREATE ROLE up_group NOLOGIN", f"GRANT agent_runtime TO up_group WITH {OPTIONS['usage']}")
    cases = {f"agent_runtime（{name}）": (f"GRANT agent_runtime TO up_worker WITH {option}", "REVOKE agent_runtime FROM up_worker")
             for name, option in OPTIONS.items()}
    cases["間接成員"] = (f"GRANT up_group TO up_worker WITH {OPTIONS['usage']}", "REVOKE up_group FROM up_worker")
    cases["其他固定角色"] = (f"GRANT agent_vector_worker TO up_worker WITH {OPTIONS['usage']}", "REVOKE agent_vector_worker FROM up_worker")
    cases["直接授權資料表"] = ("GRANT SELECT ON public.users TO up_worker", "REVOKE SELECT ON public.users FROM up_worker")
    cases["直接授權欄位"] = ("GRANT SELECT (email) ON public.users TO up_worker", "REVOKE SELECT (email) ON public.users FROM up_worker")
    cases["擁有物件"] = ("CREATE TABLE public.up_owned (id int); ALTER TABLE public.up_owned OWNER TO up_worker", "DROP TABLE public.up_owned")
    for name, (grant, revoke) in cases.items():
        execute(grant)
        result = upgrade("head")
        assert result.returncode != 0, name
        must_stay_at_0026(name, "up_worker", result.stderr)
        execute(revoke)

    sql, marker = SQL.read_text(encoding="utf-8"), "-- ========== Postflight =========="
    assert sql.count(marker) == 1
    tampered = {
        "內部函式擁有者錯誤": "ALTER FUNCTION document_publication.list_publications_core(uuid, uuid, uuid) OWNER TO CURRENT_USER;",
        "內部函式誤授權給 API": "GRANT EXECUTE ON FUNCTION document_publication.list_publications_core(uuid, uuid, uuid) TO agent_runtime;",
        "內部函式誤授權給 PUBLIC": "GRANT EXECUTE ON FUNCTION document_publication.list_publications_core(uuid, uuid, uuid) TO PUBLIC;",
        "擁有者多出欄位權限": "GRANT SELECT (email) ON public.users TO agent_run_owner;",
        "擁有者多出函式權限": "GRANT EXECUTE ON FUNCTION document_publication.assert_runtime_caller() TO agent_run_owner;",
        "Worker 角色多出資料表權限": "GRANT SELECT ON public.users TO agent_run_worker;",
        "Worker 角色多出欄位權限": "GRANT SELECT (email) ON public.users TO agent_run_worker;",
        "Worker 角色多出函式權限": "GRANT EXECUTE ON FUNCTION document_publication.assert_runtime_caller() TO agent_run_worker;",
        "資料表授權給 PUBLIC": "GRANT SELECT ON public.users TO PUBLIC;",
        "欄位授權給 PUBLIC": "GRANT SELECT (email) ON public.users TO PUBLIC;",
        "Worker 角色可建立 Schema": f'GRANT CREATE ON DATABASE "{value("SELECT current_database()")}" TO agent_run_worker;',
        "Worker 角色可在 agent_ops 建立物件": "GRANT CREATE ON SCHEMA agent_ops TO agent_run_worker;",
        "擁有者角色有成員": f"GRANT agent_run_owner TO up_group WITH {OPTIONS['usage']};",
    }
    for name, statement in tampered.items():
        time.sleep(0.3)
        try:
            with psycopg.connect(URL) as connection:
                connection.execute(sql.replace(marker, f"{statement}\n{marker}"))
        except psycopg.Error as error:
            must_stay_at_0026(name, "0027 Postflight", str(error))
        else:
            raise AssertionError(f"{name}：Postflight 沒有攔下")

    result = upgrade("head")
    assert result.returncode == 0, result.stderr[-1500:]
    print("通過：既有單一角色 Worker 登入可升級")
    execute("DROP OWNED BY up_worker, up_group", "DROP ROLE up_worker, up_group")
    time.sleep(0.3)


if __name__ == "__main__":
    main()
