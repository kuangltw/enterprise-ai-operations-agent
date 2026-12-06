"""新增 M2-04 新版文件預約、精準目標版本換鍵恢復、固定發布關聯與受控查詢授權介面。"""

from pathlib import Path

from alembic import context, op

revision = "0022_document_publication"
down_revision = "0021_vector_manifest_persistence"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if context.is_offline_mode():
        raise RuntimeError("offline_mode is disabled for 0022_m2_04_publication_and_versions")
    sql = Path(__file__).with_suffix(".sql").read_text(encoding="utf-8").replace("\r\n", "\n")
    op.get_bind().connection.driver_connection.execute(sql)


def downgrade() -> None:
    op.execute("DO $$ BEGIN RAISE EXCEPTION 'M2-04 版本與發布授權結構禁止降版'; END $$")
