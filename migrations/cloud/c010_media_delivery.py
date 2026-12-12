"""media_delivery"""

from alembic import op

revision = "c010"
down_revision = "c009"


def upgrade():
    op.execute("""CREATE TABLE direct_supplies (
 version_id TEXT PRIMARY KEY REFERENCES versions, source_id TEXT NOT NULL UNIQUE REFERENCES sources, trusted_index_sha256 TEXT NOT NULL,
 received_by TEXT NOT NULL REFERENCES staff, received_at TEXT NOT NULL
)""")
    op.execute("""CREATE TABLE asset_tickets (
 token_hash TEXT PRIMARY KEY, station_id TEXT NOT NULL REFERENCES stations, room_id TEXT NOT NULL REFERENCES rooms,
 version_id TEXT NOT NULL REFERENCES versions, manifest_rev TEXT NOT NULL, file_id TEXT NOT NULL,
 assignment_rev INTEGER NOT NULL, expires_at TEXT NOT NULL
)""")
    op.execute("""CREATE INDEX ticket_expiry ON asset_tickets(expires_at)""")


def downgrade():
    op.drop_table("asset_tickets")
    op.drop_table("direct_supplies")
