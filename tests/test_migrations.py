"""Migration regression tests using isolated temporary PostgreSQL databases."""
from __future__ import annotations

import os
from contextlib import contextmanager
from pathlib import Path
import subprocess
import sys
import uuid

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError, OperationalError, ProgrammingError

from app.config import settings

ROOT = Path(__file__).resolve().parents[1]
HEAD_REVISION = "0008_storefront_indexes"
APP_TABLES = {
    "users", "categories", "stores", "products", "product_images", "inquiries",
    "subscriptions", "auth_sessions", "audit_logs", "rate_limit_buckets",
    "subscription_requests",
}
DEFAULT_CHECKS = (
    ("rate_limit_buckets", "count", "0"),
    ("rate_limit_buckets", "updated_at", "now()"),
    ("subscription_requests", "plan", "'pro'::character varying"),
    ("subscription_requests", "kind", "'upgrade'::character varying"),
    ("subscription_requests", "status", "'pending'::character varying"),
    ("subscription_requests", "created_at", "now()"),
    ("stores", "is_published", "false"),
    ("products", "status", "'draft'::character varying"),
)
STOREFRONT_INDEXES = (
    "ix_products_public_created",
    "ix_products_public_store_created",
    "ix_products_public_category_created",
    "ix_products_public_store_category_created",
    "ix_products_public_price",
)


@contextmanager
def temporary_database():
    base_url = make_url(settings.database_url)
    name = f"shelf_mig_test_{uuid.uuid4().hex[:12]}"
    admin_engine = create_engine(base_url, isolation_level="AUTOCOMMIT")
    try:
        with admin_engine.connect() as conn:
            conn.execute(text(f'CREATE DATABASE "{name}"'))
    except (ProgrammingError, OperationalError) as exc:
        admin_engine.dispose()
        if "permission denied to create database" in str(exc).lower():
            pytest.skip("PostgreSQL role cannot create temporary databases")
        raise
    db_url = base_url.set(database=name)
    engine = create_engine(db_url)
    try:
        yield db_url, engine
    finally:
        engine.dispose()
        with admin_engine.connect() as conn:
            conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        admin_engine.dispose()


def run_alembic(db_url, *args):
    env = os.environ.copy()
    env["DATABASE_URL"] = db_url.render_as_string(hide_password=False)
    env.setdefault("APP_ENV", "test")
    env.setdefault("APP_SECRET_KEY", "test-secret-key-that-is-long-enough-1234567890")
    env.setdefault("PUBLIC_BASE_URL", "http://testserver")
    env.setdefault("COOKIE_SECURE", "false")
    proc = subprocess.run(
        [sys.executable, "-m", "alembic", *args],
        cwd=ROOT, env=env, text=True, capture_output=True,
    )
    if proc.returncode != 0:
        raise AssertionError(
            f"alembic {' '.join(args)} failed ({proc.returncode}):\n"
            f"{proc.stdout}\n{proc.stderr}"
        )
    return proc


def assert_no_schema_drift(db_url):
    proc = run_alembic(db_url, "check")
    assert "No new upgrade operations detected" in (proc.stdout + proc.stderr)


def current_revision(engine):
    with engine.connect() as conn:
        return conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one_or_none()


def table_names(engine):
    with engine.connect() as conn:
        return set(conn.execute(text(
            "SELECT tablename FROM pg_tables WHERE schemaname='public'"
        )).scalars())


def column_default(engine, table, column):
    with engine.connect() as conn:
        return conn.execute(text(
            "SELECT column_default FROM information_schema.columns "
            "WHERE table_schema='public' AND table_name=:t AND column_name=:c"
        ), {"t": table, "c": column}).scalar_one_or_none()


def column_exists(engine, table, column):
    with engine.connect() as conn:
        return bool(conn.execute(text(
            "SELECT count(*) FROM information_schema.columns "
            "WHERE table_schema='public' AND table_name=:t AND column_name=:c"
        ), {"t": table, "c": column}).scalar_one())


def constraint_exists(engine, name):
    with engine.connect() as conn:
        return bool(conn.execute(text(
            "SELECT count(*) FROM pg_constraint WHERE conname=:n"
        ), {"n": name}).scalar_one())


