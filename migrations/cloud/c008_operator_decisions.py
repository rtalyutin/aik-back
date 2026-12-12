"""operator_decisions"""

from alembic import op

revision = "c008"
down_revision = "c007"


def upgrade():
    op.execute("""CREATE TABLE event_decisions (
 resolution_key TEXT PRIMARY KEY, station_id TEXT NOT NULL REFERENCES stations, conflict_id TEXT NOT NULL REFERENCES conflicts,
 operator TEXT NOT NULL, recorded_at TEXT NOT NULL, fingerprint TEXT NOT NULL, result TEXT NOT NULL
)""")


def downgrade():
    op.drop_table("event_decisions")
