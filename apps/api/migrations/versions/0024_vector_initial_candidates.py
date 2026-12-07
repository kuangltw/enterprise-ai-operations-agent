"""新增 M2-05 向量初始候選查詢函式 vector_index.list_initial_candidates 與 3 個候選查詢索引。"""

from pathlib import Path

from alembic import context, op

revision = "0024_vector_initial_candidates"
down_revision = "0023_m2_04_hybrid_and_search"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if context.is_offline_mode():
        raise RuntimeError("offline_mode is disabled for 0024_vector_initial_candidates")
    sql = Path(__file__).with_suffix(".sql").read_text(encoding="utf-8").replace("\r\n", "\n")
    op.get_bind().connection.driver_connection.execute(sql)


def downgrade() -> None:
    op.execute("DO $$ BEGIN RAISE EXCEPTION 'M2-05 向量初始候選查詢結構禁止降版'; END $$")
