"""建立綁定世代的上傳嘗試與受控換鍵入口。"""

from pathlib import Path

from alembic import op


revision = "0012_upload_recovery"
down_revision = "0011_document_key_registry"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # 整份 SQL 與 Alembic revision 同交易提交。部署前須停用舊上傳入口。
    op.execute(Path(__file__).with_suffix(".sql").read_text(encoding="utf-8"))


def downgrade() -> None:
    op.execute("DO $$ BEGIN RAISE EXCEPTION '上傳嘗試與永久墓碑禁止降版'; END $$")
