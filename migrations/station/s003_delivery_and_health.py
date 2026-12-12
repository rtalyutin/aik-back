"""delivery_and_health"""

from alembic import op

revision = "s003"
down_revision = "s002"


def upgrade():
    op.execute("""CREATE TABLE installations (
 id TEXT PRIMARY KEY, version_id TEXT NOT NULL REFERENCES packages, manifest_rev TEXT NOT NULL, verified_at TEXT NOT NULL,
 location TEXT NOT NULL, UNIQUE(version_id,manifest_rev)
)""")
    op.execute(
        """CREATE TABLE diagnostics (id TEXT PRIMARY KEY, at_utc TEXT NOT NULL, kind TEXT NOT NULL, detail TEXT NOT NULL)"""
    )
    op.execute("""CREATE TABLE checks (singleton INTEGER PRIMARY KEY CHECK(singleton=1), actor TEXT NOT NULL, checked_at TEXT NOT NULL,
 hall INTEGER NOT NULL, preview INTEGER NOT NULL, screen INTEGER NOT NULL)""")


def downgrade():
    op.drop_table("checks")
    op.drop_table("diagnostics")
    op.drop_table("installations")
