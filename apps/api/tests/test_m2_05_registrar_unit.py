"""M2-05-1 Registrar 核心單元測試（U1、U2、U5 設定與 manifest）；不需任何外部服務。"""

import json
import logging
import os
import re
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID

import pytest
from sqlalchemy import create_engine
from sqlalchemy.exc import DBAPIError, InterfaceError, OperationalError

from src import vector_job_registrar as reg
from src.embedding_provider import ModelSpec
from test_m2_05_matrix_postgres import PROTECTED_TABLES, PROTECTED_TABLES_0025  # 單一來源；匯入不需 PG 旗標，只是不啟用其整合測試

API_ROOT = Path(__file__).resolve().parents[1]
URL = "postgresql+psycopg://u:p@127.0.0.1:1/x"
SECRET_URL = "postgresql+psycopg://leakuser:leakpass-9f3@127.0.0.1:1/x"
TENANT = UUID("11111111-1111-1111-1111-111111111111")
JOB = UUID("22222222-2222-2222-2222-222222222222")
VECTOR_HASH = "8907de79dd1c0c60e7593f3cd6b628f43cd4318ffe535136f89a81d34096725d"

MANIFEST = {
    "provider": "local-onnx",
    "model_id": "bge-m3",
    "revision": "r1",
    "dimensions": 1024,
    "profile_version": "hybrid_v1",
    "vocab_size": 250002,
    "files": {},
}


def _manifest_hash(raw=MANIFEST) -> str:
    return ModelSpec(
        provider=raw["provider"], model=raw["model_id"], revision=raw["revision"],
        dimensions=raw["dimensions"], profile_version="hybrid_v1", vocab_size=raw["vocab_size"],
    ).spec_hash


def _write(tmp_path, content, name="m.json") -> str:
    p = tmp_path / name
    p.write_bytes(content if isinstance(content, bytes) else json.dumps(content).encode())
    return str(p)


def _env(**extra):
    base = {"VECTOR_REGISTRAR_DATABASE_URL": URL, "VECTOR_REGISTRAR_MODEL_SPEC_HASH": VECTOR_HASH}
    base.update(extra)
    return base


class _SecretOrig(Exception):
    """模擬驅動例外：字串化會帶出秘密（如含密碼的連線字串），用來驗證日誌與例外不外洩。"""

    def __init__(self, sqlstate, msg):
        super().__init__(msg)
        self.sqlstate = sqlstate


def _sqlstate_exc(cls, state, msg="boom secret"):
    exc = cls("SELECT 1", {}, _SecretOrig(state, msg))
    assert msg in str(exc)  # 前提：秘密確實存在於例外字串，後續「不外洩」斷言才有意義
    return exc


# ---------------------------------------------------------------- U1


def test_namespace_matches_design_constant():
    assert str(reg.VECTOR_INITIAL_REQUEST_NAMESPACE) == "a310cf47-4819-5694-b2b2-463679304d38"


def test_request_key_fixed_vector():
    assert str(reg.derive_initial_request_key(TENANT, JOB, VECTOR_HASH)) == "b77a5946-610a-577b-beff-e1a74fb9bdc0"


def test_request_key_changes_when_any_input_changes():
    base = reg.derive_initial_request_key(TENANT, JOB, VECTOR_HASH)
    assert base == reg.derive_initial_request_key(TENANT, JOB, VECTOR_HASH)
    assert base != reg.derive_initial_request_key(JOB, JOB, VECTOR_HASH)
    assert base != reg.derive_initial_request_key(TENANT, TENANT, VECTOR_HASH)
    assert base != reg.derive_initial_request_key(TENANT, JOB, "0" * 64)


@pytest.mark.parametrize("bad", [VECTOR_HASH.upper(), VECTOR_HASH[:-1], VECTOR_HASH + "0", " " + VECTOR_HASH[1:], "g" * 64, "", None])
def test_request_key_rejects_non_lowercase_hex_hash(bad):
    with pytest.raises(ValueError):
        reg.derive_initial_request_key(TENANT, JOB, bad)


def test_request_key_rejects_non_uuid_instances():
    with pytest.raises(ValueError):
        reg.derive_initial_request_key(str(TENANT), JOB, VECTOR_HASH)  # type: ignore[arg-type]


# ---------------------------------------------------------------- U2 safe engine


def _engine(**overrides):
    kwargs = dict(hide_parameters=True, isolation_level="READ COMMITTED")
    kwargs.update(overrides)
    return create_engine(URL, **kwargs)


def test_safe_engine_from_builder_passes_and_has_expected_parameters():
    cfg = reg.RegistrarConfig(database_url=URL, model_spec_hash=VECTOR_HASH)
    engine = reg.build_registrar_engine(cfg)
    try:
        assert engine.pool.size() == 2 and engine.pool._max_overflow == 2
        assert engine.pool._pre_ping is True
        assert engine.echo is False and not engine.pool.echo and engine.hide_parameters is True
        assert engine.dialect._on_connect_isolation_level == "READ COMMITTED"
        reg._assert_safe_engine(engine)
    finally:
        engine.dispose()


def test_builder_passes_connect_args(monkeypatch):
    captured = {}

    def fake(url, **kw):
        captured.update(kw)
        return _engine()

    monkeypatch.setattr(reg, "create_engine", fake)
    reg.build_registrar_engine(reg.RegistrarConfig(database_url=URL, model_spec_hash=VECTOR_HASH))
    assert captured["connect_args"] == {"connect_timeout": 5, "options": "-c lock_timeout=2000ms -c statement_timeout=5000ms"}
    assert (captured["echo"], captured["echo_pool"], captured["hide_parameters"]) == (False, False, True)
    assert captured["isolation_level"] == "READ COMMITTED"


@pytest.mark.parametrize(
    "overrides",
    [
        {"echo": True},
        {"echo": "debug"},
        {"echo_pool": True},
        {"echo_pool": "debug"},
        {"hide_parameters": False},
        {"isolation_level": "AUTOCOMMIT"},
        {"isolation_level": "SERIALIZABLE"},
        {"isolation_level": None},  # 未顯式設定 READ COMMITTED
    ],
)
def test_assert_safe_engine_rejects_unsafe_create_engine_options(overrides):
    engine = _engine(**overrides)
    with pytest.raises(reg.UnsafeWorkerConfiguration):
        reg._assert_safe_engine(engine)


def test_assert_safe_engine_rejects_autocommit_via_execution_options():
    engine = _engine().execution_options(isolation_level="AUTOCOMMIT")
    with pytest.raises(reg.UnsafeWorkerConfiguration):
        reg._assert_safe_engine(engine)


