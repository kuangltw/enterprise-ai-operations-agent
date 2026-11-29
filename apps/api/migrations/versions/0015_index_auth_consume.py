"""建立雙角色索引消費（agent_index_broker / agent_index_writer）、階段許可與無原文寫回契約。"""

from pathlib import Path

from alembic import context, op


revision = "0015_index_auth_consume"
down_revision = "0014_index_auth_grant"
branch_labels = None
depends_on = None


def upgrade() -> None:
    sql = Path(__file__).with_suffix(".sql").read_text(encoding="utf-8").replace("\r\n", "\n")
    if context.is_offline_mode():
        op.execute(sql)
    else:
        op.get_bind().connection.driver_connection.execute(sql)


def downgrade() -> None:
    op.execute("DO $$ BEGIN RAISE EXCEPTION '索引消費、階段許可與區塊表禁止降版'; END $$")