def index_exists(engine, name):
    with engine.connect() as conn:
        return bool(conn.execute(text(
            "SELECT count(*) FROM pg_indexes WHERE schemaname='public' AND indexname=:n"
        ), {"n": name}).scalar_one())


def row_count(engine, table):
    with engine.connect() as conn:
        return conn.execute(text(f"SELECT count(*) FROM {table}")).scalar_one()


def expect_integrity_error(engine, sql):
    with engine.connect() as conn:
        trans = conn.begin()
        with pytest.raises(IntegrityError):
            conn.execute(text(sql))
        trans.rollback()


# Historical 0001 schema from commit ea84924 (models create_all DDL).
LEGACY_0001_DDL = (
    """
    CREATE TABLE users (
        id BIGSERIAL PRIMARY KEY,
        full_name VARCHAR(120) NOT NULL,
        instagram_handle VARCHAR(60),
        email VARCHAR(254),
        password_hash TEXT NOT NULL,
        role VARCHAR(16) NOT NULL,
        is_active BOOLEAN NOT NULL,
        last_login_at TIMESTAMPTZ,
        created_at TIMESTAMPTZ NOT NULL
    )
    """,
    """
    CREATE TABLE categories (
        id SERIAL PRIMARY KEY,
        slug VARCHAR(40) NOT NULL UNIQUE,
        name_fa VARCHAR(80) NOT NULL
    )
    """,
    """
    CREATE TABLE stores (
        id BIGSERIAL PRIMARY KEY,
        owner_user_id BIGINT NOT NULL UNIQUE REFERENCES users(id),
        name VARCHAR(120) NOT NULL,
        slug VARCHAR(63) NOT NULL,
        description TEXT,
        primary_category_id INTEGER REFERENCES categories(id),
        is_public BOOLEAN NOT NULL,
        onboarding_completed_at TIMESTAMPTZ,
        created_at TIMESTAMPTZ NOT NULL
    )
    """,
    """
    CREATE TABLE products (
        id BIGSERIAL PRIMARY KEY,
        store_id BIGINT NOT NULL REFERENCES stores(id),
        category_id INTEGER NOT NULL REFERENCES categories(id),
        title VARCHAR(160) NOT NULL,
        description TEXT NOT NULL,
        price_toman BIGINT NOT NULL,
        sku VARCHAR(64),
        is_available BOOLEAN NOT NULL,
        is_active BOOLEAN NOT NULL,
        last_login_at TIMESTAMPTZ,
        created_at TIMESTAMPTZ NOT NULL,
        updated_at TIMESTAMPTZ NOT NULL,
        CONSTRAINT products_price_toman_check CHECK (price_toman > 0)
    )
    """,
    """
    CREATE TABLE product_images (
        id BIGSERIAL PRIMARY KEY,
        product_id BIGINT NOT NULL REFERENCES products(id) ON DELETE CASCADE,
        storage_key VARCHAR(255) NOT NULL UNIQUE,
        mime_type VARCHAR(32) NOT NULL,
        size_bytes INTEGER NOT NULL,
        sort_order INTEGER NOT NULL
    )
    """,
    """
    CREATE TABLE inquiries (
        id BIGSERIAL PRIMARY KEY,
        store_id BIGINT NOT NULL REFERENCES stores(id),
        product_id BIGINT REFERENCES products(id) ON DELETE SET NULL,
        product_title_snapshot VARCHAR(160) NOT NULL,
        product_price_snapshot_toman BIGINT NOT NULL,
        customer_name VARCHAR(120) NOT NULL,
        customer_instagram VARCHAR(60),
        customer_phone VARCHAR(20),
        customer_email VARCHAR(254),
        message TEXT NOT NULL,
        status VARCHAR(16) NOT NULL,
        seller_note TEXT,
        created_at TIMESTAMPTZ NOT NULL
    )
    """,
    """
    CREATE TABLE subscriptions (
        id BIGSERIAL PRIMARY KEY,
        store_id BIGINT NOT NULL REFERENCES stores(id),
        plan VARCHAR(16) NOT NULL,
        status VARCHAR(16) NOT NULL,
        starts_at TIMESTAMPTZ NOT NULL,
        ends_at TIMESTAMPTZ,
        product_limit INTEGER
    )
    """,
    """
    CREATE TABLE auth_sessions (
        id BIGSERIAL PRIMARY KEY,
        user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        token_hash VARCHAR(64) NOT NULL UNIQUE,
        csrf_hash VARCHAR(64) NOT NULL,
        created_at TIMESTAMPTZ NOT NULL,
        last_seen_at TIMESTAMPTZ NOT NULL,
        expires_at TIMESTAMPTZ NOT NULL,
        revoked_at TIMESTAMPTZ
    )
    """,
    """
    CREATE TABLE audit_logs (
        id BIGSERIAL PRIMARY KEY,
        actor_user_id BIGINT REFERENCES users(id),
        action VARCHAR(80) NOT NULL,
        entity_type VARCHAR(80) NOT NULL,
        entity_id VARCHAR(80) NOT NULL,
        created_at TIMESTAMPTZ NOT NULL
    )
    """,
    "CREATE UNIQUE INDEX ix_users_instagram_handle ON users (instagram_handle)",
    "CREATE UNIQUE INDEX ix_users_email ON users (email)",
    "CREATE UNIQUE INDEX ix_stores_slug ON stores (slug)",
    "CREATE INDEX ix_products_store_id ON products (store_id)",
    "CREATE INDEX ix_product_images_product_id ON product_images (product_id)",
    "CREATE INDEX ix_inquiries_store_id ON inquiries (store_id)",
    "CREATE INDEX ix_subscriptions_store_id ON subscriptions (store_id)",
    "CREATE INDEX ix_auth_sessions_user_id ON auth_sessions (user_id)",
    """
    CREATE TABLE alembic_version (
        version_num VARCHAR(32) NOT NULL,
        CONSTRAINT alembic_version_pkc PRIMARY KEY (version_num)
    )
    """,
    "INSERT INTO alembic_version (version_num) VALUES ('0001_initial')",
)