def test_assert_safe_engine_accepts_read_committed_via_execution_options_only():
    engine = _engine(isolation_level=None).execution_options(isolation_level="READ COMMITTED")
    reg._assert_safe_engine(engine)


@pytest.mark.parametrize("name", ["sqlalchemy.engine", "sqlalchemy.engine.Engine", "sqlalchemy.pool"])
def test_assert_safe_engine_rejects_debug_loggers(name):
    engine = _engine()
    lg = logging.getLogger(name)
    previous = lg.level
    lg.setLevel(logging.DEBUG)
    try:
        with pytest.raises(reg.UnsafeWorkerConfiguration):
            reg._assert_safe_engine(engine)
    finally:
        lg.setLevel(previous)


@pytest.mark.parametrize("name", ["sqlalchemy.engine", "sqlalchemy.engine.Engine", "sqlalchemy.pool"])
def test_assert_safe_engine_rejects_info_loggers_that_would_log_sql_text(name):
    """§1.3：不得輸出 SQL 日誌；SQLAlchemy 在 INFO 就會記錄 SQL 文字（審查 M2051-S02）。"""
    engine = _engine()
    lg = logging.getLogger(name)
    previous = lg.level
    lg.setLevel(logging.INFO)
    try:
        with pytest.raises(reg.UnsafeWorkerConfiguration):
            reg._assert_safe_engine(engine)
    finally:
        lg.setLevel(previous)


def test_registrar_constructor_rejects_unsafe_engine():
    cfg = reg.RegistrarConfig(database_url=URL, model_spec_hash=VECTOR_HASH)
    with pytest.raises(reg.UnsafeWorkerConfiguration):
        reg.VectorJobRegistrar(_engine(echo=True), cfg)


def test_builder_error_does_not_leak_url(monkeypatch):
    def boom(url, **kw):
        raise ValueError(f"cannot connect {url}")

    monkeypatch.setattr(reg, "create_engine", boom)
    with pytest.raises(reg.UnsafeWorkerConfiguration) as info:
        reg.build_registrar_engine(reg.RegistrarConfig(database_url=SECRET_URL, model_spec_hash=VECTOR_HASH))
    assert "leakpass" not in str(info.value) and info.value.__cause__ is None and info.value.__suppress_context__


def test_config_repr_omits_url():
    cfg = reg.RegistrarConfig(database_url=SECRET_URL, model_spec_hash=VECTOR_HASH)
    assert "leakpass" not in repr(cfg) and "leakuser" not in repr(cfg)


@pytest.mark.parametrize("bad", ["not a url leakpass", "mysql://leakuser:leakpass@h/x", "postgresql://leakuser:leakpass@h:notaport/x", "http://leakpass"])
def test_invalid_url_message_never_contains_original(bad):
    with pytest.raises(reg.UnsafeWorkerConfiguration) as info:
        reg.load_registrar_config_from_env(_env(VECTOR_REGISTRAR_DATABASE_URL=bad))
    assert "leakpass" not in str(info.value)


# ---------------------------------------------------------------- U5 environment


def test_module_does_not_import_settings_or_db():
    code = (
        "import sys; sys.path.insert(0, r'%s'); import src.vector_job_registrar; "
        "bad=[m for m in ('src.settings','src.db') if m in sys.modules]; "
        "sys.exit(1 if bad else 0)" % API_ROOT
    )
    env = {k: v for k, v in os.environ.items() if k != "DATABASE_URL"}
    result = subprocess.run([sys.executable, "-I", "-c", code], cwd=str(API_ROOT), env=env, capture_output=True)
    assert result.returncode == 0, result.stderr.decode()[-300:]


def test_does_not_read_dotenv(tmp_path, monkeypatch):
    (tmp_path / ".env").write_text(f"VECTOR_REGISTRAR_DATABASE_URL={URL}\nVECTOR_REGISTRAR_MODEL_SPEC_HASH={VECTOR_HASH}\n")
    monkeypatch.chdir(tmp_path)
    for k in list(os.environ):
        if k.startswith("VECTOR_REGISTRAR_"):
            monkeypatch.delenv(k)
    with pytest.raises(reg.UnsafeWorkerConfiguration):
        reg.load_registrar_config_from_env()


def test_load_defaults():
    cfg = reg.load_registrar_config_from_env(_env())
    assert cfg.tenant_id is None and cfg.poll_interval_seconds == 2.0
    assert cfg.batch_size == 50 and cfg.max_backoff_seconds == 30.0 and cfg.model_spec_hash == VECTOR_HASH


def test_only_database_url_fallback_is_refused():
    with pytest.raises(reg.UnsafeWorkerConfiguration):
        reg.load_registrar_config_from_env({"DATABASE_URL": URL, "VECTOR_REGISTRAR_MODEL_SPEC_HASH": VECTOR_HASH})


@pytest.mark.parametrize("blank", ["", "   ", "\t"])
def test_database_url_empty_or_blank_refused(blank):
    with pytest.raises(reg.UnsafeWorkerConfiguration):
        reg.load_registrar_config_from_env(_env(VECTOR_REGISTRAR_DATABASE_URL=blank))


@pytest.mark.parametrize("blank", ["", "   "])
def test_tenant_id_present_but_empty_or_blank_refused(blank):
    with pytest.raises(reg.UnsafeWorkerConfiguration):
        reg.load_registrar_config_from_env(_env(VECTOR_REGISTRAR_TENANT_ID=blank))


def test_tenant_id_valid_and_invalid():
    assert reg.load_registrar_config_from_env(_env(VECTOR_REGISTRAR_TENANT_ID=str(TENANT))).tenant_id == TENANT
    with pytest.raises(reg.UnsafeWorkerConfiguration):
        reg.load_registrar_config_from_env(_env(VECTOR_REGISTRAR_TENANT_ID="nope"))


@pytest.mark.parametrize(
    "name", ["POLL_INTERVAL_SECONDS", "BATCH_SIZE", "MAX_BACKOFF_SECONDS"]
)
def test_numeric_empty_means_default_and_blank_refused(name):
    cfg = reg.load_registrar_config_from_env(_env(**{f"VECTOR_REGISTRAR_{name}": ""}))
    assert cfg.batch_size == 50
    with pytest.raises(reg.UnsafeWorkerConfiguration):
        reg.load_registrar_config_from_env(_env(**{f"VECTOR_REGISTRAR_{name}": "   "}))


