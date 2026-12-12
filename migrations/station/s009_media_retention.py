"""media_retention"""

from alembic import op

revision = "s009"
down_revision = "s008"


def upgrade():
    op.execute("""CREATE TABLE media_receipts (
 version_id TEXT PRIMARY KEY, case_id TEXT NOT NULL UNIQUE,
 state TEXT NOT NULL CHECK(state IN ('pending','error','confirmed')), detail TEXT, updated_at TEXT NOT NULL
)""")


def downgrade():
    if op.get_bind().exec_driver_sql("SELECT 1 FROM media_receipts LIMIT 1").scalar():
        raise RuntimeError("The previous schema cannot enforce a media erasure")
    op.drop_table("media_receipts")