LEGACY_SEED_SQL = (
    """
    INSERT INTO categories (id, slug, name_fa)
    VALUES (1, 'legacy-cat', 'دسته قدیمی')
    """,
    """
    INSERT INTO users
        (id, full_name, instagram_handle, email, password_hash, role, is_active, created_at)
    VALUES
        (1, 'Legacy One', 'legacy_one', 'legacy1@example.com', 'hash', 'seller', true, '2025-01-01T00:00:00Z'),
        (2, 'Legacy Two', 'legacy_two', 'legacy2@example.com', 'hash', 'seller', true, '2025-01-01T00:00:00Z'),
        (3, 'Legacy Three', 'legacy_three', 'legacy3@example.com', 'hash', 'seller', true, '2025-01-01T00:00:00Z'),
        (4, 'Legacy Admin', NULL, 'legacyadmin@example.com', 'hash', 'admin', true, '2025-01-01T00:00:00Z')
    """,
    """
    INSERT INTO stores
        (id, owner_user_id, name, slug, description, primary_category_id,
         is_public, onboarding_completed_at, created_at)
    VALUES
        (1, 1, 'Legacy Store One', 'ab', 'first', 1, true, '2025-01-02T00:00:00Z', '2025-01-01T00:00:00Z'),
        (2, 2, 'Legacy Collision Store', 'ab-store', 'hidden', 1, false, '2025-01-02T00:00:00Z', '2025-01-01T00:00:00Z'),
        (3, 3, 'Legacy Short Store', 'x', 'third', 1, true, '2025-01-02T00:00:00Z', '2025-01-01T00:00:00Z')
    """,
    """
    INSERT INTO products
        (id, store_id, category_id, title, description, price_toman, sku,
         is_available, is_active, created_at, updated_at)
    VALUES
        (1, 1, 1, 'Legacy Active', 'one', 100000, 'DUP', true, true, '2025-01-03Z', '2025-01-03Z'),
        (2, 1, 1, 'Legacy Case Duplicate', 'two', 90000, 'dup', true, true, '2025-01-03Z', '2025-01-03Z'),
        (3, 1, 1, 'Legacy Inactive Duplicate', 'three', 80000, 'DUP', true, false, '2025-01-03Z', '2025-01-03Z'),
        (4, 1, 1, 'Legacy No SKU', 'four', 70000, NULL, true, true, '2025-01-03Z', '2025-01-03Z'),
        (5, 3, 1, 'Legacy Other Store SKU', 'five', 60000, 'DUP', true, true, '2025-01-03Z', '2025-01-03Z'),
        (6, 3, 1, 'Legacy Inactive', 'six', 50000, NULL, true, false, '2025-01-03Z', '2025-01-03Z')
    """,
    """
    INSERT INTO product_images
        (id, product_id, storage_key, mime_type, size_bytes, sort_order)
    VALUES
        (1, 1, 'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa.webp', 'image/webp', 1234, 0),
        (2, 5, 'bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb.webp', 'image/webp', 2345, 0)
    """,
    """
    INSERT INTO inquiries
        (id, store_id, product_id, product_title_snapshot, product_price_snapshot_toman,
         customer_name, customer_instagram, customer_phone, customer_email, message,
         status, seller_note, created_at)
    VALUES
        (1, 1, 1, 'Legacy Active', 100000, 'Legacy Customer', 'legacy_cust',
         '09121111111', 'legacycust@example.com', 'Legacy inquiry message',
         'new', 'Legacy seller note', '2025-01-04T00:00:00Z')
    """,
    """
    INSERT INTO subscriptions
        (id, store_id, plan, status, starts_at, ends_at, product_limit)
    VALUES
        (1, 1, 'free', 'active', '2025-01-01Z', NULL, 10),
        (2, 1, 'free', 'active', '2025-01-01Z', NULL, 10),
        (3, 1, 'pro', 'expired', '2025-01-01Z', '2025-02-01Z', NULL),
        (4, 2, 'free', 'active', '2025-01-01Z', NULL, 10),
        (5, 3, 'pro', 'expired', '2025-01-01Z', '2025-02-01Z', NULL)
    """,
    """
    INSERT INTO auth_sessions
        (id, user_id, token_hash, csrf_hash, created_at, last_seen_at, expires_at)
    VALUES
        (1, 1, 'dddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddd',
         'eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee',
         '2025-01-01Z', '2025-01-01Z', '2025-01-02Z')
    """,
    """
    INSERT INTO audit_logs
        (id, actor_user_id, action, entity_type, entity_id, created_at)
    VALUES
        (1, 4, 'legacy.action', 'store', '1', '2025-01-05T00:00:00Z')
    """,
)