@pytest.mark.parametrize(
    "name,value",
    [("POLL_INTERVAL_SECONDS", "0.4"), ("POLL_INTERVAL_SECONDS", "301"), ("POLL_INTERVAL_SECONDS", "nan"),
     ("BATCH_SIZE", "0"), ("BATCH_SIZE", "201"), ("BATCH_SIZE", "1.5"), ("MAX_BACKOFF_SECONDS", "0.9"),
     ("MAX_BACKOFF_SECONDS", "inf")],
)
def test_numeric_out_of_range_refused(name, value):
    with pytest.raises(reg.UnsafeWorkerConfiguration):
        reg.load_registrar_config_from_env(_env(**{f"VECTOR_REGISTRAR_{name}": value}))


def test_hash_empty_string_counts_as_not_provided_and_requires_manifest():
    with pytest.raises(reg.UnsafeWorkerConfiguration):
        reg.load_registrar_config_from_env({"VECTOR_REGISTRAR_DATABASE_URL": URL, "VECTOR_REGISTRAR_MODEL_SPEC_HASH": ""})


@pytest.mark.parametrize("bad", ["   ", VECTOR_HASH.upper(), "abc"])
def test_hash_blank_or_malformed_refused(bad):
    with pytest.raises(reg.UnsafeWorkerConfiguration):
        reg.load_registrar_config_from_env(_env(VECTOR_REGISTRAR_MODEL_SPEC_HASH=bad))


def test_manifest_only_and_consistency(tmp_path):
    path = _write(tmp_path, MANIFEST)
    only = reg.load_registrar_config_from_env({"VECTOR_REGISTRAR_DATABASE_URL": URL, "VECTOR_REGISTRAR_MODEL_MANIFEST_PATH": path})
    assert only.model_spec_hash == _manifest_hash()
    both = reg.load_registrar_config_from_env(_env(VECTOR_REGISTRAR_MODEL_SPEC_HASH=_manifest_hash(), VECTOR_REGISTRAR_MODEL_MANIFEST_PATH=path))
    assert both.model_spec_hash == _manifest_hash()
    with pytest.raises(reg.UnsafeWorkerConfiguration):
        reg.load_registrar_config_from_env(_env(VECTOR_REGISTRAR_MODEL_MANIFEST_PATH=path))  # hash 不一致


def test_manifest_path_empty_is_unprovided_blank_refused():
    assert reg.load_registrar_config_from_env(_env(VECTOR_REGISTRAR_MODEL_MANIFEST_PATH="")).model_spec_hash == VECTOR_HASH
    with pytest.raises(reg.UnsafeWorkerConfiguration):
        reg.load_registrar_config_from_env(_env(VECTOR_REGISTRAR_MODEL_MANIFEST_PATH="   "))


# ---------------------------------------------------------------- U5 manifest


def _reject(path):
    with pytest.raises(reg.UnsafeWorkerConfiguration) as info:
        reg.model_spec_hash_from_manifest(path)
    assert str(path) not in str(info.value)


def test_manifest_valid_matches_modelspec_hash(tmp_path):
    assert reg.model_spec_hash_from_manifest(_write(tmp_path, MANIFEST)) == _manifest_hash()


def test_manifest_rejects_dense_profile_and_missing_profile(tmp_path):
    _reject(_write(tmp_path, {**MANIFEST, "profile_version": "dense_v1"}))
    no_profile = {k: v for k, v in MANIFEST.items() if k != "profile_version"}
    _reject(_write(tmp_path, no_profile, "n.json"))


def test_manifest_rejects_oversize(tmp_path):
    big = json.dumps({**MANIFEST, "pad": "x" * 70000}).encode()
    assert len(big) > 65536
    _reject(_write(tmp_path, big))


@pytest.mark.parametrize("literal", ["NaN", "Infinity", "-Infinity"])
def test_manifest_rejects_non_finite_constants(tmp_path, literal):
    body = json.dumps(MANIFEST)[:-1] + f', "extra": {literal}}}'
    _reject(_write(tmp_path, body.encode()))


@pytest.mark.parametrize("field,value", [("dimensions", True), ("vocab_size", True), ("dimensions", 1024.0), ("dimensions", "1024"), ("revision", 7), ("provider", None)])
def test_manifest_rejects_wrong_field_types(tmp_path, field, value):
    _reject(_write(tmp_path, {**MANIFEST, field: value}))


@pytest.mark.parametrize("content", [b"[]", b"not json", b"\xff\xfe", b'"str"'])
def test_manifest_rejects_non_object_or_garbage(tmp_path, content):
    _reject(_write(tmp_path, content))


def test_manifest_rejects_missing_file_and_directory(tmp_path):
    _reject(str(tmp_path / "missing.json"))
    _reject(str(tmp_path))


def test_manifest_rejects_symlink_when_creatable(tmp_path):
    target = _write(tmp_path, MANIFEST)
    link = tmp_path / "link.json"
    try:
        os.symlink(target, link)
    except (OSError, NotImplementedError):
        pytest.skip("本環境無建立符號連結權限；由下方 reparse point 模擬測試覆蓋 Windows 分支")
    _reject(str(link))


def test_windows_branch_rejects_reparse_point(tmp_path, monkeypatch):
    path = _write(tmp_path, MANIFEST)
    real = os.lstat(path)

    class Fake:
        st_mode, st_ino, st_dev, st_size = real.st_mode, real.st_ino, real.st_dev, real.st_size
        st_file_attributes = 0x400

    monkeypatch.setattr(reg.os, "lstat", lambda p: Fake())
    with pytest.raises(reg.UnsafeWorkerConfiguration):
        reg._read_manifest_bytes_windows(path)


def test_windows_branch_rejects_replaced_file_and_closes_fd(tmp_path, monkeypatch):
    path = _write(tmp_path, MANIFEST)
    real = os.lstat(path)

    class Fake:
        st_mode, st_dev, st_size, st_file_attributes = real.st_mode, real.st_dev, real.st_size, 0
        st_ino = real.st_ino + 1

    closed = []
    real_close = os.close
    monkeypatch.setattr(reg.os, "lstat", lambda p: Fake())
    monkeypatch.setattr(reg.os, "close", lambda fd: (closed.append(fd), real_close(fd)))
    with pytest.raises(reg.UnsafeWorkerConfiguration):
        reg._read_manifest_bytes_windows(path)
    assert len(closed) == 1


def test_windows_branch_reads_regular_file(tmp_path):
    path = _write(tmp_path, MANIFEST)
    assert json.loads(reg._read_manifest_bytes_windows(path))["model_id"] == "bge-m3"


