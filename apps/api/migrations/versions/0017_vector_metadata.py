"""建立僅供未來整合使用的靜態向量中繼資料。"""
from pathlib import Path
from alembic import context, op

revision = "0017_vector_metadata"
down_revision = "0016_index_cancel_lease"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if context.is_offline_mode():
        raise RuntimeError("offline_mode is disabled for 0017_vector_metadata; run online transactional alembic upgrade")
    sql = Path(__file__).with_suffix(".sql").read_text(encoding="utf-8").replace("\r\n", "\n")
    op.get_bind().connection.driver_connection.execute(sql)


def downgrade() -> None:
    op.execute("DO $$ BEGIN RAISE EXCEPTION '向量中繼資料禁止降版'; END $$")
