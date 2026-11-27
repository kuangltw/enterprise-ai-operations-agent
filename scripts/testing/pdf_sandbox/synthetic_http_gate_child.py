"""僅供 Linux 合成測試的單次 HTTP gate；不得接入正式 Worker。

本程序只接收合成識別與繼承的本機 socket，啟用前不知道測試服務的 port。
它不證明父程序持久存續、程序樹清理、真實 MinIO 隔離或正式啟動授權。
"""

import array
import json
import math
import os
import re
import select
import socket
import sys
import time


_MAX_FRAME = 1024
_MAX_LIFETIME = 60.0
_READY = b"SYNTHETIC_READY_V1"
_ID = re.compile(r"[0-9a-f]{32}\Z")
_REQUEST = b"GET /synthetic-object HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n"


def _parse_arguments(argv):
    """只接受固定參數形狀；錯誤不包含外部輸入。"""
    if len(argv) != 8 or argv[::2] != ["--fd", "--intent", "--challenge", "--deadline"]:
        raise ValueError
    fd_text, intent, challenge, deadline_text = argv[1::2]
    if not fd_text.isascii() or not fd_text.isdecimal() or len(fd_text) > 9:
        raise ValueError
    fd = int(fd_text)
    if fd <= 2 or not _ID.fullmatch(intent) or not _ID.fullmatch(challenge):
        raise ValueError
    deadline = float(deadline_text)
    now = time.monotonic()
    if not math.isfinite(deadline) or deadline < 0 or deadline - now > _MAX_LIFETIME:
        raise ValueError
    return fd, intent, challenge, deadline


def _remaining(deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError
    return remaining


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError
        result[key] = value
    return result


def _receive_activation(gate, intent, challenge, deadline):
    """收取一個完整封包；任何不確定性均在建立網路 socket 前拒絕。"""
    if gate.family != socket.AF_UNIX or gate.getsockopt(socket.SOL_SOCKET, socket.SO_TYPE) != socket.SOCK_SEQPACKET:
        raise ValueError
    gate.setblocking(False)
    # 合成測試可達性標記；不構成身分驗證或真實資料啟動授權。
    _, writable, _ = select.select([], [gate], [], _remaining(deadline))
    if not writable:
        raise TimeoutError
    if gate.send(_READY) != len(_READY):
        raise ValueError
    ready, _, _ = select.select([gate], [], [], _remaining(deadline))
    if not ready:
        raise TimeoutError
    payload, ancillary, flags, _ = gate.recvmsg(_MAX_FRAME, socket.CMSG_SPACE(64))
    # SCM_RIGHTS 在 recvmsg 返回時已建立新 fd；拒絕前仍須釋放已收到的完整 fd。
    for level, kind, data in ancillary:
        if level == socket.SOL_SOCKET and kind == socket.SCM_RIGHTS:
            descriptors = array.array("i")
            descriptors.frombytes(data[: len(data) - len(data) % descriptors.itemsize])
            for descriptor in descriptors:
                try:
                    os.close(descriptor)
                except OSError:
                    pass
    if (not payload or ancillary or flags & (socket.MSG_TRUNC | socket.MSG_CTRUNC)
            or len(payload) > _MAX_FRAME):
        raise ValueError
    _remaining(deadline)
    message = json.loads(payload.decode("utf-8"), object_pairs_hook=_unique_object)
    if type(message) is not dict or type(message.get("version")) is not int or message["version"] != 1:
        raise ValueError
    if message.get("intent") != intent or message.get("challenge") != challenge:
        raise ValueError
    if message.get("op") == "cancel" and set(message) == {"version", "op", "intent", "challenge"}:
        return None
    if (message.get("op") != "activate"
            or set(message) != {"version", "op", "intent", "challenge", "port"}
            or type(message["port"]) is not int or not 1 <= message["port"] <= 65535):
        raise ValueError
    return message["port"]


def _send_synthetic_get(port, deadline):
    """限一個 IPv4 loopback 固定請求，不讀回應、不重試或追蹤轉址。"""
    _remaining(deadline)
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as connection:
        connection.settimeout(_remaining(deadline))
        connection.connect(("127.0.0.1", port))
        connection.settimeout(_remaining(deadline))
        connection.sendall(_REQUEST)


def main(argv=None):
    """只回傳固定狀態碼，拒絕時不輸出封包、錯誤或外部資料。"""
    try:
        fd, intent, challenge, deadline = _parse_arguments(sys.argv[1:] if argv is None else argv)
        with socket.socket(fileno=fd) as gate:
            port = _receive_activation(gate, intent, challenge, deadline)
        if port is None:
            return 1
        _send_synthetic_get(port, deadline)
        return 0
    except (Exception, KeyboardInterrupt):
        return 1


if __name__ == "__main__":
    sys.exit(main())
