"""M3：Agent Worker 不再需要 agent_runtime，知識檢索改用綁定執行租約的函式。"""

from pathlib import Path

from alembic import context, op

revision = "0027_agent_worker_privilege"
down_revision = "0026_agent_runs"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if context.is_offline_mode():
        raise RuntimeError("offline_mode is disabled for 0027_agent_worker_privilege")
    sql = Path(__file__).with_suffix(".sql").read_text(encoding="utf-8").replace("\r\n", "\n")
    op.get_bind().connection.driver_connection.execute(sql)


def downgrade() -> None:
    op.execute("DO $$ BEGIN RAISE EXCEPTION 'M3 Agent Worker 權限縮小禁止降版'; END $$")
