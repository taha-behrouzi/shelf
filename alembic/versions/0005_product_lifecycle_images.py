"""Add product lifecycle status for draft/published/unpublished/archived states."""
from alembic import op

revision = "0005_product_lifecycle_images"
down_revision = "0004_store_settings_publishing"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("ALTER TABLE products ADD COLUMN IF NOT EXISTS status VARCHAR(16);")
    # Existing active products keep their prior public visibility; deleted ones
    # become archived so the migration never silently exposes old rows.
    op.execute(
        "UPDATE products SET status = CASE WHEN is_active THEN 'published' ELSE 'archived' END "
        "WHERE status IS NULL;"
    )
    op.execute("UPDATE products SET status = 'draft' WHERE status IS NULL;")
    op.execute("ALTER TABLE products ALTER COLUMN status SET DEFAULT 'draft';")
    op.execute("ALTER TABLE products ALTER COLUMN status SET NOT NULL;")
    op.execute(
        """
        DO $$
        BEGIN
            IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'ck_products_status') THEN
                ALTER TABLE products ADD CONSTRAINT ck_products_status
                    CHECK (status IN ('draft','published','unpublished','archived'));
            END IF;
        END $$;
        """
    )


def downgrade():
    op.execute("ALTER TABLE products DROP CONSTRAINT IF EXISTS ck_products_status;")
    op.execute("ALTER TABLE products DROP COLUMN IF EXISTS status;")
