"""station_authority"""

from alembic import op

revision = "s005"
down_revision = "s004"


def upgrade():
    op.execute("""CREATE TABLE authority (
 singleton INTEGER PRIMARY KEY CHECK(singleton=1), valid_until TEXT, lifecycle TEXT NOT NULL
 CHECK(lifecycle IN ('active','maintenance','retired','quarantine')), reason TEXT, changed_at TEXT
)""")
    op.execute("""INSERT INTO authority(singleton,lifecycle) VALUES(1,'active')""")


def downgrade():
    op.drop_table("authority")
