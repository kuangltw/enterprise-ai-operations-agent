"""M3：Agent 執行紀錄、PostgreSQL 工作佇列與受控函式（schema agent_ops）。"""

from pathlib import Path

from alembic import context, op

revision = "0026_agent_runs"
down_revision = "0025_vector_candidate_queue"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if context.is_offline_mode():
        raise RuntimeError("offline_mode is disabled for 0026_agent_runs")
    sql = Path(__file__).with_suffix(".sql").read_text(encoding="utf-8").replace("\r\n", "\n")
    op.get_bind().connection.driver_connection.execute(sql)


def downgrade() -> None:
    op.execute("DO $$ BEGIN RAISE EXCEPTION 'M3 Agent 執行紀錄禁止降版'; END $$")
