"""新增單租戶向量 Worker 領用、租約、重試與取消機制。"""
from pathlib import Path
from alembic import context, op

revision = "0019_vector_worker_claim"
down_revision = "0018_vector_admission"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if context.is_offline_mode():
        raise RuntimeError("offline_mode is disabled for 0019_vector_worker_claim")
    sql = Path(__file__).with_suffix(".sql").read_text(encoding="utf-8").replace("\r\n", "\n")
    op.get_bind().connection.driver_connection.execute(sql)


def downgrade() -> None:
    op.execute("DO $$ BEGIN RAISE EXCEPTION '向量 Worker 領用授權禁止降版'; END $$")
