"""建立授權世代（auth_epoch）欄位、不可變歷史表與觸發器。"""

from pathlib import Path

from alembic import context, op


revision = "0013_index_auth_epoch"
down_revision = "0012_upload_recovery"
branch_labels = None
depends_on = None


def upgrade() -> None:
    sql = Path(__file__).with_suffix(".sql").read_text(encoding="utf-8").replace("\r\n", "\n")
    if context.is_offline_mode():
        op.execute(sql)
    else:
        op.get_bind().connection.driver_connection.execute(sql)


def downgrade() -> None:
    op.execute("DO $$ BEGIN RAISE EXCEPTION '授權世代與不可變歷史禁止降版'; END $$")
