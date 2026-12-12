"""station_replacement"""

from alembic import op

revision = "c007"
down_revision = "c006"


def upgrade():
    op.execute("""CREATE TABLE release_challenges (
 station_id TEXT PRIMARY KEY REFERENCES stations, challenge TEXT NOT NULL, answer_hash TEXT NOT NULL
)""")
    op.execute("""CREATE TABLE replacements (
 old_station_id TEXT PRIMARY KEY REFERENCES stations, new_station_id TEXT UNIQUE NOT NULL REFERENCES stations,
 room_id TEXT NOT NULL REFERENCES rooms, actor TEXT NOT NULL, reason TEXT NOT NULL, proof TEXT NOT NULL,
 changed_at TEXT NOT NULL, last_ack INTEGER NOT NULL, incomplete_shift_id TEXT REFERENCES shift_projection,
 boundary_evidence TEXT
)""")
    op.execute("""CREATE TABLE recovery_batches (
 id TEXT PRIMARY KEY, station_id TEXT NOT NULL REFERENCES stations, fingerprint TEXT NOT NULL,
 recorded_at TEXT NOT NULL, evidence TEXT NOT NULL, operator TEXT NOT NULL, result TEXT NOT NULL
)""")


def downgrade():
    op.drop_table("recovery_batches")
    op.drop_table("replacements")
    op.drop_table("release_challenges")
