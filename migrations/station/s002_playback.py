"""playback"""

from alembic import op

revision = "s002"
down_revision = "s001"


def upgrade():
    op.execute("""CREATE TABLE channels (
 channel TEXT PRIMARY KEY CHECK(channel IN ('HALL','PREVIEW')), channel_rev INTEGER NOT NULL DEFAULT 0,
 state TEXT NOT NULL DEFAULT 'idle', session_id TEXT, version_id TEXT REFERENCES packages, manifest_rev TEXT,
 launch_id TEXT REFERENCES launches, position_ms INTEGER NOT NULL DEFAULT 0, rate REAL NOT NULL DEFAULT 1,
 gain REAL NOT NULL DEFAULT 0.8, semitones INTEGER NOT NULL DEFAULT 0, last_event_seq INTEGER NOT NULL DEFAULT 0,
 actor TEXT, updated_at TEXT, pending_id TEXT, incident TEXT
)""")
    op.execute("""INSERT INTO channels(channel) VALUES ('HALL'),('PREVIEW')""")
    op.execute("""CREATE TABLE driver (
 singleton INTEGER PRIMARY KEY CHECK(singleton=1), actor TEXT NOT NULL, driver_hash TEXT NOT NULL,
 seen_at TEXT NOT NULL, hall INTEGER NOT NULL, preview INTEGER NOT NULL
)""")
    op.execute("""CREATE TABLE player_commands (
 command_id TEXT PRIMARY KEY, session_id TEXT NOT NULL, actor TEXT NOT NULL, channel TEXT NOT NULL REFERENCES channels,
 op TEXT NOT NULL, args TEXT NOT NULL, outcome TEXT NOT NULL, reason TEXT, created_at TEXT NOT NULL, result TEXT, claimed_by TEXT
)""")
    op.execute("""CREATE TABLE player_events (
 event_id TEXT PRIMARY KEY, session_id TEXT NOT NULL, seq INTEGER NOT NULL, payload TEXT NOT NULL, at_utc TEXT NOT NULL,
 UNIQUE(session_id,seq)
)""")
    op.execute("""CREATE TABLE probes (
 probe_id TEXT PRIMARY KEY, version_id TEXT NOT NULL REFERENCES packages, actor TEXT NOT NULL, manifest_rev TEXT NOT NULL,
 expires_at TEXT NOT NULL, ready INTEGER NOT NULL
)""")
    op.execute("""CREATE TABLE private_plays (
 preview_session_id TEXT PRIMARY KEY, actor_ref TEXT NOT NULL, version_id TEXT NOT NULL REFERENCES packages,
 manifest_rev TEXT NOT NULL, started_at TEXT NOT NULL, sent INTEGER NOT NULL DEFAULT 0
)""")
    op.execute("""CREATE TABLE background (
 singleton INTEGER PRIMARY KEY CHECK(singleton=1), revision INTEGER NOT NULL DEFAULT 0, source_id TEXT, enabled INTEGER NOT NULL DEFAULT 0
)""")
    op.execute("""INSERT INTO background(singleton) VALUES (1)""")


def downgrade():
    op.drop_table("background")
    op.drop_table("private_plays")
    op.drop_table("probes")
    op.drop_table("player_events")
    op.drop_table("player_commands")
    op.drop_table("driver")
    op.drop_table("channels")
