"""local_logout"""

from alembic import op

revision = "s010"
down_revision = "s009"


def upgrade():
    op.execute("""CREATE TABLE local_revocations (
 token_hash TEXT PRIMARY KEY, logged_out_at TEXT NOT NULL, sent_at TEXT
)""")


def downgrade():
    op.drop_table("local_revocations")
