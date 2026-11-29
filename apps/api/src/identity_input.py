"""初始建帳與管理 API 共用的身分輸入規則。"""

import re


def normalize_email(email: str) -> str:
    """去除外部空白並轉小寫，檢查格式及長度；不代表信箱已驗證。"""
    normalized = email.strip().lower()
    if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", normalized) or len(normalized) > 255:
        raise ValueError("Email 格式不符規定")
    return normalized


def validate_new_password(password: str) -> None:
    """限制新密碼的字元下限與 UTF-8 位元組上限；不符時拋出 `ValueError`。"""
    if len(password) < 12 or len(password.encode("utf-8")) > 1024:
        raise ValueError("密碼長度不符規定")