def create_legacy_0001_database(engine):
    with engine.begin() as conn:
        for statement in (*LEGACY_0001_DDL, *LEGACY_SEED_SQL):
            conn.execute(text(statement))


def assert_legacy_backfill(engine):
    with engine.connect() as conn:
        assert conn.execute(text(
            "SELECT id, slug, is_public, is_published, logo_key, cover_key, "
            "contact_phone, contact_email, contact_instagram, contact_telegram, contact_website "
            "FROM stores ORDER BY id"
        )).all() == [
            (1, "ab-store-2", True, True, None, None, None, None, None, None, None),
            (2, "ab-store", False, True, None, None, None, None, None, None, None),
            (3, "x-store", True, True, None, None, None, None, None, None, None),
        ]
        assert conn.execute(text(
            "SELECT id, title, price_toman, is_active, sku, status "
            "FROM products ORDER BY id"
        )).all() == [
            (1, "Legacy Active", 100000, True, "DUP", "published"),
            (2, "Legacy Case Duplicate", 90000, True, None, "published"),
            (3, "Legacy Inactive Duplicate", 80000, False, None, "archived"),
            (4, "Legacy No SKU", 70000, True, None, "published"),
            (5, "Legacy Other Store SKU", 60000, True, "DUP", "published"),
            (6, "Legacy Inactive", 50000, False, None, "archived"),
        ]
        assert conn.execute(text(
            "SELECT id, store_id, plan, status, product_limit "
            "FROM subscriptions ORDER BY id"
        )).all() == [
            (1, 1, "free", "expired", 10),
            (2, 1, "free", "active", 10),
            (3, 1, "pro", "expired", None),
            (4, 2, "free", "active", 10),
            (5, 3, "pro", "expired", None),
        ]
        assert conn.execute(text(
            "SELECT id, product_id, storage_key, mime_type, size_bytes, sort_order "
            "FROM product_images ORDER BY id"
        )).all() == [
            (1, 1, "a" * 48 + ".webp", "image/webp", 1234, 0),
            (2, 5, "b" * 48 + ".webp", "image/webp", 2345, 0),
        ]
        assert conn.execute(text(
            "SELECT id, store_id, product_id, customer_email, message, status, seller_note "
            "FROM inquiries"
        )).one() == (
            1, 1, 1, "legacycust@example.com", "Legacy inquiry message", "new",
            "Legacy seller note",
        )
        assert conn.execute(text(
            "SELECT id, role, is_active FROM users ORDER BY id"
        )).all() == [
            (1, "seller", True), (2, "seller", True),
            (3, "seller", True), (4, "admin", True),
        ]
        assert conn.execute(text(
            "SELECT id, user_id, token_hash FROM auth_sessions"
        )).one() == (1, 1, "d" * 64)
        assert conn.execute(text(
            "SELECT id, actor_user_id, action, entity_type, entity_id FROM audit_logs"
        )).one() == (1, 4, "legacy.action", "store", "1")


