"""manifest_history"""

from alembic import op

revision = "c011"
down_revision = "c010"


def upgrade():
    op.execute("""CREATE TABLE manifest_revisions (
 version_id TEXT NOT NULL REFERENCES versions, manifest_rev TEXT NOT NULL, room_id TEXT NOT NULL REFERENCES rooms,
 manifest TEXT NOT NULL, duration_ms INTEGER NOT NULL CHECK(duration_ms>0), created_at TEXT NOT NULL,
 PRIMARY KEY(version_id,manifest_rev)
)""")
    op.execute("""INSERT INTO manifest_revisions(version_id,manifest_rev,room_id,manifest,duration_ms,created_at)
 SELECT id,manifest_rev,room_id,manifest,duration_ms,created_at FROM versions""")

    if op.get_bind().dialect.name == "postgresql":
        op.create_foreign_key(
            "performance_package_fk",
            "performance_projection",
            "manifest_revisions",
            ["version_id", "manifest_rev"],
            ["version_id", "manifest_rev"],
        )
    else:
        op.execute("""CREATE TRIGGER require_exact_pack BEFORE INSERT ON performance_projection
        WHEN NOT EXISTS(SELECT 1 FROM manifest_revisions WHERE version_id=NEW.version_id AND manifest_rev=NEW.manifest_rev)
        BEGIN SELECT RAISE(ABORT,'Unknown manifest'); END""")


def downgrade():
    if op.get_bind().dialect.name == "postgresql":
        op.drop_constraint("performance_package_fk", "performance_projection", type_="foreignkey")
    else:
        op.execute("DROP TRIGGER require_exact_pack")
    op.drop_table("manifest_revisions")
