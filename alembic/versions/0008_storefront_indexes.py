"""Add partial indexes for public storefront listing, filtering and sorting."""
from alembic import op

revision = "0008_storefront_indexes"
down_revision = "0007_schema_defaults"
branch_labels = None
depends_on = None

INDEXES = (
    (
        "ix_products_public_created",
        "products (created_at, id)",
    ),
    (
        "ix_products_public_store_created",
        "products (store_id, created_at, id)",
    ),
    (
        "ix_products_public_category_created",
        "products (category_id, created_at, id)",
    ),
    (
        "ix_products_public_store_category_created",
        "products (store_id, category_id, created_at, id)",
    ),
    (
        "ix_products_public_price",
        "products (price_toman, id)",
    ),
)


def upgrade():
    for name, target in INDEXES:
        op.execute(
            f"CREATE INDEX IF NOT EXISTS {name} ON {target} "
            "WHERE is_active AND status = 'published';"
        )


def downgrade():
    for name, _target in reversed(INDEXES):
        op.execute(f"DROP INDEX IF EXISTS {name};")
