"""identity_and_repertoire"""

from alembic import op

revision = "c001"
down_revision = None


def upgrade():
    op.execute("""CREATE TABLE receipts (
 scope TEXT NOT NULL, op_key TEXT NOT NULL, actor TEXT NOT NULL, fingerprint TEXT NOT NULL,
 response TEXT NOT NULL, created_at TEXT NOT NULL, PRIMARY KEY(scope,op_key)
)""")
    op.execute("""CREATE TABLE venues (id TEXT PRIMARY KEY, name TEXT NOT NULL)""")
    op.execute(
        """CREATE TABLE rooms (id TEXT PRIMARY KEY, venue_id TEXT NOT NULL REFERENCES venues, name TEXT NOT NULL, territory TEXT NOT NULL)"""
    )
    op.execute(
        """CREATE TABLE staff (id TEXT PRIMARY KEY, login TEXT NOT NULL UNIQUE, password_hash TEXT NOT NULL, display_name TEXT NOT NULL)"""
    )
    op.execute("""CREATE TABLE memberships (
 staff_id TEXT NOT NULL REFERENCES staff, room_id TEXT NOT NULL REFERENCES rooms,
 role TEXT NOT NULL CHECK(role IN ('manager','host','sound_engineer')),
 revision INTEGER NOT NULL DEFAULT 1, state TEXT NOT NULL CHECK(state IN ('active','revoked')),
 valid_until TEXT, PRIMARY KEY(staff_id,room_id)
)""")
    op.execute("""CREATE TABLE staff_invites (
 id TEXT PRIMARY KEY, staff_ref TEXT NOT NULL, token_hash TEXT UNIQUE NOT NULL, room_id TEXT NOT NULL REFERENCES rooms,
 role TEXT NOT NULL CHECK(role IN ('host','sound_engineer')), state TEXT NOT NULL, revision INTEGER NOT NULL,
 expires_at TEXT NOT NULL, created_by TEXT NOT NULL REFERENCES staff
)""")
    op.execute("""CREATE TABLE sessions (
 token_hash TEXT PRIMARY KEY, staff_id TEXT NOT NULL, room_id TEXT NOT NULL, expires_at TEXT NOT NULL,
 FOREIGN KEY(staff_id,room_id) REFERENCES memberships
)""")
    op.execute("""CREATE INDEX session_by_room ON sessions(room_id, expires_at)""")
    op.execute("""CREATE TABLE stations (
 id TEXT PRIMARY KEY, room_id TEXT NOT NULL REFERENCES rooms, key_hash TEXT NOT NULL UNIQUE, active INTEGER NOT NULL DEFAULT 1,
 ack_seq BIGINT NOT NULL DEFAULT 0, last_seen TEXT, bound_at TEXT NOT NULL, status TEXT
)""")
    op.execute("""CREATE UNIQUE INDEX one_station_per_room ON stations(room_id) WHERE active=1""")
    op.execute("""CREATE TABLE sources (
 id TEXT PRIMARY KEY, room_id TEXT NOT NULL REFERENCES rooms, revision INTEGER NOT NULL DEFAULT 1,
 kind TEXT NOT NULL CHECK(kind IN ('venue_mp3','supplier_package')), origin_ref TEXT NOT NULL,
 source_revision TEXT NOT NULL, recording TEXT NOT NULL, sha256 TEXT, supplier_item_id TEXT, created_at TEXT NOT NULL,
 UNIQUE(room_id,origin_ref,source_revision)
)""")
    op.execute(
        """CREATE TABLE songs (id TEXT PRIMARY KEY, venue_id TEXT NOT NULL REFERENCES venues, title TEXT NOT NULL)"""
    )
    op.execute("""CREATE TABLE versions (
 id TEXT PRIMARY KEY, song_id TEXT NOT NULL REFERENCES songs, source_id TEXT NOT NULL REFERENCES sources,
 room_id TEXT NOT NULL REFERENCES rooms, artist TEXT NOT NULL, version_label TEXT NOT NULL,
 kind TEXT NOT NULL CHECK(kind IN ('ai','starter')), manifest_rev TEXT NOT NULL,
 duration_ms INTEGER NOT NULL CHECK(duration_ms>0), manifest TEXT NOT NULL, created_at TEXT NOT NULL
)""")
    op.execute("""CREATE INDEX versions_by_room ON versions(room_id)""")
    op.execute("""CREATE TABLE rights_grants (
 id TEXT PRIMARY KEY, room_id TEXT NOT NULL REFERENCES rooms, source_id TEXT REFERENCES sources,
 version_id TEXT REFERENCES versions, revision INTEGER NOT NULL, operations TEXT NOT NULL,
 territory TEXT NOT NULL, valid_from TEXT NOT NULL, valid_until TEXT, evidence_ref TEXT NOT NULL,
 verification_state TEXT NOT NULL, limits_json TEXT NOT NULL, revoked_reason TEXT, saved_at TEXT NOT NULL,
 CHECK ((version_id IS NULL) <> (source_id IS NULL))
)""")
    op.execute("""CREATE INDEX grants_by_room ON rights_grants(room_id)""")
    op.execute("""CREATE TABLE assignments (
 id TEXT PRIMARY KEY, room_id TEXT NOT NULL REFERENCES rooms, version_id TEXT NOT NULL REFERENCES versions,
 mode TEXT NOT NULL CHECK(mode IN ('preview','repertoire','removed')),
 revision INTEGER NOT NULL, manifest_rev TEXT NOT NULL, reason TEXT, saved_at TEXT NOT NULL,
 observed_at TEXT, observed_manifest_rev TEXT, observed_assignment_rev INTEGER, station_state TEXT NOT NULL DEFAULT 'pending',
 UNIQUE(room_id,version_id)
)""")
    op.execute(
        """CREATE TABLE lists (scope TEXT PRIMARY KEY, revision INTEGER NOT NULL, items TEXT NOT NULL, saved_at TEXT NOT NULL)"""
    )
    op.execute("""CREATE TABLE audit_log (id TEXT PRIMARY KEY, actor TEXT NOT NULL, room_id TEXT NOT NULL REFERENCES rooms,
 operation TEXT NOT NULL, object_id TEXT NOT NULL, detail TEXT NOT NULL, created_at TEXT NOT NULL)""")


def downgrade():
    op.drop_table("audit_log")
    op.drop_table("lists")
    op.drop_table("assignments")
    op.drop_table("rights_grants")
    op.drop_table("versions")
    op.drop_table("songs")
    op.drop_table("sources")
    op.drop_table("stations")
    op.drop_table("sessions")
    op.drop_table("staff_invites")
    op.drop_table("memberships")
    op.drop_table("staff")
    op.drop_table("rooms")
    op.drop_table("venues")
    op.drop_table("receipts")
