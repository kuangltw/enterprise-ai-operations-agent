"""受信任的 Linux 下載子程序。私有通道放行前不接收憑證或發出 GET。"""

import ctypes
import json
import os
import signal
import socket
import sys
import time


MAX_ACTIVATION_BYTES = 4096
_CONFIG_KEYS = {"endpoint", "bucket", "access_key", "secret_key", "region", "secure", "key"}


def _arm_parent_death(expected_parent: int, *, prctl=None) -> bool:
    """防護父程序死亡；不涵蓋 Python 啟動卡住或設定前建立執行緒退出。"""
    if expected_parent <= 1 or os.getppid() != expected_parent:
        return False
    if prctl is None:
        prctl = ctypes.CDLL(None, use_errno=True).prctl
    return prctl(1, signal.SIGKILL, 0, 0, 0) == 0 and os.getppid() == expected_parent


def _unique_fields(pairs):
    """拒絕重複 JSON 欄位，避免同一授權訊息存在不同解讀。"""
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate activation field")
        result[key] = value
    return result


def _activate(channel, challenge: str, deadline: float):
    """在剩餘期限內交換就緒識別及驗證單次放行訊息；無效時回傳 None。"""
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return None
    channel.settimeout(remaining)
    channel.sendall(challenge.encode("ascii"))
    frame = channel.recv(MAX_ACTIVATION_BYTES + 1)
    if not 0 < len(frame) <= MAX_ACTIVATION_BYTES or time.monotonic() >= deadline:
        return None
    try:
        activation = json.loads(frame, object_pairs_hook=_unique_fields)
    except (ValueError, RecursionError):
        return None
    if (
        type(activation) is not dict
        or set(activation) != _CONFIG_KEYS | {"challenge"}
        or activation.pop("challenge") != challenge
        or type(activation["secure"]) is not bool
        or any(type(activation[key]) is not str or not activation[key] for key in _CONFIG_KEYS - {"secure"})
    ):
        return None
    return activation


def _download(config, max_bytes: int, deadline: float) -> int:
    """下載指定物件並限制輸出；非零退出時父程序不得採用部分結果。"""
    from minio import Minio
    from urllib3 import PoolManager, Timeout

    key = config.pop("key")
    bucket = config.pop("bucket")
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return 1
    http = PoolManager(timeout=Timeout(connect=min(5, remaining), read=min(5, remaining)), retries=False)
    client = Minio(http_client=http, **config)
    if time.monotonic() >= deadline:
        return 1
    response = client.get_object(bucket, key)
    total = 0
    try:
        while time.monotonic() < deadline:
            block = response.read(min(65536, max_bytes + 1 - total))
            if not block:
                sys.stdout.buffer.flush()
                return 0
            total += len(block)
            if total > max_bytes:
                return 1
            sys.stdout.buffer.write(block)
        return 1
    finally:
        try:
            response.close()
        finally:
            response.release_conn()


def main() -> int:
    """子程序入口；任何初始化或下載例外均轉為非零退出，不輸出詳細例外。"""
    try:
        fd, challenge, hard_deadline, max_bytes, dependency_root, parent_pid = sys.argv[1:]
        if not _arm_parent_death(int(parent_pid)):
            return 1
        deadline = float(hard_deadline)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return 1
        signal.signal(signal.SIGALRM, signal.SIG_DFL)
        signal.setitimer(signal.ITIMER_REAL, remaining)
        with socket.socket(fileno=int(fd)) as channel:
            config = _activate(channel, challenge, deadline)
        if config is None:
            return 1
        # 路徑由受信任父程序解析現有已安裝套件；忽略 PYTHONPATH 與使用者 site。
        # 同一安裝目錄優先，避免把其 Python 套件與系統的原生擴充混用。
        sys.path.insert(0, dependency_root)
        return _download(config, int(max_bytes), deadline)
    except Exception:
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
