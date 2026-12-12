"""staged_inputs"""

from alembic import op

revision = "c015"
down_revision = "c014"


def upgrade():
    op.execute("""CREATE TABLE staged_inputs (
ticket TEXT PRIMARY KEY,
input_hash TEXT NOT NULL CHECK(length(input_hash) = 64),
created_at TEXT NOT NULL,
purge_after TEXT NOT NULL,
failures INTEGER NOT NULL DEFAULT 0
)""")
    op.execute("""CREATE INDEX staged_inputs_by_hash ON staged_inputs(input_hash,purge_after)""")
    op.execute("""CREATE INDEX staged_inputs_due ON staged_inputs(purge_after)""")


def downgrade():
    op.drop_table("staged_inputs")
