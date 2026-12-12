"""staff_inactivity"""

from alembic import op

revision = "c014"
down_revision = "c013"


def upgrade():
    op.execute("""CREATE TABLE session_activity (
 token_hash TEXT PRIMARY KEY REFERENCES sessions ON DELETE CASCADE,
 idle_until TEXT NOT NULL, updated_at TEXT NOT NULL
)""")
    op.execute("""CREATE INDEX session_activity_deadline ON session_activity(idle_until)""")


def downgrade():
    op.drop_table("session_activity")