@pytest.mark.skipif(not hasattr(os, "O_NOFOLLOW"), reason="本平台沒有 O_NOFOLLOW，POSIX 分支不適用")
def test_posix_branch_rejects_symlink_and_closes_fd_on_oversize(tmp_path, monkeypatch):
    target = _write(tmp_path, MANIFEST)
    link = tmp_path / "l.json"
    os.symlink(target, link)
    with pytest.raises(reg.UnsafeWorkerConfiguration):
        reg._read_manifest_bytes_posix(str(link))
    closed = []
    real_close = os.close
    monkeypatch.setattr(reg.os, "close", lambda fd: (closed.append(fd), real_close(fd)))
    with pytest.raises(reg.UnsafeWorkerConfiguration):
        reg._read_manifest_bytes_posix(_write(tmp_path, b"x" * 70000, "big.json"))
    assert len(closed) == 1


# ---------------------------------------------------------------- 錯誤分類（§4.2）


def test_extract_sqlstate_from_orig_and_cause_chain():
    assert reg.extract_sqlstate(_sqlstate_exc(OperationalError, "55P03")) == "55P03"
    inner = SimpleNamespace(sqlstate=None)
    outer = RuntimeError("x")
    outer.__cause__ = _sqlstate_exc(DBAPIError, "40001")
    assert reg.extract_sqlstate(outer) == "40001"
    assert reg.extract_sqlstate(OperationalError("s", {}, inner)) is None


@pytest.mark.parametrize("state,expected", [(None, True), ("08006", True), ("53300", True), ("57P01", True), ("55P03", True), ("42501", False), ("28P01", False), ("23505", False)])
def test_transient_connection_error_rule(state, expected):
    assert reg.is_transient_connection_error(_sqlstate_exc(OperationalError, state), state) is expected
    assert reg.is_transient_connection_error(_sqlstate_exc(DBAPIError, state), state) is False  # 非 Operational／Interface
    if state is None:
        assert reg.is_transient_connection_error(_sqlstate_exc(InterfaceError, state), state) is True


@pytest.mark.parametrize(
    "exc,expected",
    [
        (_sqlstate_exc(OperationalError, "42501"), "fatal"),
        (_sqlstate_exc(DBAPIError, "22023"), "fatal"),
        (_sqlstate_exc(OperationalError, "28P01"), "fatal"),
        (_sqlstate_exc(OperationalError, "3D000"), "fatal"),
        (_sqlstate_exc(DBAPIError, "42883"), "fatal"),
        (_sqlstate_exc(OperationalError, None), "transient"),
        (_sqlstate_exc(OperationalError, "57P01"), "transient"),
        (_sqlstate_exc(OperationalError, "08006"), "transient"),
        (ValueError("x"), "unexpected"),
    ],
)
def test_classify_scan_error(exc, expected):
    assert reg.classify_scan_error(exc) == expected


@pytest.mark.parametrize(
    "exc,expected",
    [
        (_sqlstate_exc(DBAPIError, "42501"), "skip_authorization"),
        (_sqlstate_exc(DBAPIError, "22023"), "skip_conflict"),
        (_sqlstate_exc(DBAPIError, "55000"), "skip_anomaly"),
        (_sqlstate_exc(OperationalError, "55P03"), "lock_timeout"),
        (_sqlstate_exc(DBAPIError, "55P03"), "lock_timeout"),  # 驅動包成其他子類仍依 SQLSTATE
        (_sqlstate_exc(DBAPIError, "40001"), "item_transient"),
        (_sqlstate_exc(DBAPIError, "40P01"), "item_transient"),
        (_sqlstate_exc(DBAPIError, "57014"), "item_transient"),
        (_sqlstate_exc(OperationalError, "28P01"), "fatal"),
        (_sqlstate_exc(DBAPIError, "42P01"), "fatal"),
        (_sqlstate_exc(OperationalError, None), "connection_transient"),
        (_sqlstate_exc(OperationalError, "57P01"), "connection_transient"),
        (_sqlstate_exc(OperationalError, "23505"), "unexpected"),  # 永久性 SQLSTATE 的 OperationalError 不可視為暫時性
        (RuntimeError("x"), "unexpected"),
    ],
)
def test_classify_item_error(exc, expected):
    assert reg.classify_item_error(exc) == expected


# ---------------------------------------------------------------- run_once（不連線，stub 掉資料庫呼叫）


class _FakeRegistrar(reg.VectorJobRegistrar):
    """以腳本化結果取代資料庫呼叫，只驗證 run_once 的控制流程。"""

    def __init__(self, batches, outcomes, batch_size=2, **kw):
        cfg = reg.RegistrarConfig(database_url=URL, model_spec_hash=VECTOR_HASH, batch_size=batch_size)
        super().__init__(_engine(), cfg, **kw)
        self.batches, self.outcomes, self.cursors = list(batches), dict(outcomes), []

    def _scan(self, cursor):
        self.cursors.append(cursor)
        return self.batches.pop(0) if self.batches else []

    def _register_one(self, tenant_id, source_job_id):
        out = self.outcomes.get(source_job_id, "accepted")
        if isinstance(out, BaseException):
            raise out
        return out


def _row(n):
    from datetime import datetime, timezone
    return (TENANT, UUID(int=n), datetime(2026, 1, 1, tzinfo=timezone.utc))


def test_run_once_counts_and_pages_by_keyset():
    r = _FakeRegistrar([[_row(1), _row(2)], [_row(3)]], {UUID(int=2): "replay"})
    rep = r.run_once()
    assert (rep.accepted, rep.replayed, rep.batches_executed, rep.candidates_fetched) == (2, 1, 2, 3)
    assert r.cursors[0] == (None, None) and r.cursors[1] == (_row(2)[2], UUID(int=2))


def test_run_once_stops_when_full_batch_without_progress_or_cooldown():
    boom = _sqlstate_exc(DBAPIError, "42501")
    r = _FakeRegistrar([[_row(1), _row(2)], [_row(3)]], {UUID(int=1): boom, UUID(int=2): boom})
    rep = r.run_once()
    assert rep.skipped_authorization == 2 and rep.batches_executed == 1  # 整批新失敗，提早停輪


def test_run_once_pages_past_cooldown_only_batch():
    boom = _sqlstate_exc(DBAPIError, "22023")
    clock = [0.0]
    r = _FakeRegistrar([[_row(1), _row(2)], [_row(3)]], {UUID(int=1): boom, UUID(int=2): boom}, clock=lambda: clock[0])
    r._start_cooldown((TENANT, UUID(int=1)))
    r._start_cooldown((TENANT, UUID(int=2)))
    rep = r.run_once()
    assert rep.cooldown_skipped == 2
    assert rep.accepted == 1  # 冷卻批仍翻頁到第三筆


