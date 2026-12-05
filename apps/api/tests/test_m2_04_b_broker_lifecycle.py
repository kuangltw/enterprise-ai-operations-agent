"""Qdrant Token Broker 兩階段啟動、實例鎖與 shutdown 的生命週期單元測試（僅限 Linux）。

涵蓋：重疊實例拒絕、組態錯誤不碰檔案系統、殘留 socket 清除、shutdown 只刪自身 inode、
鎖檔 O_NOFOLLOW／類型／擁有者檢查、socket 目錄權限。全部使用短路徑暫存目錄（AF_UNIX 107 位元組上限）。
"""

from __future__ import annotations

import os
import shutil
import socket
import stat
import tempfile
import threading
from pathlib import Path

import pytest

from src import qdrant_token_broker as qb

pytestmark = pytest.mark.skipif(not hasattr(socket, "SO_PEERCRED"), reason="需要 Linux SO_PEERCRED")

_FAKE_SECRET = "fake-test-secret-0123456789abcdef-xyz"  # 非真實密鑰，僅供測試
_HASH = "a" * 64
_TENANT = "00000000-0000-4000-8000-000000000001"


@pytest.fixture
def sock_dir():
    """短路徑、權限 0700 的暫存目錄，避免 pytest tmp_path 過長超出 AF_UNIX 上限。"""
    d = Path(tempfile.mkdtemp(prefix="qb", dir="/tmp"))
    os.chmod(d, 0o700)
    try:
        yield d
    finally:
        shutil.rmtree(d, ignore_errors=True)


@pytest.fixture
def servers():
    """追蹤並確實關閉測試啟動的實例，避免殘留執行緒與鎖。"""
    started: list[tuple[qb.QdrantTokenBrokerServer, threading.Thread | None]] = []

    def _start(srv: qb.QdrantTokenBrokerServer, *, serve: bool = True):
        thread = None
        if serve:
            thread = threading.Thread(target=srv.serve_forever, daemon=True)
            thread.start()
        started.append((srv, thread))
        return srv

    yield _start
    for srv, thread in started:
        try:
            if thread is not None:
                srv.shutdown()
                thread.join(timeout=3)
            else:
                srv._server.server_close()
                srv._release_lock()
        except Exception:
            pass


def _make(path: Path, **overrides) -> qb.QdrantTokenBrokerServer:
    kwargs = dict(
        socket_path=path,
        jwt_secret=_FAKE_SECRET,
        allowed_model_spec_hashes=frozenset({_HASH}),
    )
    kwargs.update(overrides)
    return qb.QdrantTokenBrokerServer(**kwargs)


def _request_token(path: Path) -> bytes:
    body = ('{"tenant_id":"%s","model_spec_hash":"%s"}' % (_TENANT, _HASH)).encode()
    raw = (
        b"POST /v1/tokens/read HTTP/1.1\r\nHost: uds\r\nContent-Type: application/json\r\n"
        + b"Content-Length: " + str(len(body)).encode() + b"\r\nConnection: close\r\n\r\n" + body
    )
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as c:
        c.settimeout(3)
        c.connect(str(path))
        c.sendall(raw)
        chunks = []
        while True:
            data = c.recv(4096)
            if not data:
                break
            chunks.append(data)
    return b"".join(chunks)


def _ident(path: Path) -> tuple[int, int]:
    st = os.lstat(path)
    return (st.st_dev, st.st_ino)


def _lock_is_free(path: Path) -> bool:
    import fcntl

    fd = os.open(str(path) + ".lock", os.O_RDWR)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except BlockingIOError:
        return False
    finally:
        os.close(fd)


# ---- 情境 1：重疊實例 ----

def test_second_instance_is_rejected_while_first_is_alive_and_first_socket_stays_usable(sock_dir, servers):
    path = sock_dir / "b.sock"
    first = servers(_make(path))
    before = _ident(path)

    with pytest.raises(qb.QdrantBrokerConfigurationError, match="另一個"):
        _make(path)

    assert _ident(path) == before
    response = _request_token(path)
    assert response.startswith(b"HTTP/1.1 200") and b'"token"' in response
    assert first._lock_fd >= 0


# ---- 情境 2：第一階段組態錯誤不碰檔案系統 ----

def _snapshot(path: Path):
    return _ident(path), _ident(Path(str(path) + ".lock"))


