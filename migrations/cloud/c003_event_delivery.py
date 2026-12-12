"""event_delivery"""

from alembic import op

revision = "c003"
down_revision = "c002"


def upgrade():
    op.execute("""CREATE TABLE inbox (
 station_id TEXT NOT NULL REFERENCES stations, seq BIGINT NOT NULL CHECK(seq>0), event_id TEXT NOT NULL,
 room_id TEXT NOT NULL REFERENCES rooms, shift_id TEXT NOT NULL, kind TEXT NOT NULL,
 entity_id TEXT NOT NULL, payload TEXT NOT NULL, received_at TEXT NOT NULL, applied INTEGER NOT NULL DEFAULT 0,
 PRIMARY KEY(station_id,seq), UNIQUE(station_id,event_id)
)""")
    op.execute("""CREATE INDEX inbox_shift ON inbox(room_id,shift_id,applied,seq)""")
    op.execute("""CREATE TABLE conflicts (
 id TEXT PRIMARY KEY, station_id TEXT NOT NULL REFERENCES stations, seq BIGINT NOT NULL, state TEXT NOT NULL,
 alternative TEXT NOT NULL, created_at TEXT NOT NULL, resolution TEXT, resolved_at TEXT, UNIQUE(station_id,seq,alternative)
)""")
    op.execute("""CREATE TABLE shift_projection (
 id TEXT PRIMARY KEY, room_id TEXT NOT NULL REFERENCES rooms, station_id TEXT NOT NULL REFERENCES stations,
 opened_at TEXT NOT NULL, closed_at TEXT, queue_rev INTEGER NOT NULL
)""")
    op.execute("""CREATE TABLE performance_projection (
 launch_id TEXT PRIMARY KEY, performance_id TEXT NOT NULL UNIQUE, shift_id TEXT NOT NULL REFERENCES shift_projection,
 version_id TEXT NOT NULL REFERENCES versions, manifest_rev TEXT NOT NULL, request_id TEXT NOT NULL,
 purpose TEXT NOT NULL, started_at TEXT NOT NULL, outcome TEXT, ended_at TEXT
)""")


def downgrade():
    op.drop_table("performance_projection")
    op.drop_table("shift_projection")
    op.drop_table("conflicts")
    op.drop_table("inbox")
