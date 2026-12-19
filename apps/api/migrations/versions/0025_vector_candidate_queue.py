"""W5-0025：以待登錄佇列驅動 vector_index.list_initial_candidates，成本不再隨已登錄的 completed 存量成長。"""

from pathlib import Path

from alembic import context, op

revision = "0025_vector_candidate_queue"
down_revision = "0024_vector_initial_candidates"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if context.is_offline_mode():
        raise RuntimeError("offline_mode is disabled for 0025_vector_candidate_queue")
    sql = Path(__file__).with_suffix(".sql").read_text(encoding="utf-8").replace("\r\n", "\n")
    op.get_bind().connection.driver_connection.execute(sql)


def downgrade() -> None:
    op.execute("DO $$ BEGIN RAISE EXCEPTION 'W5-0025 待登錄佇列結構禁止降版'; END $$")
