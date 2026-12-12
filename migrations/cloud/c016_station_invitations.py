"""station_invitations"""

from alembic import op

revision = "c016"
down_revision = "c015"


def upgrade():
    op.execute("""CREATE TABLE station_invitations (
 id TEXT PRIMARY KEY, room_id TEXT NOT NULL REFERENCES rooms, station_id TEXT NOT NULL,
 key_hash TEXT NOT NULL, previous_station_id TEXT REFERENCES stations,
 release_hash TEXT, reason TEXT NOT NULL, boundary_evidence TEXT,
 created_by TEXT NOT NULL REFERENCES staff, created_at TEXT NOT NULL, expires_at TEXT NOT NULL,
 state TEXT NOT NULL CHECK(state IN ('pending','consumed','revoked','expired')),
 revision INTEGER NOT NULL DEFAULT 1, resolved_at TEXT
)""")
    op.execute(
        """CREATE UNIQUE INDEX station_invitation_room ON station_invitations(room_id) WHERE state='pending'"""
    )
    op.execute(
        """CREATE INDEX station_invitation_device ON station_invitations(station_id,room_id,key_hash)"""
    )


def downgrade():
    op.drop_table("station_invitations")
