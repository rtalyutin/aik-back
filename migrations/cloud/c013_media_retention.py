"""media_retention"""

from alembic import op

revision = "c013"
down_revision = "c012"


def upgrade():
    op.execute("""CREATE TABLE media_cases (
 id TEXT PRIMARY KEY, room_id TEXT NOT NULL REFERENCES rooms,
 subject TEXT NOT NULL CHECK(subject IN ('job','version')), object_id TEXT NOT NULL,
 created_at TEXT NOT NULL, evidence TEXT NOT NULL, operator TEXT NOT NULL, due_at TEXT NOT NULL,
 UNIQUE(subject,object_id)
)""")
    op.execute("""CREATE TABLE media_copies (
 case_id TEXT NOT NULL REFERENCES media_cases, destination TEXT NOT NULL,
 state TEXT NOT NULL CHECK(state IN ('pending','shared','error','confirmed')),
 updated_at TEXT NOT NULL, evidence TEXT, operator TEXT,
 PRIMARY KEY(case_id,destination)
)""")
    op.execute("""CREATE INDEX media_cases_room ON media_cases(room_id,subject)""")
    op.execute("""CREATE TABLE media_copy_history (
 id TEXT PRIMARY KEY, case_id TEXT NOT NULL REFERENCES media_cases, destination TEXT NOT NULL, state TEXT NOT NULL,
 updated_at TEXT NOT NULL, operator TEXT NOT NULL, evidence TEXT NOT NULL
)""")


def downgrade():
    if op.get_bind().exec_driver_sql("SELECT 1 FROM media_cases LIMIT 1").scalar():
        raise RuntimeError("The previous schema cannot enforce a media erasure")
    op.drop_table("media_copy_history")
    op.drop_table("media_copies")
    op.drop_table("media_cases")
