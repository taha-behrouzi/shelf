"""Align database defaults and remove the legacy duplicate product-price check."""
from alembic import op

revision = "0007_schema_defaults"
down_revision = "0006_subscription_requests"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("ALTER TABLE rate_limit_buckets ALTER COLUMN count SET DEFAULT 0;")
    op.execute("ALTER TABLE rate_limit_buckets ALTER COLUMN updated_at SET DEFAULT now();")
    op.execute("ALTER TABLE subscription_requests ALTER COLUMN plan SET DEFAULT 'pro';")
    op.execute("ALTER TABLE subscription_requests ALTER COLUMN kind SET DEFAULT 'upgrade';")
    op.execute("ALTER TABLE subscription_requests ALTER COLUMN status SET DEFAULT 'pending';")
    op.execute("ALTER TABLE subscription_requests ALTER COLUMN created_at SET DEFAULT now();")
    op.execute("ALTER TABLE products DROP CONSTRAINT IF EXISTS products_price_toman_check;")


def downgrade():
    op.execute("ALTER TABLE subscription_requests ALTER COLUMN created_at DROP DEFAULT;")
    op.execute("ALTER TABLE subscription_requests ALTER COLUMN status DROP DEFAULT;")
    op.execute("ALTER TABLE subscription_requests ALTER COLUMN kind DROP DEFAULT;")
    op.execute("ALTER TABLE subscription_requests ALTER COLUMN plan DROP DEFAULT;")
    op.execute("ALTER TABLE rate_limit_buckets ALTER COLUMN updated_at DROP DEFAULT;")
    op.execute("ALTER TABLE rate_limit_buckets ALTER COLUMN count DROP DEFAULT;")
