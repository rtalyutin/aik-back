"""preview_readiness"""

from alembic import op

revision = "s004"
down_revision = "s003"


def upgrade():
    op.execute("""CREATE TABLE readiness (version_id TEXT NOT NULL REFERENCES packages, manifest_rev TEXT NOT NULL,
 first_ready_at TEXT NOT NULL, PRIMARY KEY(version_id,manifest_rev))""")


def downgrade():
    op.drop_table("readiness")
