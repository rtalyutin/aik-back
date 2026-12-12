"""shift_archive"""

from alembic import op

revision = "c012"
down_revision = "c011"


def upgrade():
    op.execute("""CREATE TABLE shift_archives (
 shift_id TEXT PRIMARY KEY REFERENCES shift_projection, id TEXT NOT NULL UNIQUE, station_id TEXT NOT NULL REFERENCES stations,
 room_id TEXT NOT NULL REFERENCES rooms, cutoff TEXT NOT NULL, evidence TEXT NOT NULL, operator TEXT NOT NULL,
 created_at TEXT NOT NULL, last_seq BIGINT NOT NULL, event_chain TEXT NOT NULL, comparison_key TEXT NOT NULL,
 event_count INTEGER NOT NULL, request_count INTEGER NOT NULL, performance_count INTEGER NOT NULL, demand_count INTEGER NOT NULL,
 station_applied_at TEXT, backups_due_at TEXT NOT NULL, backups_confirmed_at TEXT, backup_evidence TEXT, backup_operator TEXT
)""")
    op.execute("""CREATE INDEX shift_archives_for_station ON shift_archives(station_id,last_seq)""")
    op.execute("""CREATE TABLE archived_events (
 station_id TEXT NOT NULL, seq BIGINT NOT NULL, archive_id TEXT NOT NULL REFERENCES shift_archives(id),
 retained_event TEXT NOT NULL, fingerprint TEXT NOT NULL, selected_fingerprint TEXT NOT NULL,
 PRIMARY KEY(station_id,seq), FOREIGN KEY(station_id,seq) REFERENCES inbox(station_id,seq)
)""")


def downgrade():
    if op.get_bind().exec_driver_sql("SELECT 1 FROM shift_archives LIMIT 1").scalar():
        raise RuntimeError("The previous schema cannot read archived shifts")
    op.drop_table("archived_events")
    op.drop_table("shift_archives")
