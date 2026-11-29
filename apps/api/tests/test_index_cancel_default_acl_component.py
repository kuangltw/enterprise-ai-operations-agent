"""0016 草稿的 default ACL 判斷式元件測試，不執行草稿或啟用 Migration。"""

import hashlib
import os
from pathlib import Path
import secrets

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.pool import NullPool


BEGIN = "/* DEFAULT_ACL_COMPONENT_BEGIN */"
END = "/* DEFAULT_ACL_COMPONENT_END */"
EXPECTED_SHA256 = "6cd6499eadc422c3c30bcb0ffbf9008f547ced0433172acef3a6119ede908594"
FIXTURE = Path("tests/fixtures/0016_index_cancel_lease.sql.draft")
pytestmark = pytest.mark.skipif(
    os.getenv("RUN_INDEX_CANCEL_ACL_COMPONENT_TESTS") != "1",
    reason="需要明確啟用一次性隔離 PostgreSQL",
)


def extract_default_acl_predicate(draft_text):
    """只返回經固定邊界與雜湊核對的 SQL 判斷式，不執行草稿。"""
    if type(draft_text) is not str:
        raise ValueError("invalid component source")
    source = draft_text.replace("\r\n", "\n")
    if source.count(BEGIN) != 1 or source.count(END) != 1:
        raise ValueError("invalid component markers")
    start = source.index(BEGIN) + len(BEGIN)
    end = source.index(END)
    if end < start:
        raise ValueError("invalid component markers")
    expression = source[start:end].strip()
    if hashlib.sha256(expression.encode("utf-8")).hexdigest() != EXPECTED_SHA256:
        raise ValueError("invalid component fingerprint")
    return expression


def has_default_acl_conflict(connection, expression):
    """僅對已核對的元件執行 SELECT；SQL 失敗不可當作防護通過。"""
    if (type(expression) is not str
            or hashlib.sha256(expression.encode("utf-8")).hexdigest() != EXPECTED_SHA256):
        raise ValueError("invalid component fingerprint")
    value = connection.exec_driver_sql("SELECT (" + expression + ")").scalar_one()
    assert type(value) is bool
    return value


@pytest.fixture(scope="module")
def isolated_engine():
    if os.getenv("RUN_INDEX_CANCEL_ACL_COMPONENT_TESTS") != "1":
        pytest.skip("需要明確啟用一次性隔離 PostgreSQL")
    engine = create_engine(os.environ["DATABASE_URL"], poolclass=NullPool)
    assert engine.url.host == "db" and engine.url.database == "registry_head"
    try:
        yield engine
    finally:
        engine.dispose()


@pytest.fixture(scope="module")
def predicate():
    return extract_default_acl_predicate(FIXTURE.read_text(encoding="utf-8"))


def _baseline(connection, expression):
    revisions = connection.execute(text("SELECT version_num FROM alembic_version")).scalars().all()
    assert revisions == ["0015_index_auth_consume"]
    assert connection.scalar(text("SELECT to_regprocedure('index_worker.cancel_lease(uuid,uuid,uuid,uuid,text)')")) is None
    assert connection.scalar(text("SELECT rolsuper FROM pg_roles WHERE rolname = current_user")) is True
    assert has_default_acl_conflict(connection, expression) is False
    old = connection.execute(text("""
        SELECT p.proacl::text, p.proowner, p.prosecdef, p.proconfig::text,
               encode(sha256(convert_to(p.prosrc, 'UTF8')), 'hex')
        FROM pg_proc p WHERE p.oid = 'index_worker.cancel_job(uuid,text)'::regprocedure
    """)).one()
    defaults = connection.execute(text("""
        SELECT defaclrole, defaclnamespace, defaclobjtype, defaclacl::text
        FROM pg_default_acl ORDER BY 1, 2, 3, 4
    """)).all()
    return old, defaults


