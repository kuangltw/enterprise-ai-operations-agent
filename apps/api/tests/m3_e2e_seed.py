"""只供 M3 隔離 E2E：在既有合成帳號上登錄倉庫並授權。"""

import os

from sqlalchemy import text

from src.db import engine


def main() -> None:
    tenant_a, tenant_b = os.environ["E2E_TENANT_A_ID"], os.environ["E2E_TENANT_B_ID"]
    primary, other = os.environ["E2E_PRIMARY_USER_ID"], os.environ["E2E_OTHER_USER_ID"]
    with engine.begin() as db:
        # 主要帳號可查 WH-001、WH-002；WH-900 屬於另一個租戶，且主要帳號沒有授權。
        for tenant, user, code in ((tenant_a, primary, "WH-001"), (tenant_a, primary, "WH-002"), (tenant_b, other, "WH-900")):
            db.execute(text("INSERT INTO tenant_warehouses VALUES (:t, :c)"), {"t": tenant, "c": code})
            db.execute(text("INSERT INTO membership_warehouse_scopes VALUES (:t, :u, :c)"), {"t": tenant, "u": user, "c": code})


if __name__ == "__main__":
    main()
