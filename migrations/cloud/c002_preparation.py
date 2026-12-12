"""preparation"""

from alembic import op

revision = "c002"
down_revision = "c001"


def upgrade():
    op.execute("""CREATE TABLE jobs (
 id TEXT PRIMARY KEY, venue_id TEXT NOT NULL REFERENCES venues, room_id TEXT NOT NULL REFERENCES rooms,
 source_id TEXT NOT NULL REFERENCES sources, actor TEXT NOT NULL REFERENCES staff,
 page_ref TEXT NOT NULL UNIQUE, correlation_id TEXT NOT NULL, upload_key TEXT NOT NULL, input_hash TEXT NOT NULL,
 accepted_at TEXT NOT NULL, updated_at TEXT NOT NULL, state TEXT NOT NULL CHECK(state IN ('accepted','running','reconciling','manual_review','succeeded','failed')),
 stage TEXT NOT NULL, error_code TEXT, candidate_id TEXT NOT NULL UNIQUE, result_version_id TEXT REFERENCES versions, manifest_rev TEXT,
 checkpoint TEXT NOT NULL, lease_until TEXT, epoch INTEGER NOT NULL DEFAULT 0, next_run TEXT NOT NULL,
 UNIQUE(venue_id,upload_key)
)""")
    op.execute(
        """CREATE UNIQUE INDEX one_active_job ON jobs ((1)) WHERE state NOT IN ('succeeded','failed')"""
    )
    op.execute("""CREATE INDEX jobs_room_time ON jobs(room_id,accepted_at)""")
    op.execute("""CREATE TABLE provider_attempts (
 id TEXT PRIMARY KEY, job_id TEXT NOT NULL REFERENCES jobs, stage TEXT NOT NULL, fingerprint TEXT NOT NULL,
 external_id TEXT, intent_at TEXT NOT NULL, state TEXT NOT NULL, resolved_at TEXT, evidence TEXT,
 UNIQUE(stage,external_id)
)""")
    op.execute("""CREATE TABLE job_events (id TEXT PRIMARY KEY, job_id TEXT NOT NULL REFERENCES jobs, stage TEXT NOT NULL,
 state TEXT NOT NULL, at_utc TEXT NOT NULL, epoch INTEGER NOT NULL, error_code TEXT)""")
    op.execute("""CREATE TABLE preview_starts (
 station_id TEXT NOT NULL REFERENCES stations, preview_session_id TEXT NOT NULL, room_id TEXT NOT NULL REFERENCES rooms,
 actor_ref TEXT NOT NULL REFERENCES staff, version_id TEXT NOT NULL REFERENCES versions, manifest_rev TEXT NOT NULL,
 started_at TEXT NOT NULL, PRIMARY KEY(station_id,preview_session_id)
)""")
    op.execute("""CREATE TABLE reviews (
 id TEXT PRIMARY KEY, venue_id TEXT NOT NULL REFERENCES venues, version_id TEXT NOT NULL REFERENCES versions,
 actor_ref TEXT NOT NULL REFERENCES staff, manifest_rev TEXT NOT NULL, preview_session_id TEXT NOT NULL,
 station_id TEXT NOT NULL, review_rev INTEGER NOT NULL, decision TEXT NOT NULL CHECK(decision IN ('approved','rejected')),
 reason_code TEXT, reason TEXT, reference_ref TEXT, decided_at TEXT NOT NULL,
 UNIQUE(venue_id,version_id,review_rev), FOREIGN KEY(station_id,preview_session_id) REFERENCES preview_starts
)""")


def downgrade():
    op.drop_table("reviews")
    op.drop_table("preview_starts")
    op.drop_table("job_events")
    op.drop_table("provider_attempts")
    op.drop_table("jobs")
