"""新增模型登錄與租戶集合強制綁定、不可變完整 Manifest 持久化與多世代建置對帳。"""
from pathlib import Path
from alembic import context, op

revision = "0021_vector_manifest_persistence"
down_revision = "0020_vector_processing"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if context.is_offline_mode():
        raise RuntimeError("offline_mode is disabled for 0021_vector_manifest_persistence")
    sql = Path(__file__).with_suffix(".sql").read_text(encoding="utf-8").replace("\r\n", "\n")
    op.get_bind().connection.driver_connection.execute(sql)


def downgrade() -> None:
    op.execute("DO $$ BEGIN RAISE EXCEPTION '向量模型綁定與完整清單持久化禁止降版'; END $$")
