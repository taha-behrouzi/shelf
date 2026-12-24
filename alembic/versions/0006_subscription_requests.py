"""Add seller subscription requests with admin review workflow."""
from alembic import op

revision = "0006_subscription_requests"
down_revision = "0005_product_lifecycle_images"
branch_labels = None
depends_on = None


def upgrade():
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS subscription_requests (
            id BIGSERIAL PRIMARY KEY,
            store_id BIGINT NOT NULL REFERENCES stores(id),
            plan VARCHAR(16) NOT NULL DEFAULT 'pro',
            kind VARCHAR(16) NOT NULL DEFAULT 'upgrade',
            status VARCHAR(16) NOT NULL DEFAULT 'pending',
            admin_note TEXT,
            reviewed_by_user_id BIGINT REFERENCES users(id),
            reviewed_at TIMESTAMPTZ,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now()
        );
        """
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_subscription_requests_store_id "
        "ON subscription_requests (store_id);"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_subscription_requests_status_created "
        "ON subscription_requests (status, created_at);"
    )
    op.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_subscription_requests_pending_store "
        "ON subscription_requests (store_id) WHERE status = 'pending';"
    )
    op.execute(
        """
        DO $$
        BEGIN
            IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'ck_subscription_requests_plan') THEN
                ALTER TABLE subscription_requests ADD CONSTRAINT ck_subscription_requests_plan
                    CHECK (plan = 'pro');
            END IF;
            IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'ck_subscription_requests_kind') THEN
                ALTER TABLE subscription_requests ADD CONSTRAINT ck_subscription_requests_kind
                    CHECK (kind IN ('upgrade','renewal'));
            END IF;
            IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'ck_subscription_requests_status') THEN
                ALTER TABLE subscription_requests ADD CONSTRAINT ck_subscription_requests_status
                    CHECK (status IN ('pending','approved','rejected','cancelled'));
            END IF;
            IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'ck_subscription_requests_note_len') THEN
                ALTER TABLE subscription_requests ADD CONSTRAINT ck_subscription_requests_note_len
                    CHECK (admin_note IS NULL OR length(admin_note) <= 1000);
            END IF;
        END $$;
        """
    )


def downgrade():
    op.execute("DROP TABLE IF EXISTS subscription_requests;")
