"""Add store logo and cover media keys."""
from alembic import op

revision = "0003_store_media"
down_revision = "0002_constraints_rate_limits"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("ALTER TABLE stores ADD COLUMN IF NOT EXISTS logo_key VARCHAR(255);")
    op.execute("ALTER TABLE stores ADD COLUMN IF NOT EXISTS cover_key VARCHAR(255);")


def downgrade():
    op.execute("ALTER TABLE stores DROP COLUMN IF EXISTS logo_key;")
    op.execute("ALTER TABLE stores DROP COLUMN IF EXISTS cover_key;")
