"""回答語言檢查：規格要求一律以正體中文回答，與提問語言無關。"""

import re

_IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]*")


def _is_han(char: str) -> bool:
    return "\u4e00" <= char <= "\u9fff" or "\u3400" <= char <= "\u4dbf"


def _is_simplified_only(char: str) -> bool:
    """GB2312 有、Big5 沒有的字視為簡體專用字。

    兩種編碼都有的字（例如「后」「里」）在正體中文也合法，因此不列入判斷。
    """
    try:
        char.encode("gb2312")
    except UnicodeEncodeError:
        return False
    try:
        char.encode("big5")
        return False
    except UnicodeEncodeError:
        return True


def is_traditional_chinese(text: str) -> bool:
    """漢字占漢字與外文字詞的一半以上，且不含簡體專用字時為真。

    代碼與縮寫（含數字或全大寫，如 `SKU-10001`、`MOQ`）不算外文字詞；只有代碼或數字的答案視為符合。
    """
    han = [char for char in text if _is_han(char)]
    if any(_is_simplified_only(char) for char in han):
        return False
    words = [token for token in _IDENTIFIER.findall(text)
             if len(token) > 1 and not any(c.isdigit() for c in token) and token != token.upper()]
    others = sum(1 for char in text if char.isalpha() and not char.isascii() and not _is_han(char))
    foreign = len(words) + others
    return foreign == 0 or len(han) >= foreign
