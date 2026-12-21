"""Add rate-limit buckets and database constraints/indexes."""
from alembic import op

revision = "0002_constraints_rate_limits"
down_revision = "0001_initial"
branch_labels = None
depends_on = None


def _add_constraint(table, name, condition):
    op.execute(
        f"""
        DO $$
        BEGIN
            IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = '{name}') THEN
                ALTER TABLE {table} ADD CONSTRAINT {name} CHECK ({condition});
            END IF;
        END $$;
        """
    )


def upgrade():
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS rate_limit_buckets (
            key VARCHAR(200) NOT NULL,
            window_start TIMESTAMPTZ NOT NULL,
            count INTEGER NOT NULL DEFAULT 0,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            CONSTRAINT rate_limit_buckets_pkey PRIMARY KEY (key, window_start),
            CONSTRAINT ck_rate_limit_count CHECK (count >= 0)
        );
        """
    )
    op.execute("CREATE INDEX IF NOT EXISTS ix_rate_limit_buckets_window_start ON rate_limit_buckets (window_start);")
    op.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_products_store_sku ON products (store_id, sku) WHERE sku IS NOT NULL;"
    )
    op.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_subscriptions_active_store ON subscriptions (store_id) WHERE status = 'active';"
    )
    _add_constraint("users", "ck_users_role", "role IN ('seller','admin')")
    _add_constraint("stores", "ck_stores_slug_len", "length(slug) >= 3")
    _add_constraint("products", "ck_products_price_positive", "price_toman > 0")
    _add_constraint("inquiries", "ck_inquiries_status", "status IN ('new','answered','resolved')")
    _add_constraint("subscriptions", "ck_subscriptions_plan", "plan IN ('free','pro')")
    _add_constraint("subscriptions", "ck_subscriptions_status", "status IN ('active','expired','cancelled')")


def downgrade():
    op.execute("DROP INDEX IF EXISTS uq_products_store_sku;")
    op.execute("DROP INDEX IF EXISTS uq_subscriptions_active_store;")
    op.execute("DROP INDEX IF EXISTS ix_rate_limit_buckets_window_start;")
    op.execute("DROP TABLE IF EXISTS rate_limit_buckets;")
    for table, name in [
        ("users", "ck_users_role"),
        ("stores", "ck_stores_slug_len"),
        ("products", "ck_products_price_positive"),
        ("inquiries", "ck_inquiries_status"),
        ("subscriptions", "ck_subscriptions_plan"),
        ("subscriptions", "ck_subscriptions_status"),
    ]:
        op.execute(f"ALTER TABLE {table} DROP CONSTRAINT IF EXISTS {name};")
