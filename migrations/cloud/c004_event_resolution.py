"""event_resolution"""

from alembic import op

revision = "c004"
down_revision = "c003"


def upgrade():
    op.execute("""CREATE TABLE event_choices (
 station_id TEXT NOT NULL, seq BIGINT NOT NULL, conflict_id TEXT NOT NULL REFERENCES conflicts,
 resolution_key TEXT NOT NULL UNIQUE, selected_event TEXT NOT NULL, evidence_ref TEXT NOT NULL, decided_at TEXT NOT NULL,
 PRIMARY KEY(station_id,seq), FOREIGN KEY(station_id,seq) REFERENCES inbox(station_id,seq)
)""")
    op.execute("""CREATE TABLE observations (
 station_id TEXT NOT NULL REFERENCES stations, version_id TEXT NOT NULL REFERENCES versions,
 manifest_rev TEXT NOT NULL, installed_at TEXT, first_ready_at TEXT,
 PRIMARY KEY(station_id,version_id,manifest_rev)
)""")


def downgrade():
    op.drop_table("observations")
    op.drop_table("event_choices")
