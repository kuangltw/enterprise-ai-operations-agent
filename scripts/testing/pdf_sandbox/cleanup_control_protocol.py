"""純資料的合成窗口控制協定；PID 僅為觀察提示，不建立信號或隔離證據。

沒有讀取 fd、時鐘或程序的 adapter；呼叫端必須提供可信單調時間。
feed 不發布中間結果，只有完整且未逾時的 finish 才回傳有限觀察資料。
"""

from dataclasses import dataclass
import math


class ControlProtocolError(ValueError):
    """只攜帶固定錯誤訊息，不保存控制資料或例外原文。"""


@dataclass(frozen=True)
class ControlObservation:
    """完整格式的觀察提示；不證明該 PID 的身分、授權或存活狀態。"""

    pid_hint: int
    stage: str


def _valid_time(value):
    if type(value) not in (int, float):
        return False
    try:
        return math.isfinite(value) and value >= 0
    except OverflowError:
        return False


class ControlMarkers:
    """單次使用的有界增量解析器，拒絕或完成後不可重播。

    deadline 與每次 now 必須使用同一可信單調時鐘；now 等於期限即拒絕。
    不接受任意文字、解碼容錯、空白或前導零；任何錯誤永久封閉本實例。
    """

    def __init__(self, stage, deadline):
        if (type(stage) is not str or stage not in ("startup", "ready", "parsing", "output")
                or not _valid_time(deadline) or deadline <= 0):
            raise ControlProtocolError("invalid control protocol")
        self._stage = stage
        self._deadline = deadline
        self._last_now = None
        self._state = "active"
        self._phase = 0
        self._line = bytearray()
        self._total = 0
        self._pid_hint = None

    def _reject(self):
        self._state = "rejected"
        self._line.clear()
        self._pid_hint = None
        raise ControlProtocolError("invalid control protocol") from None

    def _check_time(self, now):
        if (self._state != "active" or not _valid_time(now) or now >= self._deadline
                or (self._last_now is not None and now < self._last_now)):
            self._reject()
        self._last_now = now

    def feed(self, data, *, now):
        """接收 bytes 分段；單行至多 128、總計至多 256 bytes，不回傳 PID。

        先驗證時間與長度才複製。第二行後任何額外 byte 都立即拒絕；
        空分段仍受期限及不可倒退時鐘約束。
        """
        self._check_time(now)
        if type(data) is not bytes or len(data) > 256 - self._total:
            self._reject()
        self._total += len(data)
        for byte in data:
            if self._phase == 2:
                self._reject()
            if byte == 10:
                line = bytes(self._line)
                self._line.clear()
                if self._phase == 0:
                    digits = line[6:] if line.startswith(b"spawn:") else b""
                    if not digits or not digits.isdigit() or digits.startswith(b"0"):
                        self._reject()
                    pid = int(digits)
                    if pid > 2147483647:
                        self._reject()
                    self._pid_hint = pid
                elif line != b"stage:" + self._stage.encode("ascii"):
                    self._reject()
                self._phase += 1
            else:
                if byte > 127 or len(self._line) >= 128:
                    self._reject()
                self._line.append(byte)

    def finish(self, *, now):
        """確認完整兩行及期限，回傳不可變提示；不完整 EOF 永久拒絕。"""
        self._check_time(now)
        if self._phase != 2 or self._line:
            self._reject()
        self._state = "finished"
        return ControlObservation(pid_hint=self._pid_hint, stage=self._stage)