def test_run_once_three_consecutive_lock_timeouts_trigger_early_backoff():
    lock = _sqlstate_exc(OperationalError, "55P03")
    r = _FakeRegistrar([[_row(1), _row(2), _row(3), _row(4)]], {UUID(int=i): lock for i in (1, 2, 3, 4)}, batch_size=4)
    rep = r.run_once()
    assert rep.early_backoff_triggered and rep.skipped_transient == 3 and rep.batches_executed == 1


def test_run_once_success_resets_lock_timeout_counter():
    lock = _sqlstate_exc(OperationalError, "55P03")
    r = _FakeRegistrar([[_row(1), _row(2), _row(3), _row(4)]], {UUID(int=1): lock, UUID(int=2): lock, UUID(int=4): lock}, batch_size=4)
    rep = r.run_once()
    assert not rep.early_backoff_triggered and rep.accepted == 1 and rep.skipped_transient == 3


def test_run_once_connection_transient_aborts_round_with_backoff():
    r = _FakeRegistrar([[_row(1), _row(2)]], {UUID(int=1): _sqlstate_exc(OperationalError, None)})
    rep = r.run_once()
    assert rep.early_backoff_triggered and rep.transient_errors == 1 and rep.accepted == 0


def test_run_once_fatal_item_raises_registrar_fatal_error_without_message_leak():
    r = _FakeRegistrar([[_row(1)]], {UUID(int=1): _sqlstate_exc(OperationalError, "28P01")})
    with pytest.raises(reg.RegistrarFatalError) as info:
        r.run_once()
    assert info.value.sqlstate == "28P01" and "boom secret" not in str(info.value)


def test_run_once_scan_fatal_and_transient():
    class Scan(_FakeRegistrar):
        err = None

        def _scan(self, cursor):
            raise self.err

    r = Scan([], {})
    r.err = _sqlstate_exc(DBAPIError, "42501")
    with pytest.raises(reg.RegistrarFatalError):
        r.run_once()
    r.err = _sqlstate_exc(OperationalError, None)
    assert r.run_once().early_backoff_triggered


def test_run_once_checks_stop_event_between_items():
    stop = threading.Event()

    class Stopper(_FakeRegistrar):
        def _register_one(self, t, j):
            stop.set()
            return "accepted"

    r = Stopper([[_row(1), _row(2)]], {})
    assert r.run_once(stop).accepted == 1


def test_cooldown_expires_and_is_bounded(monkeypatch):
    now = [0.0]
    r = _FakeRegistrar([], {}, clock=lambda: now[0])
    key = (TENANT, UUID(int=1))
    r._start_cooldown(key)
    assert r._in_cooldown(key)
    now[0] = 2.1
    assert not r._in_cooldown(key)
    monkeypatch.setattr(reg, "COOLDOWN_MAX_ENTRIES", 3)
    for i in range(10, 16):
        r._start_cooldown((TENANT, UUID(int=i)))
    assert len(r._cooldowns) <= 3


def test_logs_never_contain_exception_message(caplog):
    caplog.set_level(logging.INFO, logger="vector_job_registrar")
    r = _FakeRegistrar([[_row(1)]], {UUID(int=1): _sqlstate_exc(DBAPIError, "22023")})
    r.run_once()
    assert caplog.records and all("boom secret" not in rec.getMessage() for rec in caplog.records)


# ================================================================ M2-05-2：U3 補齊（§4.2 逐列）
#
# 以下以 _FakeRegistrar 腳本化單筆結果，只驗證狀態機；真實資料庫語意見 test_m2_05_registrar_postgres.py。

LOCK = _sqlstate_exc(OperationalError, "55P03")
_NON_RESET_STATES = ["42501", "22023", "55000", "40001", "40P01", "57014"]


@pytest.mark.parametrize("state", ["42501", "22023", "28P01", "3D000", "3F000", "42883", "42P01"])
@pytest.mark.parametrize("cls", [OperationalError, DBAPIError])
def test_scan_fatal_sqlstates_fail_closed_without_message_leak(state, cls):
    class Scan(_FakeRegistrar):
        def _scan(self, cursor):
            raise _sqlstate_exc(cls, state)

    with pytest.raises(reg.RegistrarFatalError) as info:
        Scan([], {}).run_once()
    assert (info.value.stage, info.value.sqlstate) == ("scan", state)
    assert "boom secret" not in str(info.value)


@pytest.mark.parametrize("state", ["28P01", "3D000", "3F000", "42883", "42P01"])
def test_item_fatal_sqlstates_fail_closed(state):
    r = _FakeRegistrar([[_row(1)]], {UUID(int=1): _sqlstate_exc(OperationalError, state)})
    with pytest.raises(reg.RegistrarFatalError) as info:
        r.run_once()
    assert (info.value.stage, info.value.sqlstate) == ("register", state)


@pytest.mark.parametrize("state", ["57P01", "08006", "53300", None])
def test_scan_transient_errors_back_off_and_next_round_restarts(state):
    class Scan(_FakeRegistrar):
        def _scan(self, cursor):
            self.cursors.append(cursor)
            raise _sqlstate_exc(OperationalError, state)

    r = Scan([], {})
    rep = r.run_once()
    assert (rep.early_backoff_triggered, rep.transient_errors, rep.batches_executed) == (True, 1, 0)


def test_scan_operational_error_with_permanent_sqlstate_is_not_transient():
    """帶永久 SQLSTATE（23505）的 OperationalError 不是暫時性：分類為 unexpected，且不得被當成可重試的連線錯誤。"""
    assert reg.classify_scan_error(_sqlstate_exc(OperationalError, "23505")) == "unexpected"
    assert reg.classify_item_error(_sqlstate_exc(OperationalError, "23505")) == "unexpected"
    r = _FakeRegistrar([[_row(1), _row(2)]], {UUID(int=1): _sqlstate_exc(OperationalError, "23505")})
    rep = r.run_once()
    assert rep.early_backoff_triggered and rep.accepted == 0 and not r._cooldowns  # 中止本輪、不寫冷卻


def test_unexpected_exception_is_logged_by_class_only_and_backs_off(caplog):
    caplog.set_level(logging.DEBUG, logger="vector_job_registrar")
    r = _FakeRegistrar([[_row(1)]], {UUID(int=1): RuntimeError("boom secret")})
    rep = r.run_once()
    assert rep.early_backoff_triggered and rep.transient_errors == 1
    assert all("boom secret" not in rec.getMessage() for rec in caplog.records)


@pytest.mark.parametrize(
    "state,attr",
    [("42501", "skipped_authorization"), ("22023", "skipped_conflict"), ("55000", "skipped_anomaly"),
     ("40001", "skipped_transient"), ("40P01", "skipped_transient"), ("57014", "skipped_transient")],
)
def test_item_skip_classes_count_and_write_cooldown(state, attr):
    r = _FakeRegistrar([[_row(1)]], {UUID(int=1): _sqlstate_exc(DBAPIError, state)})
    rep = r.run_once()
    assert getattr(rep, attr) == 1 and (TENANT, UUID(int=1)) in r._cooldowns and not rep.early_backoff_triggered


