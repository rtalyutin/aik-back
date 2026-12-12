"""installation_attempts"""

from alembic import op

revision = "s007"
down_revision = "s006"


def upgrade():
    op.execute("""CREATE TABLE install_journal (
 version_id TEXT NOT NULL REFERENCES packages, manifest_rev TEXT NOT NULL, manifest_hash TEXT NOT NULL,
 started_at TEXT NOT NULL, updated_at TEXT NOT NULL, state TEXT NOT NULL,
 detail TEXT, PRIMARY KEY(version_id,manifest_rev)
)""")
    op.execute("""CREATE TABLE install_files (
 version_id TEXT NOT NULL, manifest_rev TEXT NOT NULL, file_id TEXT NOT NULL, sha256 TEXT NOT NULL,
 size_bytes INTEGER NOT NULL, verified_at TEXT NOT NULL,
 PRIMARY KEY(version_id,manifest_rev,file_id),
 FOREIGN KEY(version_id,manifest_rev) REFERENCES install_journal(version_id,manifest_rev)
)""")
    op.execute("""CREATE TABLE package_history (
 version_id TEXT NOT NULL REFERENCES packages, manifest_rev TEXT NOT NULL, manifest TEXT NOT NULL, duration_ms INTEGER NOT NULL,
 PRIMARY KEY(version_id,manifest_rev)
)""")
    op.execute("""INSERT INTO package_history(version_id,manifest_rev,manifest,duration_ms)
 SELECT version_id,manifest_rev,manifest,duration_ms FROM packages WHERE installed_rev=manifest_rev""")


def downgrade():
    op.drop_table("package_history")
    op.drop_table("install_files")
    op.drop_table("install_journal")
