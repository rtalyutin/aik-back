"""offline_queue"""

from alembic import op

revision = "s001"
down_revision = None


def upgrade():
    op.execute("""CREATE TABLE receipts (
 scope TEXT NOT NULL, op_key TEXT NOT NULL, actor TEXT NOT NULL, fingerprint TEXT NOT NULL,
 response TEXT NOT NULL, created_at TEXT NOT NULL, PRIMARY KEY(scope,op_key)
)""")
    op.execute("""CREATE TABLE binding (
 singleton INTEGER PRIMARY KEY CHECK(singleton=1), station_id TEXT NOT NULL, room_id TEXT NOT NULL, room_name TEXT NOT NULL,
 venue_id TEXT NOT NULL, synced_at TEXT NOT NULL, clock_ok INTEGER NOT NULL, last_error TEXT, ack_seq INTEGER NOT NULL DEFAULT 0,
 conflict_id TEXT, secret TEXT NOT NULL
)""")
    op.execute(
        """CREATE TABLE local_sessions (token_hash TEXT PRIMARY KEY, actor TEXT NOT NULL, role TEXT NOT NULL, expires_at TEXT NOT NULL)"""
    )
    op.execute("""CREATE TABLE packages (
 version_id TEXT PRIMARY KEY, song_id TEXT NOT NULL, title TEXT NOT NULL, artist TEXT NOT NULL, version_label TEXT NOT NULL,
 kind TEXT NOT NULL, manifest_rev TEXT NOT NULL, manifest TEXT NOT NULL, duration_ms INTEGER NOT NULL, mode TEXT NOT NULL,
 assignment_rev INTEGER NOT NULL, review TEXT, grants_json TEXT NOT NULL, installation TEXT NOT NULL, detail TEXT,
 venue_pos INTEGER, playlist TEXT NOT NULL, lyrics TEXT, installed_rev TEXT
)""")
    op.execute("""CREATE TABLE shifts (
 id TEXT PRIMARY KEY, opened_at TEXT NOT NULL, closed_at TEXT, queue_rev INTEGER NOT NULL DEFAULT 0,
 qr_rev INTEGER NOT NULL DEFAULT 1, qr_token TEXT NOT NULL UNIQUE, opened_by TEXT NOT NULL
)""")
    op.execute("""CREATE UNIQUE INDEX one_open_shift ON shifts ((1)) WHERE closed_at IS NULL""")
    op.execute("""CREATE TABLE guests (
 context_id TEXT PRIMARY KEY, token_hash TEXT NOT NULL UNIQUE, shift_id TEXT NOT NULL REFERENCES shifts,
 qr_rev INTEGER NOT NULL, expires_at TEXT NOT NULL
)""")
    op.execute("""CREATE TABLE requests (
 id TEXT PRIMARY KEY, shift_id TEXT NOT NULL REFERENCES shifts, version_id TEXT NOT NULL REFERENCES packages,
 purpose TEXT NOT NULL CHECK(purpose IN ('guest','tech_check')), channel TEXT NOT NULL CHECK(channel IN ('oral','qr','console')),
 table_ref TEXT, state TEXT NOT NULL CHECK(state IN ('waiting','called','skipped','cancelled','playing','ended','interrupted')),
 position INTEGER, created_at TEXT NOT NULL, last_launch_id TEXT, call_id TEXT, denial TEXT,
 CHECK((state='waiting')=(position IS NOT NULL)), UNIQUE(shift_id,position)
)""")
    op.execute("""CREATE UNIQUE INDEX one_called ON requests(shift_id) WHERE state='called'""")
    op.execute("""CREATE UNIQUE INDEX one_playing ON requests(shift_id) WHERE state='playing'""")
    op.execute("""CREATE TABLE launches (
 id TEXT PRIMARY KEY, shift_id TEXT NOT NULL REFERENCES shifts, request_id TEXT NOT NULL REFERENCES requests,
 call_id TEXT NOT NULL, version_id TEXT NOT NULL REFERENCES packages, manifest_rev TEXT NOT NULL, dispatch_attempt INTEGER NOT NULL,
 state TEXT NOT NULL CHECK(state IN ('dispatch_accepted','not_accepted','unknown','playing','end_unknown','ended','interrupted')), created_at TEXT NOT NULL
)""")
    op.execute(
        """CREATE UNIQUE INDEX one_live_launch ON launches(shift_id) WHERE state NOT IN ('not_accepted','ended','interrupted')"""
    )
    op.execute("""CREATE TABLE performances (
 id TEXT PRIMARY KEY, launch_id TEXT NOT NULL UNIQUE REFERENCES launches, request_id TEXT NOT NULL REFERENCES requests,
 started_at TEXT NOT NULL, ended_at TEXT, outcome TEXT
)""")
    op.execute("""CREATE TABLE outbox (
 seq INTEGER PRIMARY KEY AUTOINCREMENT, event_id TEXT NOT NULL UNIQUE, shift_id TEXT NOT NULL REFERENCES shifts,
 payload TEXT NOT NULL
)""")
    op.execute(
        """CREATE TABLE demands (id TEXT PRIMARY KEY, shift_id TEXT NOT NULL REFERENCES shifts, details TEXT NOT NULL, created_at TEXT NOT NULL)"""
    )


def downgrade():
    op.drop_table("demands")
    op.drop_table("outbox")
    op.drop_table("performances")
    op.drop_table("launches")
    op.drop_table("requests")
    op.drop_table("guests")
    op.drop_table("shifts")
    op.drop_table("packages")
    op.drop_table("local_sessions")
    op.drop_table("binding")
    op.drop_table("receipts")