@pytest.mark.parametrize("status", ["accepted", "replay"])
def test_accepted_and_replay_reset_consecutive_lock_timeouts(status):
    out = {UUID(int=1): LOCK, UUID(int=2): LOCK, UUID(int=3): status, UUID(int=4): LOCK, UUID(int=5): LOCK}
    r = _FakeRegistrar([[_row(i) for i in range(1, 6)]], out, batch_size=5)
    rep = r.run_once()
    assert not rep.early_backoff_triggered and rep.skipped_transient == 4


@pytest.mark.parametrize("state", _NON_RESET_STATES)
def test_other_item_errors_neither_reset_nor_increment_lock_timeout_count(state):
    """55P03、X、55P03、55P03：X 不歸零也不累加，故第三筆 55P03 提早退避（若 X 誤歸零則不會觸發）。"""
    out = {UUID(int=1): LOCK, UUID(int=2): _sqlstate_exc(DBAPIError, state), UUID(int=3): LOCK, UUID(int=4): LOCK}
    r = _FakeRegistrar([[_row(i) for i in range(1, 5)]], out, batch_size=4)
    rep = r.run_once()
    assert rep.early_backoff_triggered and rep.skipped_transient >= 3
    assert rep.accepted == 0


def test_non_lock_errors_do_not_increment_lock_timeout_count():
    """四筆 22023 不得被算成連續 55P03：不提早退避。"""
    boom = _sqlstate_exc(DBAPIError, "22023")
    r = _FakeRegistrar([[_row(i) for i in range(1, 5)]], {UUID(int=i): boom for i in range(1, 5)}, batch_size=4)
    assert not r.run_once().early_backoff_triggered


def test_cooldown_skip_neither_resets_nor_increments_lock_timeout_count():
    r = _FakeRegistrar(
        [[_row(i) for i in range(1, 5)]], {UUID(int=i): LOCK for i in (1, 2, 4)}, batch_size=4, clock=lambda: 0.0
    )
    r._start_cooldown((TENANT, UUID(int=3)))
    rep = r.run_once()
    assert rep.cooldown_skipped == 1 and rep.early_backoff_triggered and rep.skipped_transient == 3


def test_three_consecutive_lock_timeouts_stop_before_processing_remaining_rows():
    registered = []

    class Track(_FakeRegistrar):
        def _register_one(self, t, j):
            registered.append(j)
            return super()._register_one(t, j)

    r = Track([[_row(i) for i in range(1, 6)]], {UUID(int=i): LOCK for i in (1, 2, 3)}, batch_size=5)
    rep = r.run_once()
    assert rep.early_backoff_triggered and registered == [UUID(int=1), UUID(int=2), UUID(int=3)]


# ================================================================ M2-05-2：U4 補齊（Keyset 狀態機與停止）


def test_staggered_batch_49_in_cooldown_plus_1_expired_failure_still_pages():
    """49 筆仍在冷卻、1 筆冷卻到期後再失敗：整批 accepted+replayed==0 但 cooldown_skipped>0，必須翻頁。"""
    now = [0.0]
    boom = _sqlstate_exc(DBAPIError, "22023")
    first = [_row(i) for i in range(1, 51)]
    r = _FakeRegistrar([first, [_row(51)]], {UUID(int=50): boom}, batch_size=50, clock=lambda: now[0])
    r._start_cooldown((TENANT, UUID(int=50)))  # t=0 起算 2s，將先到期
    now[0] = 1.5
    for i in range(1, 50):
        r._start_cooldown((TENANT, UUID(int=i)))  # 1.5+2=3.5 才到期
    now[0] = 2.5
    rep = r.run_once()
    assert rep.cooldown_skipped == 49 and rep.skipped_conflict == 1
    assert rep.batches_executed == 2 and rep.accepted == 1  # 後方一筆被處理


def test_whole_batch_of_new_failures_stops_round_and_next_round_resets_cursor():
    boom = _sqlstate_exc(DBAPIError, "42501")
    r = _FakeRegistrar(
        [[_row(1), _row(2)], [_row(3), _row(4)], [_row(5), _row(6)]],
        {UUID(int=1): boom, UUID(int=2): boom}, clock=lambda: 100.0,
    )
    first = r.run_once()
    assert first.batches_executed == 1 and r.cursors == [(None, None)]
    r.run_once()
    assert r.cursors[1] == (None, None)  # 下一輪重置游標，不沿用


def test_cursor_resets_after_reaching_tail():
    r = _FakeRegistrar([[_row(1), _row(2)], [_row(3)], [_row(4)]], {})
    r.run_once()
    r.run_once()
    assert r.cursors == [(None, None), (_row(2)[2], UUID(int=2)), (None, None)]


def test_stop_event_set_before_round_prevents_any_scan():
    stop = threading.Event()
    stop.set()
    r = _FakeRegistrar([[_row(1)]], {})
    rep = r.run_once(stop)
    assert r.cursors == [] and rep.batches_executed == 0


def test_stop_event_takes_effect_between_every_item_and_blocks_next_batch():
    stop = threading.Event()
    registered = []

    class Stopper(_FakeRegistrar):
        def _register_one(self, t, j):
            registered.append(j)
            if len(registered) == 2:
                stop.set()
            return "accepted"

    r = Stopper([[_row(i) for i in range(1, 5)], [_row(5)]], {}, batch_size=4)
    rep = r.run_once(stop)
    assert registered == [UUID(int=1), UUID(int=2)] and rep.accepted == 2 and len(r.cursors) == 1


def test_stop_event_set_during_cooldown_skips_stops_immediately():
    stop = threading.Event()
    registered = []

    class Stopper(_FakeRegistrar):
        def _in_cooldown(self, key):
            hit = super()._in_cooldown(key)
            if key[1] == UUID(int=1):
                stop.set()
            return hit

        def _register_one(self, t, j):
            registered.append(j)
            return "accepted"

    r = Stopper([[_row(1), _row(2)]], {}, clock=lambda: 0.0)
    r._start_cooldown((TENANT, UUID(int=1)))
    r.run_once(stop)
    assert registered == []


# ================================================================ M2-05-2：Q1 游標跨輪保留


