"""console_readiness"""

from alembic import op

revision = "c009"
down_revision = "c008"


def upgrade():
    op.execute("""CREATE TABLE console_readiness (
 station_id TEXT NOT NULL REFERENCES stations, version_id TEXT NOT NULL REFERENCES versions, manifest_rev TEXT NOT NULL,
 probe_id TEXT NOT NULL, observed_at TEXT NOT NULL, offset_ms INTEGER NOT NULL, bound_ms INTEGER NOT NULL, discontinuous INTEGER NOT NULL,
 PRIMARY KEY(station_id,version_id,manifest_rev), UNIQUE(station_id,probe_id)
)""")
    op.execute(
        """CREATE INDEX console_first_sample ON console_readiness(version_id,manifest_rev,observed_at)"""
    )


def downgrade():
    op.drop_table("console_readiness")
