"""Add store contact details and seller publish state."""
from alembic import op

revision = "0004_store_settings_publishing"
down_revision = "0003_store_media"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("ALTER TABLE stores ADD COLUMN IF NOT EXISTS contact_phone VARCHAR(30);")
    op.execute("ALTER TABLE stores ADD COLUMN IF NOT EXISTS contact_email VARCHAR(254);")
    op.execute("ALTER TABLE stores ADD COLUMN IF NOT EXISTS contact_instagram VARCHAR(60);")
    op.execute("ALTER TABLE stores ADD COLUMN IF NOT EXISTS contact_telegram VARCHAR(60);")
    op.execute("ALTER TABLE stores ADD COLUMN IF NOT EXISTS contact_website VARCHAR(255);")
    op.execute("ALTER TABLE stores ADD COLUMN IF NOT EXISTS is_published BOOLEAN NOT NULL DEFAULT TRUE;")
    op.execute("ALTER TABLE stores ALTER COLUMN is_published SET DEFAULT FALSE;")


def downgrade():
    op.execute("ALTER TABLE stores DROP COLUMN IF EXISTS is_published;")
    op.execute("ALTER TABLE stores DROP COLUMN IF EXISTS contact_website;")
    op.execute("ALTER TABLE stores DROP COLUMN IF EXISTS contact_telegram;")
    op.execute("ALTER TABLE stores DROP COLUMN IF EXISTS contact_instagram;")
    op.execute("ALTER TABLE stores DROP COLUMN IF EXISTS contact_email;")
    op.execute("ALTER TABLE stores DROP COLUMN IF EXISTS contact_phone;")
