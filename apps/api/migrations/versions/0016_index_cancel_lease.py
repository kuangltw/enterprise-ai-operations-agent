"""以完整租約身分限制索引工作自動取消。"""

from pathlib import Path

from alembic import context, op

revision = "0016_index_cancel_lease"
down_revision = "0015_index_auth_consume"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if context.is_offline_mode():
        raise RuntimeError(
            "offline_mode is disabled for 0016_index_cancel_lease; run online transactional alembic upgrade"
        )
    sql = Path(__file__).with_suffix(".sql").read_text(encoding="utf-8").replace("\r\n", "\n")
    op.get_bind().connection.driver_connection.execute(sql)


def downgrade() -> None:
    op.execute("DO $$ BEGIN RAISE EXCEPTION '索引租約取消隔離禁止降版'; END $$")
