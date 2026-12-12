"""catalog_receipts"""

from alembic import op

revision = "c005"
down_revision = "c004"


def upgrade():
    op.execute("""CREATE TABLE list_observations (
 station_id TEXT NOT NULL REFERENCES stations, scope TEXT NOT NULL REFERENCES lists,
 revision INTEGER NOT NULL, state TEXT NOT NULL CHECK(state IN ('available','applied_blocked')),
 observed_at TEXT NOT NULL, PRIMARY KEY (station_id,scope)
)""")
    op.execute("""CREATE TABLE grant_observations (
 station_id TEXT NOT NULL REFERENCES stations, grant_id TEXT NOT NULL REFERENCES rights_grants,
 revision INTEGER NOT NULL, state TEXT NOT NULL CHECK(state IN ('available','applied_blocked')),
 observed_at TEXT NOT NULL, PRIMARY KEY (station_id,grant_id)
)""")


def downgrade():
    op.drop_table("grant_observations")
    op.drop_table("list_observations")