def test_fresh_database_upgrade_check_and_downgrade_cycle():
    with temporary_database() as (db_url, engine):
        run_alembic(db_url, "upgrade", "head")
        assert current_revision(engine) == HEAD_REVISION
        assert APP_TABLES <= table_names(engine)
        assert_no_schema_drift(db_url)
        for table, column, expected in DEFAULT_CHECKS:
            assert column_default(engine, table, column) == expected, (table, column)
        for name in (
            "ck_users_role", "ck_stores_slug_len", "ck_products_price_positive",
            "ck_products_status", "ck_inquiries_status", "ck_subscriptions_plan",
            "ck_subscriptions_status", "ck_subscription_requests_plan",
            "ck_subscription_requests_kind", "ck_subscription_requests_status",
            "ck_subscription_requests_note_len", "ck_rate_limit_count",
        ):
            assert constraint_exists(engine, name), name
        for name in (
            "uq_products_store_sku", "uq_subscriptions_active_store",
            "uq_subscription_requests_pending_store",
            "ix_subscription_requests_store_id",
            "ix_subscription_requests_status_created",
            "ix_rate_limit_buckets_window_start",
            *STOREFRONT_INDEXES,
        ):
            assert index_exists(engine, name), name
        assert not constraint_exists(engine, "products_price_toman_check")

        # Repeating upgrade head is a safe no-op.
        run_alembic(db_url, "upgrade", "head")
        assert current_revision(engine) == HEAD_REVISION

        run_alembic(db_url, "downgrade", "0007_schema_defaults")
        assert current_revision(engine) == "0007_schema_defaults"
        for name in STOREFRONT_INDEXES:
            assert not index_exists(engine, name), name
        run_alembic(db_url, "upgrade", "head")
        assert current_revision(engine) == HEAD_REVISION
        for name in STOREFRONT_INDEXES:
            assert index_exists(engine, name), name

        run_alembic(db_url, "downgrade", "base")
        assert current_revision(engine) is None
        assert table_names(engine) == {"alembic_version"}

        run_alembic(db_url, "upgrade", "head")
        assert current_revision(engine) == HEAD_REVISION
        assert APP_TABLES <= table_names(engine)
        assert_no_schema_drift(db_url)
        for table, column, expected in DEFAULT_CHECKS:
            assert column_default(engine, table, column) == expected, (table, column)