def test_component_marker_and_fingerprint_reject_mutation():
    source = FIXTURE.read_text(encoding="utf-8")
    predicate = extract_default_acl_predicate(source)
    assert predicate.startswith("EXISTS (")
    for bad in (source.replace(BEGIN, "", 1), source + BEGIN,
                source.replace(END, "", 1), source + END,
                source.replace("d.defaclobjtype = 'f'", "d.defaclobjtype = 'r'", 1)):
        with pytest.raises(ValueError):
            extract_default_acl_predicate(bad)


@pytest.mark.parametrize("mode,expected", [
    ("global_function", True), ("worker_function", True),
    ("other_owner", False), ("other_schema", False), ("table_default", False),
])
def test_default_acl_predicate_targets_only_expected_creator_and_function_scope(isolated_engine, predicate, mode, expected):
    """驗證目標 catalog 注入後的布林結果及獨立連線回滾，非 Migration 驗收。"""
    suffix = secrets.token_hex(6)
    grantee = "acl_component_g_" + suffix
    owner = "acl_component_o_" + suffix
    schema = "acl_component_s_" + suffix
    with isolated_engine.connect() as db:
        tx = db.begin()
        try:
            old, defaults = _baseline(db, predicate)
            db.exec_driver_sql(f'CREATE ROLE "{grantee}" NOLOGIN')
            db.exec_driver_sql(f'CREATE ROLE "{owner}" NOLOGIN')
            db.exec_driver_sql(f'CREATE SCHEMA "{schema}"')
            creator = owner if mode == "other_owner" else db.scalar(text("SELECT current_user"))
            # current_user 是資料庫提供的識別字，不以字串直接拼接。
            quoted_creator = db.scalar(text("SELECT quote_ident(:name)"), {"name": creator})
            target_schema = ("index_worker" if mode == "worker_function" else schema if mode == "other_schema" else None)
            schema_clause = " IN SCHEMA " + db.scalar(text("SELECT quote_ident(:name)"), {"name": target_schema}) if target_schema else ""
            object_type = "TABLES" if mode == "table_default" else "FUNCTIONS"
            privilege = "SELECT" if mode == "table_default" else "EXECUTE"
            db.exec_driver_sql(f'ALTER DEFAULT PRIVILEGES FOR ROLE {quoted_creator}{schema_clause} '
                               f'GRANT {privilege} ON {object_type} TO "{grantee}"')
            namespace = db.scalar(text("SELECT CAST(:name AS regnamespace)::oid"), {"name": target_schema}) if target_schema else 0
            row = db.execute(text("""
                SELECT d.defaclrole = CAST(:creator AS regrole), d.defaclnamespace = :namespace,
                       d.defaclobjtype = :object_type, a.grantee = CAST(:grantee AS regrole),
                       a.grantor = CAST(:creator AS regrole), a.privilege_type = :privilege,
                       NOT a.is_grantable
                FROM pg_default_acl d CROSS JOIN LATERAL aclexplode(d.defaclacl) a
                WHERE d.defaclrole = CAST(:creator AS regrole) AND d.defaclnamespace = :namespace
                  AND d.defaclobjtype = :object_type AND a.grantee = CAST(:grantee AS regrole)
            """), {"creator": creator, "namespace": namespace, "object_type": "r" if mode == "table_default" else "f",
                    "grantee": grantee, "privilege": privilege}).one()
            assert all(value is True for value in row)
            assert has_default_acl_conflict(db, predicate) is expected
        finally:
            tx.rollback()
    # NullPool 確保以新連線檢驗，而非沿用注入時的 session。
    with isolated_engine.connect() as db:
        assert _baseline(db, predicate) == (old, defaults)
        assert db.scalar(text("SELECT to_regrole(:name)"), {"name": grantee}) is None
        assert db.scalar(text("SELECT to_regrole(:name)"), {"name": owner}) is None
        assert db.scalar(text("SELECT to_regnamespace(:name)"), {"name": schema}) is None
