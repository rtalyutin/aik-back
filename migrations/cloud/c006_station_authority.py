"""station_authority"""

from alembic import op

revision = "c006"
down_revision = "c005"


def upgrade():
    op.execute("""CREATE TABLE station_leases (
 station_id TEXT PRIMARY KEY REFERENCES stations, issued_at TEXT NOT NULL, not_after TEXT NOT NULL
)""")
    op.execute("""CREATE TABLE venue_settings (
 venue_id TEXT PRIMARY KEY REFERENCES venues, time_zone TEXT NOT NULL, registry_url TEXT
)""")


def downgrade():
    op.drop_table("venue_settings")
    op.drop_table("station_leases")