def test_legacy_0001_database_upgrade_normalizes_backfills_and_preserves_data():
    with temporary_database() as (db_url, engine):
        create_legacy_0001_database(engine)
        run_alembic(db_url, "upgrade", "head")
        assert current_revision(engine) == HEAD_REVISION
        assert APP_TABLES <= table_names(engine)
        assert_no_schema_drift(db_url)

        expected_counts = {
            "users": 4, "categories": 1, "stores": 3, "products": 6,
            "product_images": 2, "inquiries": 1, "subscriptions": 5,
            "auth_sessions": 1, "audit_logs": 1, "rate_limit_buckets": 0,
            "subscription_requests": 0,
        }
        for table, count in expected_counts.items():
            assert row_count(engine, table) == count, table
        assert_legacy_backfill(engine)

        assert constraint_exists(engine, "ck_products_price_positive")
        assert not constraint_exists(engine, "products_price_toman_check")
        for table, column, expected in DEFAULT_CHECKS:
            assert column_default(engine, table, column) == expected, (table, column)

        # Omitted DB defaults fill raw inserts and the partial indexes protect invariants.
        with engine.begin() as conn:
            bucket = conn.execute(text(
                "INSERT INTO rate_limit_buckets (key, window_start) "
                "VALUES ('legacy-defaults', now()) "
                "RETURNING count, updated_at"
            )).one()
            assert bucket[0] == 0 and bucket[1] is not None
            request = conn.execute(text(
                "INSERT INTO subscription_requests (store_id) VALUES (1) "
                "RETURNING plan, kind, status, created_at"
            )).one()
            assert tuple(request[:3]) == ("pro", "upgrade", "pending")
            assert request[3] is not None
            conn.execute(text(
                "INSERT INTO subscription_requests (store_id, status) VALUES (1, 'rejected')"
            ))

        expect_integrity_error(engine, "INSERT INTO subscription_requests (store_id) VALUES (1)")
        expect_integrity_error(
            engine,
            "INSERT INTO subscription_requests (store_id, plan) VALUES (2, 'free')",
        )
        expect_integrity_error(
            engine,
            "INSERT INTO subscription_requests (store_id, kind) VALUES (2, 'other')",
        )
        expect_integrity_error(
            engine,
            "INSERT INTO subscription_requests (store_id, status) VALUES (2, 'unknown')",
        )
        expect_integrity_error(
            engine,
            "INSERT INTO subscription_requests (store_id, status, admin_note) "
            "VALUES (2, 'approved', repeat('x', 1001))",
        )
        expect_integrity_error(
            engine,
            "INSERT INTO stores (owner_user_id, name, slug, is_public, created_at) "
            "VALUES (4, 'Short Slug', 'ab', false, now())",
        )
        expect_integrity_error(
            engine,
            "INSERT INTO products (store_id, category_id, title, description, price_toman, "
            "is_available, is_active, created_at, updated_at) "
            "VALUES (1, 1, 'Zero Price', 'x', 0, true, true, now(), now())",
        )
        expect_integrity_error(
            engine,
            "INSERT INTO products (store_id, category_id, title, description, price_toman, sku, "
            "is_available, is_active, created_at, updated_at) "
            "VALUES (1, 1, 'Duplicate SKU', 'x', 1000, 'DUP', true, true, now(), now())",
        )
        expect_integrity_error(
            engine,
            "INSERT INTO products (store_id, category_id, title, description, price_toman, status, "
            "is_available, is_active, created_at, updated_at) "
            "VALUES (1, 1, 'Bad Status', 'x', 1000, 'invalid', true, true, now(), now())",
        )
        expect_integrity_error(
            engine,
            "INSERT INTO subscriptions (store_id, plan, status, starts_at) "
            "VALUES (1, 'free', 'active', now())",
        )
        expect_integrity_error(
            engine,
            "INSERT INTO subscriptions (store_id, plan, status, starts_at) "
            "VALUES (2, 'enterprise', 'active', now())",
        )
        expect_integrity_error(
            engine,
            "INSERT INTO subscriptions (store_id, plan, status, starts_at) "
            "VALUES (2, 'free', 'paused', now())",
        )
        expect_integrity_error(
            engine,
            "INSERT INTO inquiries (store_id, product_id, product_title_snapshot, "
            "product_price_snapshot_toman, customer_name, message, status, created_at) "
            "VALUES (1, 1, 'Title', 1000, 'Customer', 'Message', 'closed', now())",
        )
        expect_integrity_error(
            engine,
            "INSERT INTO users (full_name, password_hash, role, is_active, created_at) "
            "VALUES ('Bad Role', 'hash', 'owner', true, now())",
        )

        # Downgrade to 0001 keeps core data and drops only later columns/constraints;
        # re-upgrade restores constraints and backfills from legacy flags again.
        core_counts = {
            table: row_count(engine, table)
            for table in (
                "users", "categories", "stores", "products", "product_images",
                "inquiries", "subscriptions", "auth_sessions", "audit_logs",
            )
        }
        run_alembic(db_url, "downgrade", "0001_initial")
        assert current_revision(engine) == "0001_initial"
        assert not column_exists(engine, "stores", "is_published")
        assert not column_exists(engine, "products", "status")
        assert not constraint_exists(engine, "ck_stores_slug_len")
        assert index_exists(engine, "ix_stores_slug")
        for table, count in core_counts.items():
            assert row_count(engine, table) == count, table

        run_alembic(db_url, "upgrade", "head")
        assert current_revision(engine) == HEAD_REVISION
        assert_no_schema_drift(db_url)
        for table, count in core_counts.items():
            assert row_count(engine, table) == count, table
        assert_legacy_backfill(engine)


