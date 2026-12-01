"""新增向量處理階段許可、受控區塊讀取、持久執行封鎖、清單與 Qdrant 對帳及候選 Head 機制。"""
from pathlib import Path
from alembic import context, op

revision = "0020_vector_processing"
down_revision = "0019_vector_worker_claim"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if context.is_offline_mode():
        raise RuntimeError("offline_mode is disabled for 0020_vector_processing")
    sql = Path(__file__).with_suffix(".sql").read_text(encoding="utf-8").replace("\r\n", "\n")
    op.get_bind().connection.driver_connection.execute(sql)


def downgrade() -> None:
    op.execute("DO $$ BEGIN RAISE EXCEPTION '向量處理與對帳授權禁止降版'; END $$")