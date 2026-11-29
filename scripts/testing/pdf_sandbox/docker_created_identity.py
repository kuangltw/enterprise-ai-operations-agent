"""比對原生 Docker CLI inspect 的合成容器身分，不核可執行設定。"""

from dataclasses import dataclass, field
import json
import math
import re


class InspectIdentityError(ValueError):
    """容器身分未確認。訊息與例外鏈不含原始觀察。"""


@dataclass(frozen=True)
class CreatedIdentity:
    """僅供觀察的完整身分，不能用來啟動或清理。"""

    container_id: str
    name: str
    image_id: str
    start_authorized: bool = field(default=False, init=False)
    remove_authorized: bool = field(default=False, init=False)


def _invalid():
    raise InspectIdentityError("container identity unconfirmed")


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            _invalid()
        result[key] = value
    return result


def _finite_number(raw):
    value = float(raw)
    if not math.isfinite(value):
        _invalid()
    return value


def _invalid_constant(_):
    _invalid()


def _bounded_integer(raw):
    if len(raw) > 32:
        _invalid()
    return int(raw)


def _check_shape(data):
    pending = [(data, 0)]
    remaining = 4096
    while pending:
        value, level = pending.pop()
        remaining -= 1
        if remaining < 0 or level > 16:
            _invalid()
        if type(value) is dict:
            if len(value) > 128 or any(len(key) > 256 for key in value):
                _invalid()
            pending.extend((child, level + 1) for child in value.values())
        elif type(value) is list:
            if len(value) > 128:
                _invalid()
            pending.extend((child, level + 1) for child in value)
        elif type(value) is str and len(value) > 4096:
            _invalid()


def check_created_identity(raw: bytes, *, container_id: str, name: str, image_id: str) -> CreatedIdentity:
    """核對單一 CLI 陣列元素的完整 ID、固定合成名稱、映像與 created 狀態。

    預期值需來自可信呼叫端。此純函式不證明來源 daemon、容器隔離設定、
    建立請求是否終結或過往狀態，也不回傳原生設定、環境變數或路徑。
    """
    for value, pattern in (
        (container_id, r"[a-f0-9]{64}"),
        (name, r"m2-canary-[a-f0-9]{32}"),
        (image_id, r"sha256:[a-f0-9]{64}"),
    ):
        if type(value) is not str or re.fullmatch(pattern, value) is None:
            _invalid()
    if type(raw) is not bytes or not 0 < len(raw) <= 65536:
        _invalid()
    try:
        records = json.loads(
            raw.decode("utf-8"), object_pairs_hook=_unique_object,
            parse_float=_finite_number, parse_int=_bounded_integer, parse_constant=_invalid_constant,
        )
    except (ValueError, RecursionError):
        records = None
    if type(records) is not list or len(records) != 1 or type(records[0]) is not dict:
        _invalid()
    _check_shape(records)
    record = records[0]
    if (
        record.get("Id") != container_id
        or record.get("Name") != "/" + name
        or record.get("Image") != image_id
    ):
        _invalid()
    state = record.get("State")
    if type(state) is not dict or state.get("Status") != "created":
        _invalid()
    for key in ("Running", "Paused", "Restarting", "Dead", "OOMKilled"):
        if state.get(key) is not False:
            _invalid()
    for key in ("Pid", "ExitCode"):
        if type(state.get(key)) is not int or state[key] != 0:
            _invalid()
    return CreatedIdentity(container_id, name, image_id)