@pytest.mark.parametrize(
    "override",
    [
        pytest.param({"socket_mode": 0o666}, id="world-bits"),
        pytest.param({"socket_mode": 0o770}, id="exec-bit"),
        pytest.param({"jwt_secret": "   "}, id="blank-secret"),
        pytest.param({"jwt_secret": "short"}, id="short-secret"),
        pytest.param({"jwt_secret": "change-" + "x" * 40}, id="placeholder-secret"),
        pytest.param({"allowed_peer_uids": frozenset({65534})}, id="nobody-uid"),
        pytest.param({"allowed_peer_gids": frozenset({65534})}, id="nobody-gid"),
        pytest.param({"allowed_model_spec_hashes": frozenset()}, id="empty-hashes"),
        pytest.param({"ttl_seconds": 0}, id="ttl-zero"),
    ],
)
def test_invalid_configuration_leaves_running_socket_and_lock_untouched(sock_dir, servers, override):
    path = sock_dir / "b.sock"
    servers(_make(path))
    before = _snapshot(path)

    with pytest.raises(qb.QdrantBrokerConfigurationError):
        _make(path, **override)

    assert _snapshot(path) == before
    assert not _lock_is_free(path)
    assert b'"token"' in _request_token(path)


# ---- 情境 3：崩潰後殘留 socket ----

def test_stale_socket_without_lock_holder_is_replaced_and_served(sock_dir, servers):
    path = sock_dir / "b.sock"
    stale = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    stale.bind(str(path))  # 模擬崩潰：socket 檔殘留、無人持鎖、無人 listen
    stale.close()
    (sock_dir / "b.sock.lock").write_text("")
    assert stat.S_ISSOCK(os.lstat(path).st_mode)
    with pytest.raises(ConnectionRefusedError):  # 殘留檔確實無人服務（inode 可能被檔案系統重用，不比對 inode）
        _request_token(path)

    srv = servers(_make(path))

    assert srv._bound_identity == _ident(path)
    assert b'"token"' in _request_token(path)


# ---- 情境 4：shutdown 只刪自身 inode 並釋放鎖 ----

def test_shutdown_keeps_replaced_foreign_socket_and_releases_lock(sock_dir):
    path = sock_dir / "b.sock"
    srv = _make(path)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    os.unlink(path)
    foreign = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    foreign.bind(str(path))
    foreign_id = _ident(path)
    try:
        srv.shutdown()
        thread.join(timeout=3)

        assert os.path.lexists(path)
        assert _ident(path) == foreign_id
        assert srv._lock_fd == -1
        assert _lock_is_free(path)
    finally:
        foreign.close()

    # 鎖已釋放：後繼實例可取得鎖並接管該（非自身）殘留 socket
    succ = _make(path)
    succ._server.server_close()
    succ._release_lock()


def test_shutdown_removes_own_socket_and_releases_lock(sock_dir):
    path = sock_dir / "b.sock"
    srv = _make(path)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()

    srv.shutdown()
    thread.join(timeout=3)

    assert not os.path.lexists(path)
    assert _lock_is_free(path)


# ---- 情境 5：鎖檔 symlink／類型／擁有者 ----

def test_lock_path_symlink_is_rejected_and_target_not_modified(sock_dir):
    path = sock_dir / "b.sock"
    target = sock_dir / "victim"
    target.write_text("keep")
    os.symlink(target, str(path) + ".lock")

    with pytest.raises(qb.QdrantBrokerConfigurationError) as ei:
        _make(path)

    assert str(sock_dir) not in str(ei.value)
    assert target.read_text() == "keep"
    assert not os.path.lexists(path)


def test_root_api_account_is_rejected_by_endpoint_validation(sock_dir):
    path = sock_dir / "b.sock"
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.bind(str(path))
    os.chmod(path, 0o600)
    try:
        with pytest.raises(qb.QdrantBrokerConfigurationError, match="root") as ei:
            qb.validate_trusted_broker_endpoint(str(path), os.geteuid(), api_euid=0)
        assert str(sock_dir) not in str(ei.value)
    finally:
        s.close()


def test_lock_file_that_is_not_regular_is_rejected(sock_dir):
    path = sock_dir / "b.sock"
    os.mkfifo(str(path) + ".lock", 0o600)

    with pytest.raises(qb.QdrantBrokerConfigurationError, match="鎖檔"):
        qb._acquire_instance_lock(path)


def test_lock_file_with_foreign_owner_is_rejected(sock_dir, monkeypatch):
    path = sock_dir / "b.sock"
    (sock_dir / "b.sock.lock").write_text("")
    monkeypatch.setattr(qb.os, "geteuid", lambda: os.stat(sock_dir).st_uid + 12345)

    with pytest.raises(qb.QdrantBrokerConfigurationError, match="鎖檔"):
        qb._acquire_instance_lock(path)


# ---- 情境 6：socket 目錄權限 ----

@pytest.mark.parametrize("mode", [0o770, 0o707, 0o722], ids=["group-write", "other-write", "go-write"])
def test_writable_socket_directory_is_rejected_before_touching_files(sock_dir, mode):
    path = sock_dir / "b.sock"
    stale = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    stale.bind(str(path))
    stale.close()
    stale_id = _ident(path)
    os.chmod(sock_dir, mode)

    with pytest.raises(qb.QdrantBrokerConfigurationError, match="寫入"):
        _make(path)

    assert _ident(path) == stale_id
    assert not os.path.lexists(str(path) + ".lock")