class _PagedRegistrar(_FakeRegistrar):
    """依 (created_at, job_id) 排序的真實 Keyset 語意假資料庫：已登錄者不再出現。"""

    def __init__(self, count, **kw):
        super().__init__([], {}, **kw)
        self.rows = [_row(i) for i in range(1, count + 1)]
        self.registered = []

    def _scan(self, cursor):
        self.cursors.append(cursor)
        live = [x for x in self.rows if x[1] not in self.registered]
        if cursor[0] is not None:
            live = [x for x in live if (x[2], x[1]) > cursor]
        return live[: self._config.batch_size]

    def _register_one(self, tenant_id, source_job_id):
        self.registered.append(source_job_id)
        return "accepted"


def test_cursor_is_kept_across_rounds_when_drain_budget_is_exhausted():
    """排序最前面 501 筆持續失敗並在冷卻中：每輪 10 批 x 50 = 500 筆耗盡預算，
    若下一輪又重置游標，後方合法候選永遠到不了；游標必須保留到下一輪。"""
    r = _PagedRegistrar(502, batch_size=50, max_drain_batches=10, clock=lambda: 0.0)
    for i in range(1, 502):
        r._start_cooldown((TENANT, UUID(int=i)))
    rounds = 0
    while UUID(int=502) not in r.registered and rounds < 4:
        r.run_once()
        rounds += 1
    assert UUID(int=502) in r.registered and rounds <= 2
    assert r.cursors[10] == (_row(500)[2], UUID(int=500))  # 第二輪自第 500 筆之後續掃


def test_cursor_resets_after_tail_following_budget_exhaustion():
    r = _PagedRegistrar(502, batch_size=50, max_drain_batches=10, clock=lambda: 0.0)
    for i in range(1, 502):
        r._start_cooldown((TENANT, UUID(int=i)))
    r.run_once()
    r.run_once()  # 掃到尾端（非滿批）
    n = len(r.cursors)
    r.run_once()
    assert r.cursors[n] == (None, None)


def test_cursor_resets_after_abort_or_scan_error_even_if_budget_was_reached():
    class Abort(_PagedRegistrar):
        def _scan(self, cursor):
            if len(self.cursors) == 2:  # 第三輪的第一次掃描失敗
                self.cursors.append(cursor)
                raise _sqlstate_exc(OperationalError, None)
            return super()._scan(cursor)

    r = Abort(502, batch_size=50, max_drain_batches=1, clock=lambda: 0.0)
    for i in range(1, 503):
        r._start_cooldown((TENANT, UUID(int=i)))
    r.run_once()  # 第 1 輪預算耗盡 -> 保留游標
    r.run_once()  # 第 2 輪自保留游標續掃
    r.run_once()  # 第 3 輪掃描錯誤 -> 重置
    assert r.cursors[2] != (None, None)  # 前提：第 3 輪確實帶著保留的游標
    r.run_once()
    assert r.cursors[-1] == (None, None)


# ================================================================ M2-05-2：run_forever（§4.3）
#
# 時鐘、亂數與等待都由注入的假物件取代，完全不真的休眠。


class _HiRng:
    """uniform 一律回傳上界，讓延遲可精確斷言；同時記錄抖動範圍是否符合設計。"""

    def __init__(self):
        self.ranges = []

    def uniform(self, lo, hi):
        self.ranges.append((lo, hi))
        return hi


class _ScriptedStop:
    """可記錄 wait 逾時參數的假 stop_event；第 stop_after 次 wait 之後視為已停止。"""

    def __init__(self, stop_after):
        self.waits, self.stop_after = [], stop_after

    def is_set(self):
        return len(self.waits) >= self.stop_after

    def wait(self, timeout=None):
        self.waits.append(timeout)
        return self.is_set()


class _LoopRegistrar(_FakeRegistrar):
    """run_once 依腳本回傳報告或拋出例外；腳本耗盡後回傳成功報告。"""

    def __init__(self, script, *, poll=2.0, max_backoff=30.0, **kw):
        super().__init__([], {}, **kw)
        self._config = reg.RegistrarConfig(
            database_url=URL, model_spec_hash=VECTOR_HASH, poll_interval_seconds=poll, max_backoff_seconds=max_backoff
        )
        self.script, self.calls, self.disposed = list(script), 0, 0
        self._engine = SimpleNamespace(dispose=self._dispose)

    def _dispose(self):
        self.disposed += 1

    def run_once(self, stop_event=None):
        self.calls += 1
        item = self.script.pop(0) if self.script else reg.RegistrationBatchReport()
        if isinstance(item, BaseException):
            raise item
        return item


def _bad():
    return reg.RegistrationBatchReport(early_backoff_triggered=True, transient_errors=1)


def test_run_forever_polls_with_plus_minus_15_percent_jitter():
    rng, stop = _HiRng(), _ScriptedStop(2)
    _LoopRegistrar([], poll=2.0, rng=rng).run_forever(stop)
    assert rng.ranges == [(0.85, 1.15)] * 2
    assert stop.waits == [pytest.approx(2.0 * 1.15)] * 2


def test_run_forever_exponential_backoff_is_capped_with_jitter():
    rng, stop = _HiRng(), _ScriptedStop(7)
    _LoopRegistrar([_bad()] * 7, max_backoff=30.0, rng=rng).run_forever(stop)
    expected = [min(30.0, 1.0 * 2 ** (n - 1)) * 1.2 for n in range(1, 8)]
    assert stop.waits == [pytest.approx(x) for x in expected]
    assert set(rng.ranges) == {(0.8, 1.2)}


def test_run_forever_successful_round_resets_consecutive_errors():
    stop = _ScriptedStop(4)
    _LoopRegistrar([_bad(), _bad(), reg.RegistrationBatchReport(), _bad()], rng=_HiRng()).run_forever(stop)
    assert stop.waits == [pytest.approx(x) for x in (1.2, 2.4, 2.0 * 1.15, 1.2)]


def test_run_forever_backoff_exponent_cannot_overflow():
    stop = _ScriptedStop(2000)
    _LoopRegistrar([_bad()] * 2000, max_backoff=300.0, rng=_HiRng()).run_forever(stop)
    assert max(stop.waits) == pytest.approx(300.0 * 1.2)


def test_run_forever_unexpected_exception_counts_as_error_and_continues(caplog):
    caplog.set_level(logging.DEBUG, logger="vector_job_registrar")
    stop = _ScriptedStop(2)
    r = _LoopRegistrar([RuntimeError("boom secret"), reg.RegistrationBatchReport()], rng=_HiRng())
    r.run_forever(stop)
    assert r.calls == 2 and stop.waits[0] == pytest.approx(1.2)
    assert all("boom secret" not in rec.getMessage() for rec in caplog.records)


