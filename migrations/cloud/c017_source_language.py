"""Store a known language for a recording, keep auto-detection for existing sources."""

from alembic import op

revision = "c017"
down_revision = "c016"


def upgrade():
    op.execute(
        "ALTER TABLE sources ADD COLUMN language_code TEXT CHECK (language_code IN ('ru','en'))"
    )


def downgrade():
    op.drop_column("sources", "language_code")
