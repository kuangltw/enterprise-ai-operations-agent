"""W5-0028：候選查詢改為沿待登錄佇列逐筆驗權，取滿即停（只替換函式本體）。"""

from pathlib import Path

from alembic import context, op

revision = "0028_vector_candidate_queue_scan"
down_revision = "0027_agent_worker_privilege"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if context.is_offline_mode():
        raise RuntimeError("offline_mode is disabled for 0028_vector_candidate_queue_scan")
    sql = Path(__file__).with_suffix(".sql").read_text(encoding="utf-8").replace("\r\n", "\n")
    op.get_bind().connection.driver_connection.execute(sql)


def downgrade() -> None:
    op.execute("DO $$ BEGIN RAISE EXCEPTION 'W5-0028 候選查詢改寫禁止降版'; END $$")
