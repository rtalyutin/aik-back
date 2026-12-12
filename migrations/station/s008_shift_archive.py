"""shift_archive"""

from alembic import op

revision = "s008"
down_revision = "s007"


def upgrade():
    op.execute("""CREATE TABLE archive_receipts (
 shift_id TEXT PRIMARY KEY REFERENCES shifts, archive_id TEXT NOT NULL UNIQUE, last_seq INTEGER NOT NULL,
 applied_at TEXT NOT NULL, event_count INTEGER NOT NULL, event_chain TEXT NOT NULL
)""")


def downgrade():
    if op.get_bind().exec_driver_sql("SELECT 1 FROM archive_receipts LIMIT 1").scalar():
        raise RuntimeError("The previous schema cannot read archived shifts")
    op.drop_table("archive_receipts")