def test_existing_0006_database_upgrade_restores_defaults_and_drops_legacy_check():
    with temporary_database() as (db_url, engine):
        run_alembic(db_url, "upgrade", "0006_subscription_requests")
        assert current_revision(engine) == "0006_subscription_requests"

        # Simulate an existing 0006 database with missing defaults and the old duplicate check.
        with engine.begin() as conn:
            for table, column in (
                ("rate_limit_buckets", "count"),
                ("rate_limit_buckets", "updated_at"),
                ("subscription_requests", "plan"),
                ("subscription_requests", "kind"),
                ("subscription_requests", "status"),
                ("subscription_requests", "created_at"),
            ):
                conn.execute(text(f"ALTER TABLE {table} ALTER COLUMN {column} DROP DEFAULT"))
            conn.execute(text(
                "ALTER TABLE products ADD CONSTRAINT products_price_toman_check "
                "CHECK (price_toman > 0)"
            ))
            conn.execute(text(
                "INSERT INTO categories (id, slug, name_fa) VALUES (1, 'existing-cat', 'دسته')"
            ))
            conn.execute(text(
                "INSERT INTO users (id, full_name, instagram_handle, email, password_hash, "
                "role, is_active, created_at) VALUES "
                "(1, 'Existing Seller', 'existing_seller', 'seller@example.com', 'hash', "
                "'seller', true, now()), "
                "(2, 'Existing Admin', NULL, 'admin@example.com', 'hash', 'admin', true, now())"
            ))
            conn.execute(text(
                "INSERT INTO stores (id, owner_user_id, name, slug, description, "
                "primary_category_id, logo_key, cover_key, contact_phone, contact_email, "
                "contact_instagram, contact_telegram, contact_website, is_public, is_published, "
                "onboarding_completed_at, created_at) VALUES "
                "(1, 1, 'Existing Store', 'existing-store', 'desc', 1, "
                "'logo.webp', 'cover.webp', '09120000000', 'store@example.com', "
                "'store_ig', 'store_tg', 'https://example.com', true, true, now(), now())"
            ))
            conn.execute(text(
                "INSERT INTO products (id, store_id, category_id, title, description, "
                "price_toman, sku, is_available, is_active, status, created_at, updated_at) "
                "VALUES (1, 1, 1, 'Existing Product', 'desc', 123000, 'EXIST', true, true, "
                "'published', now(), now()), "
                "(2, 1, 1, 'Existing Draft', 'desc', 456000, 'DRAFT', true, true, "
                "'draft', now(), now())"
            ))
            conn.execute(text(
                "INSERT INTO product_images (id, product_id, storage_key, mime_type, "
                "size_bytes, sort_order) VALUES "
                "(1, 1, 'cccccccccccccccccccccccccccccccccccccccccccccccc.webp', "
                "'image/webp', 4321, 0)"
            ))
            conn.execute(text(
                "INSERT INTO inquiries (id, store_id, product_id, product_title_snapshot, "
                "product_price_snapshot_toman, customer_name, customer_email, message, status, "
                "created_at) VALUES (1, 1, 1, 'Existing Product', 123000, 'Existing Customer', "
                "'customer@example.com', 'Existing inquiry', 'answered', now())"
            ))
            conn.execute(text(
                "INSERT INTO subscriptions (id, store_id, plan, status, starts_at, ends_at, "
                "product_limit) VALUES "
                "(1, 1, 'free', 'active', now(), NULL, 10), "
                "(2, 1, 'pro', 'expired', now(), now(), NULL)"
            ))
            conn.execute(text(
                "INSERT INTO auth_sessions (id, user_id, token_hash, csrf_hash, created_at, "
                "last_seen_at, expires_at) VALUES "
                "(1, 1, repeat('f', 64), repeat('1', 64), now(), now(), now() + interval '1 day')"
            ))
            conn.execute(text(
                "INSERT INTO audit_logs (id, actor_user_id, action, entity_type, entity_id, "
                "created_at) VALUES (1, 2, 'existing.action', 'store', '1', now())"
            ))
            conn.execute(text(
                "INSERT INTO rate_limit_buckets (key, window_start, count, updated_at) "
                "VALUES ('existing:bucket', now(), 5, now())"
            ))
            conn.execute(text(
                "INSERT INTO subscription_requests (id, store_id, plan, kind, status, "
                "admin_note, created_at) VALUES "
                "(1, 1, 'pro', 'upgrade', 'pending', 'existing note', now())"
            ))

        assert column_default(engine, "rate_limit_buckets", "count") is None
        assert constraint_exists(engine, "products_price_toman_check")

        run_alembic(db_url, "upgrade", "head")
        assert current_revision(engine) == HEAD_REVISION
        assert_no_schema_drift(db_url)
        for table, column, expected in DEFAULT_CHECKS:
            assert column_default(engine, table, column) == expected, (table, column)
        assert not constraint_exists(engine, "products_price_toman_check")
        assert constraint_exists(engine, "ck_products_price_positive")
        for name in STOREFRONT_INDEXES:
            assert index_exists(engine, name), name

        assert {
            table: row_count(engine, table)
            for table in (
                "users", "categories", "stores", "products", "product_images",
                "inquiries", "subscriptions", "auth_sessions", "audit_logs",
                "rate_limit_buckets", "subscription_requests",
            )
        } == {
            "users": 2, "categories": 1, "stores": 1, "products": 2,
            "product_images": 1, "inquiries": 1, "subscriptions": 2,
            "auth_sessions": 1, "audit_logs": 1, "rate_limit_buckets": 1,
            "subscription_requests": 1,
        }
        with engine.connect() as conn:
            assert conn.execute(text(
                "SELECT name, slug, logo_key, cover_key, contact_phone, contact_email, "
                "contact_instagram, contact_telegram, contact_website, is_public, is_published "
                "FROM stores"
            )).one() == (
                "Existing Store", "existing-store", "logo.webp", "cover.webp",
                "09120000000", "store@example.com", "store_ig", "store_tg",
                "https://example.com", True, True,
            )
            assert conn.execute(text(
                "SELECT id, title, sku, status, is_active FROM products ORDER BY id"
            )).all() == [
                (1, "Existing Product", "EXIST", "published", True),
                (2, "Existing Draft", "DRAFT", "draft", True),
            ]
            assert conn.execute(text(
                "SELECT plan, kind, status, admin_note, reviewed_at FROM subscription_requests"
            )).one() == ("pro", "upgrade", "pending", "existing note", None)
            assert conn.execute(text(
                "SELECT count, updated_at IS NOT NULL FROM rate_limit_buckets"
            )).one() == (5, True)

        # 0007 downgrade/re-upgrade keeps rows and restores only the defaults.
        run_alembic(db_url, "downgrade", "0006_subscription_requests")
        assert current_revision(engine) == "0006_subscription_requests"
        for table, column, _expected in DEFAULT_CHECKS[:6]:
            assert column_default(engine, table, column) is None, (table, column)
        assert row_count(engine, "subscription_requests") == 1
        assert row_count(engine, "rate_limit_buckets") == 1
        assert not constraint_exists(engine, "products_price_toman_check")
        for name in STOREFRONT_INDEXES:
            assert not index_exists(engine, name), name

        run_alembic(db_url, "upgrade", "head")
        assert current_revision(engine) == HEAD_REVISION
        assert_no_schema_drift(db_url)
        for table, column, expected in DEFAULT_CHECKS:
            assert column_default(engine, table, column) == expected, (table, column)
        for name in STOREFRONT_INDEXES:
            assert index_exists(engine, name), name
        assert row_count(engine, "subscription_requests") == 1
        assert row_count(engine, "rate_limit_buckets") == 1
