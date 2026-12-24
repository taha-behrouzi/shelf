import os
import shutil
from pathlib import Path

os.environ["MEDIA_ROOT"] = "/tmp/shelf_test_media"
os.environ["PUBLIC_BASE_URL"] = "http://testserver"
os.environ.setdefault("APP_SECRET_KEY", "test-secret-key-that-is-long-enough-1234567890")

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from app.db import engine, SessionLocal
from app.main import app, MEDIA, CATEGORIES
from app.models import Category

TEST_TABLES = (
    "audit_logs, auth_sessions, rate_limit_buckets, inquiries, "
    "product_images, products, subscription_requests, subscriptions, stores, users"
)


@pytest.fixture(scope="session", autouse=True)
def schema():
    from app.db import Base
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    with SessionLocal() as db:
        for slug, name in CATEGORIES:
            if not db.query(Category).filter_by(slug=slug).first():
                db.add(Category(slug=slug, name_fa=name))
        db.commit()
    yield
    Base.metadata.drop_all(bind=engine)
    shutil.rmtree("/tmp/shelf_test_media", ignore_errors=True)


@pytest.fixture(autouse=True)
def clean_state():
    with engine.begin() as conn:
        conn.execute(text(f"TRUNCATE {TEST_TABLES} RESTART IDENTITY CASCADE"))
    shutil.rmtree("/tmp/shelf_test_media", ignore_errors=True)
    MEDIA.mkdir(parents=True, exist_ok=True)
    yield


@pytest.fixture
def client():
    with TestClient(app) as c:
        yield c
