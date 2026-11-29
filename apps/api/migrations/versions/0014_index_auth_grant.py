"""建立不可變索引入隊授權（index_auth_grant.accepted）與受控 upload_recovery.finish。"""

from pathlib import Path

from alembic import context, op


revision = "0014_index_auth_grant"
down_revision = "0013_index_auth_epoch"
branch_labels = None
depends_on = None


def upgrade() -> None:
    sql = Path(__file__).with_suffix(".sql").read_text(encoding="utf-8").replace("\r\n", "\n")
    if context.is_offline_mode():
        op.execute(sql)
    else:
        op.get_bind().connection.driver_connection.execute(sql)


def downgrade() -> None:
    op.execute("DO $$ BEGIN RAISE EXCEPTION '不可變索引入隊授權禁止降版'; END $$")
