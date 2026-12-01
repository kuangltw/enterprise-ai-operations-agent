"""新增受控向量索引接受，尚不提供工作領取。"""
from pathlib import Path
from alembic import context, op

revision = "0018_vector_admission"
down_revision = "0017_vector_metadata"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if context.is_offline_mode():
        raise RuntimeError("offline_mode is disabled for 0018_vector_admission")
    sql = Path(__file__).with_suffix(".sql").read_text(encoding="utf-8").replace("\r\n", "\n")
    op.get_bind().connection.driver_connection.execute(sql)


def downgrade() -> None:
    op.execute("DO $$ BEGIN RAISE EXCEPTION '向量接受授權禁止降版'; END $$")
