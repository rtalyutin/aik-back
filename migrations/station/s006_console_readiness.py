"""console_readiness"""

from alembic import op

revision = "s006"
down_revision = "s005"


def upgrade():
    op.execute("""CREATE TABLE clock_sample (
 singleton INTEGER PRIMARY KEY CHECK(singleton=1), offset_ms INTEGER NOT NULL, bound_ms INTEGER NOT NULL, sampled_at TEXT NOT NULL
)""")
    op.execute("""CREATE TABLE console_readiness (
 version_id TEXT NOT NULL REFERENCES packages, manifest_rev TEXT NOT NULL, probe_id TEXT UNIQUE NOT NULL, actor TEXT NOT NULL,
 observed_at TEXT NOT NULL, offset_ms INTEGER NOT NULL, bound_ms INTEGER NOT NULL, discontinuous INTEGER NOT NULL,
 PRIMARY KEY(version_id,manifest_rev)
)""")


def downgrade():
    op.drop_table("console_readiness")
    op.drop_table("clock_sample")
