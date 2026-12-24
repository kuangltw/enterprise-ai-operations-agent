"""Agent 執行失敗的固定錯誤碼；對外訊息由 API 依代碼產生，不含內部細節。"""


class RunFailed(Exception):
    """此次執行無法完成。`warehouse` 只填使用者已授權的倉庫，供提示哪個倉庫有問題。"""

    def __init__(self, code: str, warehouse: str | None = None) -> None:
        super().__init__(code)
        self.code = code
        self.warehouse = warehouse


class RunCancelled(Exception):
    """使用者已要求取消。"""


class LeaseLost(Exception):
    """租約已失效；此 Worker 不得再寫入這次執行。"""