def test_run_forever_fatal_error_propagates_and_disposes_engine():
    fatal = reg.RegistrarFatalError("scan", "42501", "DBAPIError")
    r = _LoopRegistrar([fatal], rng=_HiRng())
    with pytest.raises(reg.RegistrarFatalError):
        r.run_forever(_ScriptedStop(5))
    assert r.disposed == 1


def test_run_forever_unsafe_configuration_propagates():
    r = _LoopRegistrar([reg.UnsafeWorkerConfiguration("x")], rng=_HiRng())
    with pytest.raises(reg.UnsafeWorkerConfiguration):
        r.run_forever(_ScriptedStop(5))
    assert r.disposed == 1


def test_run_forever_stops_cleanly_before_first_round_and_disposes_engine():
    stop = threading.Event()
    stop.set()
    r = _LoopRegistrar([], rng=_HiRng())
    r.run_forever(stop)
    assert r.calls == 0 and r.disposed == 1


def test_run_forever_sleep_is_interruptible_by_real_stop_event():
    """第一輪結束時設定 stop：依 Event.wait 的語意，休眠立即返回，迴圈乾淨結束並 dispose。"""
    stop = threading.Event()

    class SetsStop(_LoopRegistrar):
        def run_once(self, stop_event=None):
            stop.set()
            return super().run_once(stop_event)

    r = SetsStop([], poll=300.0, rng=_HiRng())
    r.run_forever(stop)  # 若改用 time.sleep 會卡 345 秒
    assert r.calls == 1 and r.disposed == 1


# ---------------------------------------------------------------- M2-05-2 審查補正（TDD）


class _RecordingDb:
    """只記錄語句的假連線：驗證交易內實際送出的 SQL 順序，不需資料庫。"""

    def __init__(self, log):
        self._log = log

    def exec_driver_sql(self, sql, *a, **kw):
        self._log.append(sql)

    def execute(self, statement, *a, **kw):
        self._log.append(str(statement))
        return SimpleNamespace(all=lambda: [])


class _RecordingEngine:
    def __init__(self):
        self.statements = []

    def begin(self):
        log = self.statements

        class _Tx:
            def __enter__(self_inner):
                return _RecordingDb(log)

            def __exit__(self_inner, *exc):
                return False

        return _Tx()


def test_scan_transaction_sets_per_transaction_lock_and_statement_timeouts():
    """審查 M2-05-D01（資安）：掃描交易與登錄交易一樣需要每交易逾時（設計 §1.3 雙層逾時）。

    函式內的 SET LOCAL statement_timeout 對當次呼叫不生效（0024 W6 註解），外部注入、沒帶
    connect_args.options 的 Engine 在掃描時就沒有語句上限，且全程持有共享 advisory lock。
    """
    cfg = reg.RegistrarConfig(database_url=URL, model_spec_hash=VECTOR_HASH)
    registrar = reg.VectorJobRegistrar(_engine(), cfg)
    recorder = _RecordingEngine()
    registrar._engine = recorder
    registrar._scan((None, None))
    assert recorder.statements[0] == "SET TRANSACTION READ ONLY"
    assert reg.LOCK_TIMEOUT_SQL in recorder.statements[1:3]
    assert reg.STATEMENT_TIMEOUT_SQL in recorder.statements[1:3]
    assert "list_initial_candidates" in recorder.statements[3]


@pytest.mark.parametrize("value", [0, -1, 1001])
def test_constructor_rejects_out_of_range_max_drain_batches(value):
    """審查 M2-05-2-D04（架構）：<=0 會讓 run_once 不掃描也不報錯而悄悄空轉，必須在建構時拒絕。"""
    cfg = reg.RegistrarConfig(database_url=URL, model_spec_hash=VECTOR_HASH)
    with pytest.raises(reg.UnsafeWorkerConfiguration):
        reg.VectorJobRegistrar(_engine(), cfg, max_drain_batches=value)


# ---------------------------------------------------------------------------
# 0024 三份手寫受保護清單一致性（靜態，不需任何旗標；路徑不依賴 cwd）
# ---------------------------------------------------------------------------

_SQL_0024 = Path(__file__).resolve().parents[1] / "migrations/versions/0024_vector_initial_candidates.sql"


def _protected_value_lists_in_0024(path=_SQL_0024):
    """擷取 Migration SQL 中所有「連續 10 行以上以 ('schema', 'relation') 開頭」的 VALUES 清單。"""
    sql = path.read_text(encoding="utf-8")
    pair = re.compile(r"^\s*\('(\w+)',\s*'(\w+)'\)")  # 不錨定行尾：最後一列後可能緊接 ") AS ..."
    runs, current = [], []
    for line in sql.splitlines():
        m = pair.match(line)
        if m:
            current.append(m.groups())
        else:
            if len(current) >= 10:
                runs.append(current)
            current = []
    return runs


def test_0024_protected_lists_are_identical_to_a1():
    """審查 M2-05-2-D02／M2-05-D03：函式閉包、Postflight 計數、Postflight 零權限三份手寫清單必須一致。

    W7 的計數斷言只能抓到物件改名或遺失，抓不到「三份清單內容不同」；只改其中一份會讓
    Postflight 或函式在沒有測試失敗的情況下悄悄變弱。
    """
    runs = _protected_value_lists_in_0024()
    assert len(runs) == 3
    for run in runs:
        assert len(run) == 26 and set(run) == set(PROTECTED_TABLES)


def test_0025_protected_lists_add_only_the_candidate_queue():
    """W5-0025：0025 的 Preflight 清單為 0024 的 26 筆（建表前佇列尚不存在）；函式閉包、Postflight 計數、
    Postflight 零權限三份清單都必須是 26 筆加上待登錄佇列（27 筆）。

    只改其中一份（例如漏加函式本體的佇列項目）時，誤授 Registrar 佇列權限就不會被閉包檢查擋下。
    """
    runs = _protected_value_lists_in_0024(_SQL_0024.with_name("0025_vector_candidate_queue.sql"))
    assert [len(run) for run in runs] == [26, 27, 27, 27]
    assert set(runs[0]) == set(PROTECTED_TABLES)
    for run in runs[1:]:
        assert set(run) == set(PROTECTED_TABLES_0025)


def test_0028_protected_lists_match_0025():
    """W5-0028：0028 以 CREATE OR REPLACE 重寫函式本體，閉包清單又多一份副本；函式閉包、Postflight 計數、
    Postflight 零權限三份都必須與 0025 的 27 筆相同（Preflight 不再另列清單）。"""
    runs = _protected_value_lists_in_0024(_SQL_0024.with_name("0028_vector_candidate_queue_scan.sql"))
    assert [len(run) for run in runs] == [27, 27, 27]
    for run in runs:
        assert set(run) == set(PROTECTED_TABLES_0025)
