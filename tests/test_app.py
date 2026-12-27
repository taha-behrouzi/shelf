import io
import os
import re
import subprocess
import sys
from contextlib import contextmanager
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path

from PIL import Image
from fastapi.testclient import TestClient
from sqlalchemy import event, func, select
from sqlalchemy.orm import joinedload
from starlette.requests import Request

import pytest

from app.config import settings
from app.db import SessionLocal, engine
from app.localization import (
    format_jalali_date, format_jalali_datetime, format_jalali_time, format_number,
    format_toman, gregorian_to_jalali, jalali_to_gregorian, normalize_digits,
    parse_localized_int, persian_digits,
)
from app.main import (
    MAX_REQUEST_BYTES, MEDIA, active_subscription, canonical_origin, client_ip,
    pagination_items,
)
from app.models import (
    AuditLog, AuthSession, Category, Inquiry, Product, ProductImage, RateLimitBucket,
    Store, Subscription, SubscriptionRequest, User
)
from app.security import csrf_valid, hash_password, session_csrf_valid, valid_signed_csrf, verify_password

ORIGIN = "http://testserver"


def headers(origin=ORIGIN):
    return {"Origin": origin}


def csrf_from(html):
    match = re.search(r'name="csrf" value="([^"]+)"', html)
    assert match, "CSRF input not found"
    return match.group(1)


def signup(client, handle="seller1", store="Store One", password="Password123!"):
    page = client.get("/signup")
    token = csrf_from(page.text)
    return client.post(
        "/signup",
        data={
            "full_name": "Test Seller", "instagram_handle": handle, "store_name": store,
            "password": password, "password_confirm": password, "csrf": token, "website": "",
        },
        headers=headers(),
        follow_redirects=False,
    )


def category_id():
    with SessionLocal() as db:
        return db.scalar(select(Category.id).order_by(Category.id))


def onboard(client, slug="store-one", name="Store One"):
    page = client.get("/seller/onboarding")
    token = csrf_from(page.text)
    return client.post(
        "/seller/onboarding",
        data={
            "name": name, "description": "Test store", "slug": slug,
            "category_id": str(category_id()), "csrf": token,
        },
        headers=headers(),
        follow_redirects=False,
    )


def png_bytes(size=(64, 64)):
    buf = io.BytesIO()
    Image.new("RGB", size, (220, 40, 40)).save(buf, format="PNG")
    return buf.getvalue()


def create_product(
    client, title="Test Product", sku="SKU-1", content=None, filename="photo.png",
    status=None, count=1,
):
    page = client.get("/seller/products/new")
    token = csrf_from(page.text)
    if count == 1:
        files = [("images", (filename, content if content is not None else png_bytes(), "image/png"))]
    else:
        files = [
            (
                "images",
                (
                    f"photo{i + 1}.png",
                    content if content is not None else png_bytes((72 + i, 72 + i)),
                    "image/png",
                ),
            )
            for i in range(count)
        ]
    data = {
        "title": title, "description": "Test description", "price_toman": "120000",
        "category_id": str(category_id()), "sku": sku, "is_available": "true", "csrf": token,
    }
    if status is not None:
        data["status"] = status
    return client.post(
        "/seller/products/new",
        data=data,
        files=files,
        headers=headers(),
        follow_redirects=False,
    )


def add_product(
    store_id, cat_id, title, *, price=120000, available=True, status="published",
    active=True, description="Test description", created_at=None,
):
    with SessionLocal() as db:
        product = Product(
            store_id=store_id, category_id=cat_id, title=title, description=description,
            price_toman=price, status=status, is_active=active, is_available=available,
            created_at=created_at or datetime.now(timezone.utc),
        )
        db.add(product)
        db.commit()
        return product.id


def test_health_public_pages_and_security_headers(client):
    r = client.get("/healthz")
    assert r.status_code == 200
    assert r.json() == {"status": "ok", "database": "ok"}
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["x-frame-options"] == "DENY"
    assert r.headers["x-request-id"]

    r = client.get("/health")
    assert r.status_code == 200
    assert r.json() == {"status": "ok", "database": "ok"}

    home = client.get("/")
    assert home.status_code == 200
    assert "شلف" in home.text
    for path in ("/catalog", "/signup", "/login", "/privacy", "/terms", "/static/style.css"):
        assert client.get(path).status_code == 200
    assert "متن نمونه" not in client.get("/privacy").text
    signup_page = client.get("/signup").text
    assert 'name="csrf"' in signup_page and 'name="website"' in signup_page


def test_e2e_seller_product_inquiry_and_admin_plan(client):
    r = signup(client)
    assert r.status_code == 303 and r.headers["location"] == "/seller/onboarding"
    assert onboard(client).status_code == 303
    assert client.get("/seller/dashboard").status_code == 200

    r = create_product(client, sku="SKU-E2E")
    assert r.status_code == 303 and r.headers["location"] == "/seller/products"
    with SessionLocal() as db:
        product = db.scalar(select(Product))
        image = db.scalar(select(ProductImage))
        store = db.scalar(select(Store))
        assert product and image and store
        product_id, key, slug = product.id, image.storage_key, store.slug
    assert (MEDIA / key).is_file()
    assert client.get(f"/{slug}").status_code == 200
    product_path = f"/{slug}/p/{product_id}"
    with client.__class__(client.app, base_url=ORIGIN) as customer:
        product_page = customer.get(product_path)
        assert product_page.status_code == 200 and "Test Product" in product_page.text
        anon = csrf_from(product_page.text)
        r = customer.post(
            f"{product_path}/inquire",
            data={
                "name": "No Contact", "instagram": "@", "phone": "", "email": "",
                "message": "Hello", "website": "", "csrf": anon,
            },
            headers=headers(),
            follow_redirects=False,
        )
        assert r.status_code == 400
        r = customer.post(
            f"{product_path}/inquire",
            data={
                "name": "Customer", "instagram": "@customer", "phone": "09120000000",
                "email": "customer@example.com", "message": "Is this available?",
                "website": "", "csrf": anon,
            },
            headers=headers(),
            follow_redirects=False,
        )
        assert r.status_code == 303 and "sent=1" in r.headers["location"]
    assert "Test Product" in client.get("/catalog?q=Test").text
    assert "Test Product" in client.get(f"/catalog?category=jewelry&availability=available&min_price=100000&max_price=200000").text
    media = client.get(f"/media/{key}")
    assert media.status_code == 200 and media.headers["content-type"] == "image/webp"
    with SessionLocal() as db:
        inq = db.scalar(select(Inquiry))
        assert inq and inq.customer_email == "customer@example.com"
        inq_id = inq.id
    inbox = client.get("/seller/inquiries")
    assert inbox.status_code == 200 and "Is this available?" in inbox.text
    auth_csrf = csrf_from(inbox.text)
    r = client.post(
        f"/seller/inquiries/{inq_id}",
        data={"status": "answered", "seller_note": "Yes", "csrf": auth_csrf},
        headers=headers(),
        follow_redirects=False,
    )
    assert r.status_code == 303
    with SessionLocal() as db:
        inquiry = db.get(Inquiry, inq_id)
        assert inquiry is not None
        assert inquiry.status == "answered"

    # Create admin directly and verify admin plan flow + audit log.
    with SessionLocal() as db:
        db.add(User(
            full_name="Admin", email="admin@example.com",
            password_hash=hash_password("AdminPassword123!"), role="admin", is_active=True,
        ))
        db.commit()
    with client.__class__(client.app, base_url=ORIGIN) as admin_client:
        login_page = admin_client.get("/login")
        login_csrf = csrf_from(login_page.text)
        r = admin_client.post(
            "/login",
            data={"identifier": "admin@example.com", "password": "AdminPassword123!", "csrf": login_csrf, "website": ""},
            headers=headers(),
            follow_redirects=False,
        )
        assert r.status_code == 303 and r.headers["location"] == "/admin"
        admin_page = admin_client.get("/admin")
        assert admin_page.status_code == 200
        admin_csrf = csrf_from(admin_page.text)
        r = admin_client.post(
            f"/admin/stores/{store.id}/plan",
            data={"plan": "pro", "ends_at": "2030-01-01T00:00:00", "csrf": admin_csrf},
            headers=headers(),
            follow_redirects=False,
        )
        assert r.status_code == 303
        with SessionLocal() as db:
            subs = db.scalars(select(Subscription).where(Subscription.store_id == store.id).order_by(Subscription.id)).all()
            assert [s.status for s in subs] == ["expired", "active"]
            assert subs[-1].plan == "pro"
            assert db.scalar(select(AuditLog).where(AuditLog.action == "subscription.changed"))
            # Expired pro transitions idempotently to free under store lock.
            subs[-1].ends_at = datetime(2020, 1, 1, tzinfo=timezone.utc)
            db.commit()
            active_subscription(db, store)
            active = db.scalars(select(Subscription).where(
                Subscription.store_id == store.id, Subscription.status == "active"
            )).all()
            assert len(active) == 1 and active[0].plan == "free"


def test_csrf_origin_honeypot_and_login_rate_limit(client):
    token = csrf_from(client.get("/signup").text)
    payload = {
        "full_name": "Test Seller", "instagram_handle": "sellerx", "store_name": "Store X",
        "password": "Password123!", "password_confirm": "Password123!", "website": "",
    }
    assert client.post("/signup", data={**payload, "csrf": "bad"}, headers=headers()).status_code == 403
    assert client.post("/signup", data={**payload, "csrf": token}, headers=headers("http://evil.example")).status_code == 403
    assert client.post("/signup", data={**payload, "csrf": token, "website": "spam"}, headers=headers()).status_code == 403
    assert client.post("/signup", data={**payload, "csrf": token}, headers=headers(), follow_redirects=False).status_code == 303

    login_tokens = re.findall(r'name="csrf" value="([^"]+)"', client.get("/login").text)
    login_token = login_tokens[-1]
    statuses = []
    for _ in range(6):
        r = client.post(
            "/login",
            data={"identifier": "sellerx", "password": "wrong-password", "csrf": login_token, "website": ""},
            headers=headers(),
            follow_redirects=False,
        )
        statuses.append(r.status_code)
    assert statuses[:5] == [200] * 5
    assert statuses[5] == 429


def test_cross_tenant_upload_spoofing_sku_and_media_cleanup(client):
    assert signup(client, handle="seller1", store="Store One").status_code == 303
    assert onboard(client, slug="store-one", name="Store One").status_code == 303
    assert create_product(client, title="First", sku="DUP").status_code == 303
    assert create_product(client, title="Second", sku="DUP").status_code == 200
    with SessionLocal() as db:
        assert db.scalar(select(Product).where(Product.is_active == True)) is not None
        assert len(db.scalars(select(Product)).all()) == 1
        first = db.scalar(select(Product))
        first_image = db.scalar(select(ProductImage))
        assert first is not None and first_image is not None
        first_id, first_key = first.id, first_image.storage_key

    r = create_product(client, title="Bad Upload", sku="BAD", content=b"not an image", filename="spoof.jpg")
    assert r.status_code == 200 and "فایل تصویر معتبر نیست" in r.text
    with SessionLocal() as db:
        assert db.scalar(select(Product).where(Product.title == "Bad Upload")) is None
    assert client.get("/media/not-a-valid-key").status_code == 404
    assert client.get("/media/../main.py").status_code == 404

    with client.__class__(client.app, base_url=ORIGIN) as other:
        assert signup(other, handle="seller2", store="Store Two").status_code == 303
        assert onboard(other, slug="store-two", name="Store Two").status_code == 303
        other_csrf = csrf_from(other.get("/seller/products").text)
        r = other.post(
            f"/seller/products/{first_id}/delete",
            data={"csrf": other_csrf},
            headers=headers(),
            follow_redirects=False,
        )
        assert r.status_code == 404
        assert client.get("/healthz").status_code == 200

    # Owner can delete product and its media file is removed.
    seller_csrf = csrf_from(client.get("/seller/products").text)
    r = client.post(
        f"/seller/products/{first_id}/delete",
        data={"csrf": seller_csrf},
        headers=headers(),
        follow_redirects=False,
    )
    assert r.status_code == 303
    assert not (MEDIA / first_key).exists()
    with SessionLocal() as db:
        assert db.scalar(select(ProductImage).where(ProductImage.storage_key == first_key)) is None

    # Orphan cleanup command.
    orphan = MEDIA / ("a" * 48 + ".webp")
    orphan.write_bytes(b"orphan")
    from app.cli import cleanup_media
    cleanup_media(dry_run=False)
    assert not orphan.exists()


def test_invalid_session_cookie_is_rejected(client):
    client.cookies.set("shelf_session", "invalid-token", path="/")
    r = client.get("/seller/dashboard", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/login"


def test_store_logo_cover_lifecycle(client):
    assert signup(client, handle="sellermedia", store="Store Media").status_code == 303
    assert onboard(client, slug="store-media", name="Store Media").status_code == 303
    csrf = csrf_from(client.get("/seller/dashboard").text)
    r = client.post(
        "/seller/store/media",
        data={"csrf": csrf, "remove_logo": "false", "remove_cover": "false"},
        files={
            "logo": ("logo.png", png_bytes(), "image/png"),
            "cover": ("cover.png", png_bytes(), "image/png"),
        },
        headers=headers(),
        follow_redirects=False,
    )
    assert r.status_code == 303
    with SessionLocal() as db:
        store = db.scalar(select(Store))
        assert store is not None
        logo_key, cover_key = store.logo_key, store.cover_key
    assert logo_key and cover_key and (MEDIA / logo_key).is_file() and (MEDIA / cover_key).is_file()
    public = client.get("/store-media").text
    assert f"/media/{logo_key}" in public and f"/media/{cover_key}" in public
    csrf = csrf_from(client.get("/seller/dashboard").text)
    r = client.post(
        "/seller/store/media",
        data={"csrf": csrf, "remove_logo": "false", "remove_cover": "true"},
        files={"logo": ("newlogo.png", png_bytes(), "image/png")},
        headers=headers(),
        follow_redirects=False,
    )
    assert r.status_code == 303
    with SessionLocal() as db:
        store = db.scalar(select(Store))
        assert store is not None
        new_logo, new_cover = store.logo_key, store.cover_key
    assert new_logo and new_logo != logo_key and (MEDIA / new_logo).is_file()
    assert not (MEDIA / logo_key).exists()
    assert new_cover is None and not (MEDIA / cover_key).exists()


def test_store_media_validation_error_preserves_dashboard_context(client):
    assert signup(client, handle="mediadash", store="Media Dashboard").status_code == 303
    assert onboard(client, slug="media-dashboard", name="Media Dashboard").status_code == 303
    assert create_product(client, title="Dashboard Product", sku="DASH-1").status_code == 303
    with SessionLocal() as db:
        product = db.scalar(select(Product).where(Product.sku == "DASH-1"))
        assert product is not None
        product_id = product.id
        store = db.get(Store, product.store_id)
        assert store is not None
        active = db.scalar(select(Subscription).where(
            Subscription.store_id == store.id, Subscription.status == "active"
        ))
        if active is None:
            db.add(Subscription(
                store_id=store.id, plan="pro", status="active",
                starts_at=datetime.now(timezone.utc),
                ends_at=datetime.now(timezone.utc) + timedelta(days=30),
            ))
        else:
            active.plan = "pro"
            active.ends_at = datetime.now(timezone.utc) + timedelta(days=30)
        db.commit()
    with client.__class__(client.app, base_url=ORIGIN, client=("203.0.113.20", 50000)) as guest:
        page = guest.get(f"/media-dashboard/p/{product_id}")
        assert page.status_code == 200
        token = csrf_from(page.text)
        r = guest.post(
            f"/media-dashboard/p/{product_id}/inquire",
            data={
                "name": "Dashboard Customer", "instagram": "", "phone": "09120000000",
                "email": "", "message": "Is it available?", "website": "", "csrf": token,
            },
            headers=headers(), follow_redirects=False,
        )
        assert r.status_code == 303
    token = csrf_from(client.get("/seller/dashboard").text)
    r = client.post(
        "/seller/store/media",
        data={"csrf": token, "remove_logo": "false", "remove_cover": "false"},
        files={"logo": ("logo.png", png_bytes(), "image/png")},
        headers=headers(), follow_redirects=False,
    )
    assert r.status_code == 303
    with SessionLocal() as db:
        store = db.scalar(select(Store).where(Store.slug == "media-dashboard"))
        assert store is not None and store.logo_key is not None and store.cover_key is None
        logo_key = store.logo_key

    def assert_dashboard_context(html):
        for expected in (
            "پنل فروشنده", "Test Seller", "<b>حرفه‌ای</b>", "محصولات فعال نامحدود",
            "Dashboard Customer", "Dashboard Product", 'href="/media-dashboard"',
            "مشاهده ویترین", f'src="/media/{logo_key}"',
        ):
            assert expected in html, expected
        assert re.search(r'<b>۱\s*<span class="stat-divider">/</span>\s*نامحدود</b>', html)
        assert "هنوز درخواستی ثبت نشده است" not in html

    r = client.post(
        "/seller/store/media",
        data={"csrf": token, "remove_logo": "false", "remove_cover": "false"},
        files={"logo": ("logo.png", b"not an image", "image/png")},
        headers=headers(),
    )
    assert r.status_code == 200 and "فایل تصویر معتبر نیست." in r.text
    assert_dashboard_context(r.text)

    gif = io.BytesIO()
    Image.new("RGB", (16, 16), (0, 200, 0)).save(gif, format="GIF")
    r = client.post(
        "/seller/store/media",
        data={"csrf": token, "remove_logo": "false", "remove_cover": "false"},
        files={"logo": ("anim.gif", gif.getvalue(), "image/gif")},
        headers=headers(),
    )
    assert r.status_code == 200 and "نوع فایل تصویر مجاز نیست." in r.text
    assert_dashboard_context(r.text)
    with SessionLocal() as db:
        store = db.scalar(select(Store).where(Store.slug == "media-dashboard"))
        assert store is not None and store.logo_key == logo_key and store.cover_key is None
    assert (MEDIA / logo_key).is_file()


@contextmanager
def captured_sql_queries():
    statements = []

    def capture(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    event.listen(engine, "before_cursor_execute", capture)
    try:
        yield statements
    finally:
        event.remove(engine, "before_cursor_execute", capture)


def test_xss_escaping_and_sql_injection_search(client):
    assert signup(client, handle="sellerxss", store="Store XSS").status_code == 303
    assert onboard(client, slug="store-xss", name="Store XSS").status_code == 303
    r = create_product(client, title="<script>alert(1)</script>", sku="XSS-1")
    assert r.status_code == 303
    page = client.get("/catalog").text
    assert "<script>alert(1)</script>" not in page
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in page
    r = client.get("/catalog?q=' OR 1=1 --")
    assert r.status_code == 200 and "محصولی پیدا نشد" in r.text


def test_create_admin_cli_is_one_time(monkeypatch):
    from app import cli
    answers = iter(["admin@example.com", "AdminPassword123!", "AdminPassword123!"])
    monkeypatch.setattr("builtins.input", lambda *_: next(answers))
    monkeypatch.setattr(cli, "getpass", lambda *_: next(answers))
    cli.create_admin()
    with SessionLocal() as db:
        admin = db.scalar(select(User).where(User.role == "admin"))
        assert admin and admin.email == "admin@example.com"
    answers = iter(["second@example.com", "AdminPassword123!", "AdminPassword123!"])
    monkeypatch.setattr("builtins.input", lambda *_: next(answers))
    monkeypatch.setattr(cli, "getpass", lambda *_: next(answers))
    with pytest.raises(SystemExit):
        cli.create_admin()


def make_admin(email="admin2@example.com", password="AdminPassword123!"):
    with SessionLocal() as db:
        admin = User(
            full_name="Shelf Admin", email=email,
            password_hash=hash_password(password), role="admin", is_active=True,
        )
        db.add(admin)
        db.commit()
        return admin.id


def login_as(app, identifier, password):
    c = TestClient(app, base_url=ORIGIN)
    c.__enter__()
    token = csrf_from(c.get("/login").text)
    r = c.post(
        "/login",
        data={"identifier": identifier, "password": password, "csrf": token, "website": ""},
        headers=headers(),
        follow_redirects=False,
    )
    assert r.status_code == 303, (r.status_code, r.text[:300])
    return c


def test_admin_panel_overview_stores_filters_detail_visibility_and_audit(client):
    assert signup(client, handle="sellerone", store="Store One").status_code == 303
    assert onboard(client, slug="store-one", name="Store One").status_code == 303
    assert create_product(client, title="Admin Seen Product", sku="ADM-1").status_code == 303
    with client.__class__(client.app, base_url=ORIGIN) as seller2:
        assert signup(seller2, handle="sellertwo", store="Store Two").status_code == 303
        assert onboard(seller2, slug="store-two", name="Store Two").status_code == 303
    with client.__class__(client.app, base_url=ORIGIN) as pending:
        assert signup(pending, handle="sellerthree", store="Pending Store").status_code == 303
    with SessionLocal() as db:
        stores = {s.slug: s for s in db.scalars(select(Store)).all()}
        store_one_id, store_two_id, pending_id = (
            stores["store-one"].id, stores["store-two"].id, stores["pending-store"].id
        )
    admin_id = make_admin("adminpanel@example.com")
    admin = login_as(client.app, "adminpanel@example.com", "AdminPassword123!")
    try:
        overview = admin.get("/admin")
        assert overview.status_code == 200
        for text in ("نمای کلی", "فروشگاه‌ها", "کاربران", "Store One", "Store Two", "Pending Store"):
            assert text in overview.text

        stores_page = admin.get("/admin/stores")
        assert stores_page.status_code == 200
        for text in ("Store One", "Store Two", "Pending Store"):
            assert text in stores_page.text
        assert "store-two" not in admin.get("/admin/stores?q=store-one").text
        assert "Pending Store" in admin.get("/admin/stores?onboarding=pending").text
        assert "Store One" not in admin.get("/admin/stores?onboarding=pending").text
        assert "Pending Store" in admin.get("/admin/stores?visibility=hidden").text
        assert "Store One" not in admin.get("/admin/stores?visibility=hidden").text

        detail = admin.get(f"/admin/stores/{store_one_id}")
        assert detail.status_code == 200
        for text in ("Store One", "Admin Seen Product", "sellerone", "مدیریت پلن"):
            assert text in detail.text
        assert admin.get("/admin/stores/999999").status_code == 404

        token = csrf_from(stores_page.text)
        r = admin.post(
            f"/admin/stores/{store_one_id}/plan",
            data={
                "plan": "pro", "ends_at": "2031-02-03T04:05", "csrf": token,
                "next": f"/admin/stores/{store_one_id}",
            },
            headers=headers(), follow_redirects=False,
        )
        assert r.status_code == 303 and r.headers["location"] == f"/admin/stores/{store_one_id}?ok=plan"
        detail_after = admin.get(r.headers["location"])
        assert "پلن فروشگاه به‌روزرسانی شد." in detail_after.text
        assert "Store One" in admin.get("/admin/stores?plan=pro").text
        assert "Store Two" not in admin.get("/admin/stores?plan=pro").text

        # Existing admin plan endpoint remains compatible without next.
        r = admin.post(
            f"/admin/stores/{store_two_id}/plan",
            data={"plan": "free", "ends_at": "", "csrf": token},
            headers=headers(), follow_redirects=False,
        )
        assert r.status_code == 303 and r.headers["location"] == "/admin"

        # Invalid plan inputs are rejected and CSRF is enforced.
        assert admin.post(
            f"/admin/stores/{store_one_id}/plan",
            data={"plan": "pro", "ends_at": "2000-01-01T00:00", "csrf": token},
            headers=headers(),
        ).status_code == 400
        assert admin.post(
            f"/admin/stores/{store_one_id}/plan",
            data={"plan": "enterprise", "ends_at": "", "csrf": token},
            headers=headers(),
        ).status_code == 400
        assert admin.post(
            f"/admin/stores/{store_one_id}/plan",
            data={"plan": "free", "ends_at": "", "csrf": "bad"},
            headers=headers(),
        ).status_code == 403
        assert admin.post(
            f"/admin/stores/{store_one_id}/visibility",
            data={"action": "hide", "csrf": "bad"},
            headers=headers(),
        ).status_code == 403

        # Hide/store visibility controls public catalog and storefront access.
        r = admin.post(
            f"/admin/stores/{store_one_id}/visibility",
            data={"action": "hide", "csrf": token, "next": "/admin/stores"},
            headers=headers(), follow_redirects=False,
        )
        assert r.status_code == 303 and r.headers["location"] == "/admin/stores?ok=visibility"
        assert client.get("/store-one").status_code == 404
        assert "Admin Seen Product" not in client.get("/catalog").text
        with SessionLocal() as db:
            hidden_store = db.get(Store, store_one_id)
            assert hidden_store is not None
            assert hidden_store.is_public is False
        r = admin.post(
            f"/admin/stores/{store_one_id}/visibility",
            data={"action": "show", "csrf": token, "next": f"/admin/stores/{store_one_id}"},
            headers=headers(), follow_redirects=False,
        )
        assert r.status_code == 303 and r.headers["location"] == f"/admin/stores/{store_one_id}?ok=visibility"
        assert client.get("/store-one").status_code == 200
        assert "Admin Seen Product" in client.get("/catalog").text
        r = admin.post(
            f"/admin/stores/{pending_id}/visibility",
            data={"action": "show", "csrf": token},
            headers=headers(),
        )
        assert r.status_code == 409

        audit_page = admin.get("/admin/audit")
        assert audit_page.status_code == 200
        assert "subscription.changed" in audit_page.text
        assert "store.visibility_changed" in audit_page.text
        filtered = admin.get("/admin/audit?action=subscription.changed")
        assert filtered.status_code == 200
        filtered_rows = filtered.text.split("<tbody>")[1].split("</tbody>")[0]
        assert "subscription.changed" in filtered_rows
        assert "store.visibility_changed" not in filtered_rows
        with SessionLocal() as db:
            assert db.scalar(select(func.count(AuditLog.id)).where(
                AuditLog.action == "store.visibility_changed"
            )) == 2
            assert db.scalar(select(AuditLog.actor_user_id).where(
                AuditLog.action == "subscription.changed"
            ).order_by(AuditLog.id.desc())) == admin_id
    finally:
        admin.__exit__(None, None, None)


def test_admin_user_management_account_security_and_permissions(client):
    assert signup(client, handle="usermgmt", store="Managed Store").status_code == 303
    assert onboard(client, slug="managed-store", name="Managed Store").status_code == 303
    with SessionLocal() as db:
        seller = db.scalar(select(User).where(User.instagram_handle == "usermgmt"))
        assert seller is not None
        seller_id = seller.id
        store_id = db.scalar(select(Store.id).where(Store.owner_user_id == seller_id))
    admin_id = make_admin("secureadmin@example.com")
    admin = login_as(client.app, "secureadmin@example.com", "AdminPassword123!")
    second_admin = login_as(client.app, "secureadmin@example.com", "AdminPassword123!")
    try:
        # Permission boundaries.
        with TestClient(client.app, base_url=ORIGIN) as anon:
            r = anon.get("/admin/users", follow_redirects=False)
            assert r.status_code == 303 and r.headers["location"] == "/login"
        for path in ("/admin", "/admin/stores", "/admin/users", "/admin/audit", "/admin/account"):
            assert client.get(path).status_code == 404
            assert admin.get(path).status_code == 200
        assert client.post(
            f"/admin/users/{seller_id}/active",
            data={"action": "deactivate", "csrf": "bad"},
            headers=headers(),
        ).status_code == 404

        users_page = admin.get("/admin/users")
        assert users_page.status_code == 200
        assert "usermgmt" in users_page.text and "Managed Store" in users_page.text
        assert "usermgmt" in admin.get("/admin/users?q=usermgmt&role=seller&status=active").text
        assert "usermgmt" not in admin.get("/admin/users?role=admin").text
        token = csrf_from(users_page.text)

        # Admin accounts cannot be disabled by the admin panel.
        assert admin.post(
            f"/admin/users/{admin_id}/active",
            data={"action": "deactivate", "csrf": token, "next": "/admin/users"},
            headers=headers(),
        ).status_code == 400

        # Deactivate seller: sessions revoked, store hidden, public pages blocked.
        r = admin.post(
            f"/admin/users/{seller_id}/active",
            data={"action": "deactivate", "csrf": token, "next": "/admin/users"},
            headers=headers(), follow_redirects=False,
        )
        assert r.status_code == 303 and r.headers["location"] == "/admin/users?ok=user_disabled"
        with SessionLocal() as db:
            target = db.get(User, seller_id)
            assert target is not None
            assert target.is_active is False
            hidden_store = db.get(Store, store_id)
            assert hidden_store is not None
            assert hidden_store.is_public is False
            assert db.scalar(select(func.count(AuthSession.id)).where(
                AuthSession.user_id == seller_id, AuthSession.revoked_at.is_(None)
            )) == 0
        r = client.get("/seller/dashboard", follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"] == "/login"
        assert client.get("/managed-store").status_code == 404
        assert "usermgmt" in admin.get("/admin/users?status=disabled").text
        with client.__class__(client.app, base_url=ORIGIN) as blocked:
            token_blocked = csrf_from(blocked.get("/login").text)
            r = blocked.post(
                "/login",
                data={"identifier": "usermgmt", "password": "Password123!", "csrf": token_blocked, "website": ""},
                headers=headers(), follow_redirects=False,
            )
            assert r.status_code == 200

        # Reactivate seller: login works again, store remains hidden until shown.
        r = admin.post(
            f"/admin/users/{seller_id}/active",
            data={"action": "activate", "csrf": token, "next": "/admin/users"},
            headers=headers(), follow_redirects=False,
        )
        assert r.status_code == 303 and r.headers["location"] == "/admin/users?ok=user_enabled"
        with SessionLocal() as db:
            reactivated = db.get(User, seller_id)
            assert reactivated is not None
            assert reactivated.is_active is True
            still_hidden_store = db.get(Store, store_id)
            assert still_hidden_store is not None
            assert still_hidden_store.is_public is False
        assert client.get("/managed-store").status_code == 404
        seller_client = login_as(client.app, "usermgmt", "Password123!")
        try:
            assert seller_client.get("/seller/dashboard").status_code == 200
        finally:
            seller_client.__exit__(None, None, None)
        r = admin.post(
            f"/admin/stores/{store_id}/visibility",
            data={"action": "show", "csrf": token, "next": f"/admin/stores/{store_id}"},
            headers=headers(), follow_redirects=False,
        )
        assert r.status_code == 303
        assert client.get("/managed-store").status_code == 200

        # Password change validations.
        account_page = admin.get("/admin/account")
        assert account_page.status_code == 200 and "تغییر رمز عبور" in account_page.text
        account_token = csrf_from(account_page.text)
        base_payload = {"csrf": account_token}
        r = admin.post(
            "/admin/account/password",
            data={**base_payload, "current_password": "wrong-password", "new_password": "NewAdminPassword123!", "confirm_password": "NewAdminPassword123!"},
            headers=headers(),
        )
        assert r.status_code == 200 and "رمز عبور فعلی اشتباه است." in r.text
        r = admin.post(
            "/admin/account/password",
            data={**base_payload, "current_password": "AdminPassword123!", "new_password": "short", "confirm_password": "short"},
            headers=headers(),
        )
        assert r.status_code == 200 and "حداقل ۱۴ کاراکتر" in r.text
        r = admin.post(
            "/admin/account/password",
            data={**base_payload, "current_password": "AdminPassword123!", "new_password": "NewAdminPassword123!", "confirm_password": "DifferentPassword123!"},
            headers=headers(),
        )
        assert r.status_code == 200 and "مطابقت ندارد" in r.text
        r = admin.post(
            "/admin/account/password",
            data={**base_payload, "current_password": "AdminPassword123!", "new_password": "AdminPassword123!", "confirm_password": "AdminPassword123!"},
            headers=headers(),
        )
        assert r.status_code == 200 and "متفاوت باشد" in r.text
        assert admin.post(
            "/admin/account/password",
            data={"csrf": "bad", "current_password": "AdminPassword123!", "new_password": "NewAdminPassword123!", "confirm_password": "NewAdminPassword123!"},
            headers=headers(),
        ).status_code == 403

        # Successful change keeps the current session and revokes the other one.
        r = admin.post(
            "/admin/account/password",
            data={
                "csrf": account_token, "current_password": "AdminPassword123!",
                "new_password": "NewAdminPassword123!", "confirm_password": "NewAdminPassword123!",
            },
            headers=headers(), follow_redirects=False,
        )
        assert r.status_code == 303 and r.headers["location"] == "/admin/account?ok=password"
        assert "رمز عبور مدیر تغییر کرد" in admin.get("/admin/account?ok=password").text
        assert admin.get("/admin/account").status_code == 200
        assert second_admin.get("/admin/account", follow_redirects=False).status_code == 303
        with SessionLocal() as db:
            target_admin = db.get(User, admin_id)
            assert target_admin is not None
            assert verify_password(target_admin.password_hash, "NewAdminPassword123!")
            assert not verify_password(target_admin.password_hash, "AdminPassword123!")
            assert db.scalar(select(AuditLog.id).where(AuditLog.action == "admin.password_changed"))
        fresh = login_as(client.app, "secureadmin@example.com", "NewAdminPassword123!")
        try:
            assert fresh.get("/admin").status_code == 200
        finally:
            fresh.__exit__(None, None, None)
    finally:
        admin.__exit__(None, None, None)
        second_admin.__exit__(None, None, None)


def test_security_hardening_headers_input_bounds_and_seller_role(client):
    health = client.get("/healthz")
    assert health.headers["permissions-policy"] == "camera=(), microphone=(), geolocation=()"
    assert health.headers["cross-origin-resource-policy"] == "same-origin"
    assert health.headers["cross-origin-opener-policy"] == "same-origin"
    assert health.headers["x-permitted-cross-domain-policies"] == "none"
    assert "object-src 'none'" in health.headers["content-security-policy"]
    assert "strict-transport-security" not in health.headers
    from app.security import csrf_valid, session_csrf_valid
    assert not csrf_valid("x" * 1000, "a" * 64)
    assert not session_csrf_valid("x" * 1000, "a" * 64)
    login = client.get("/login")
    assert login.headers["cache-control"] == "no-store"

    # Oversized password inputs are rejected without expensive hashing or 500s.
    token = csrf_from(client.get("/signup").text)
    payload = {
        "full_name": "Long Pass", "instagram_handle": "longpass", "store_name": "Long Pass Store",
        "password": "x" * 300, "password_confirm": "x" * 300, "csrf": token, "website": "",
    }
    r = client.post("/signup", data=payload, headers=headers())
    assert r.status_code == 200 and "اطلاعات واردشده معتبر نیست" in r.text
    login_token = re.findall(r'name="csrf" value="([^"]+)"', client.get("/login").text)[-1]
    r = client.post(
        "/login",
        data={"identifier": "a" * 300, "password": "x" * 300, "csrf": login_token, "website": ""},
        headers=headers(),
    )
    assert r.status_code == 200 and "شناسه یا رمز عبور اشتباه است." in r.text

    # Catalog query bounds and oversized numeric path IDs cannot trigger database overflow.
    assert client.get("/catalog?min_price=" + "9" * 30 + "&max_price=" + "9" * 30 + "&q=" + "a" * 500).status_code == 200
    assert client.get("/any-store/p/" + "9" * 30).status_code == 422
    assert signup(client, handle="boundseller", store="Bound Store").status_code == 303
    assert onboard(client, slug="bound-store", name="Bound Store").status_code == 303
    page = client.get("/seller/products/new")
    token = csrf_from(page.text)
    r = client.post(
        "/seller/products/new",
        data={
            "title": "Huge Price", "description": "x", "price_toman": str(10**30),
            "category_id": str(category_id()), "sku": "HUGE-1", "is_available": "true", "csrf": token,
        },
        files=[("images", ("photo.png", png_bytes(), "image/png"))],
        headers=headers(),
    )
    assert r.status_code == 200 and "اطلاعات محصول یا تعداد تصاویر معتبر نیست." in r.text

    # Admin cannot use seller-only pages.
    make_admin("rolecheck@example.com")
    admin = login_as(client.app, "rolecheck@example.com", "AdminPassword123!")
    try:
        for path in ("/seller/dashboard", "/seller/onboarding", "/seller/products", "/seller/products/new", "/seller/inquiries"):
            assert admin.get(path).status_code == 404
        admin_page = admin.get("/admin")
        assert admin_page.headers["cache-control"] == "no-store"
    finally:
        admin.__exit__(None, None, None)


def test_media_access_control_for_hidden_store_owner_and_admin(client):
    assert signup(client, handle="mediasec", store="Media Sec").status_code == 303
    assert onboard(client, slug="media-sec", name="Media Sec").status_code == 303
    assert create_product(client, title="Media Secure Product", sku="MSEC-1").status_code == 303
    token = csrf_from(client.get("/seller/dashboard").text)
    r = client.post(
        "/seller/store/media",
        data={"csrf": token, "remove_logo": "false", "remove_cover": "false"},
        files={"logo": ("logo.png", png_bytes(), "image/png")},
        headers=headers(),
        follow_redirects=False,
    )
    assert r.status_code == 303
    with SessionLocal() as db:
        store = db.scalar(select(Store).where(Store.slug == "media-sec"))
        assert store is not None
        store_id = store.id
        logo_key = store.logo_key
        product_id = db.scalar(select(Product.id).where(Product.store_id == store_id))
        image_key = db.scalar(select(ProductImage.storage_key).where(ProductImage.product_id == product_id))
    assert logo_key and image_key
    assert client.get(f"/media/{logo_key}").status_code == 200
    assert client.get(f"/media/{logo_key}").headers["cache-control"] == "no-store"
    assert client.get(f"/media/{image_key}").status_code == 200
    with TestClient(client.app, base_url=ORIGIN) as anon_public:
        r = anon_public.get(f"/media/{logo_key}")
        assert r.status_code == 200 and r.headers["cache-control"] == "private, max-age=3600"
        r = anon_public.get(f"/media/{image_key}")
        assert r.status_code == 200 and r.headers["cache-control"] == "private, max-age=3600"

    make_admin("mediasecadmin@example.com")
    admin = login_as(client.app, "mediasecadmin@example.com", "AdminPassword123!")
    try:
        admin_token = csrf_from(admin.get(f"/admin/stores/{store_id}").text)
        r = admin.post(
            f"/admin/stores/{store_id}/visibility",
            data={"action": "hide", "csrf": admin_token, "next": f"/admin/stores/{store_id}"},
            headers=headers(),
            follow_redirects=False,
        )
        assert r.status_code == 303
        # Anonymous and unrelated users cannot access media of a hidden store.
        with TestClient(client.app, base_url=ORIGIN) as anon:
            assert anon.get(f"/media/{logo_key}").status_code == 404
            assert anon.get(f"/media/{image_key}").status_code == 404
        with TestClient(client.app, base_url=ORIGIN) as other:
            assert signup(other, handle="mediasecother", store="Other Store").status_code == 303
            assert onboard(other, slug="other-store", name="Other Store").status_code == 303
            assert other.get(f"/media/{logo_key}").status_code == 404
            assert other.get(f"/media/{image_key}").status_code == 404
        # Owner and admin retain access for dashboard/admin previews.
        assert client.get(f"/media/{logo_key}").status_code == 200
        assert client.get(f"/media/{logo_key}").headers["cache-control"] == "no-store"
        assert client.get(f"/media/{image_key}").status_code == 200
        assert admin.get(f"/media/{logo_key}").status_code == 200
        assert admin.get(f"/media/{logo_key}").headers["cache-control"] == "no-store"
        assert admin.get(f"/media/{image_key}").status_code == 200
        r = admin.post(
            f"/admin/stores/{store_id}/visibility",
            data={"action": "show", "csrf": admin_token, "next": f"/admin/stores/{store_id}"},
            headers=headers(),
            follow_redirects=False,
        )
        assert r.status_code == 303
    finally:
        admin.__exit__(None, None, None)
    with TestClient(client.app, base_url=ORIGIN) as anon:
        r = anon.get(f"/media/{logo_key}")
        assert r.status_code == 200 and r.headers["cache-control"] == "private, max-age=3600"
        r = anon.get(f"/media/{image_key}")
        assert r.status_code == 200 and r.headers["cache-control"] == "private, max-age=3600"


def test_signup_slug_length_short_and_collisions(client):
    long_name = "A" * 120
    assert signup(client, handle="sluglong1", store=long_name).status_code == 303
    with client.__class__(client.app, base_url=ORIGIN) as second:
        assert signup(second, handle="sluglong2", store=long_name).status_code == 303
    with client.__class__(client.app, base_url=ORIGIN) as third:
        assert signup(third, handle="slugshort", store="ab").status_code == 303
    with client.__class__(client.app, base_url=ORIGIN) as fourth:
        assert signup(fourth, handle="slugfa", store="فروشگاه آزمایشی").status_code == 303
    with SessionLocal() as db:
        rows = db.execute(
            select(User.instagram_handle, Store.slug).join(Store, Store.owner_user_id == User.id)
        ).all()
        slugs: dict[str, str] = {
            handle: slug for handle, slug in rows if handle is not None
        }
        assert len(slugs) == 4
        assert all(3 <= len(slug) <= 63 for slug in slugs.values())
        assert len(set(slugs.values())) == 4
        assert len(slugs["sluglong1"]) == 63
        assert len(slugs["sluglong2"]) == 63 and slugs["sluglong2"].endswith("-2")
        assert slugs["slugshort"] == "ab-store"
        assert slugs["slugfa"] == "store"


def test_canonical_origin_and_host_header_poisoning_are_rejected(client):
    assert canonical_origin("http://testserver:80") == "http://testserver"
    assert canonical_origin("https://Example.COM:443/") == "https://example.com"
    assert canonical_origin("http://user@testserver") is None
    assert canonical_origin("http://testserver:notaport") is None
    assert canonical_origin("http://testserver/\nInjected") is None

    spoofed_host = {"Host": "evil.example"}
    page = client.get("/signup", headers=spoofed_host)
    token = csrf_from(page.text)
    payload = {
        "full_name": "Origin User", "instagram_handle": "originuser", "store_name": "Origin Store",
        "password": "Password123!", "password_confirm": "Password123!", "website": "",
    }
    r = client.post(
        "/signup",
        data={**payload, "csrf": token},
        headers={**spoofed_host, "Origin": "http://evil.example"},
    )
    assert r.status_code == 403
    r = client.post(
        "/signup",
        data={**payload, "csrf": token},
        headers={**spoofed_host, "Referer": "http://evil.example/signup"},
    )
    assert r.status_code == 403
    r = client.post(
        "/signup",
        data={**payload, "csrf": token},
        headers={**spoofed_host, "Origin": "http://testserver"},
        follow_redirects=False,
    )
    assert r.status_code == 303
    assert onboard(client, slug="origin-store", name="Origin Store").status_code == 303
    store_page = client.get("/origin-store", headers=spoofed_host)
    assert store_page.status_code == 200
    assert "http://testserver/origin-store" in store_page.text
    assert "evil.example" not in store_page.text
    dashboard = client.get("/seller/dashboard", headers=spoofed_host)
    assert dashboard.status_code == 200
    assert "http://testserver/origin-store" in dashboard.text
    assert "evil.example" not in dashboard.text


def test_client_ip_normalization_rejects_spoofed_or_scoped_values():
    def request_with_host(host):
        return Request({
            "type": "http", "method": "GET", "path": "/", "root_path": "",
            "scheme": "http", "server": ("testserver", 80), "client": (host, 1234),
            "headers": [], "query_string": b"",
        })

    assert client_ip(request_with_host("203.0.113.7")) == "203.0.113.7"
    assert client_ip(request_with_host("2001:db8::1")) == "2001:db8::1"
    assert client_ip(request_with_host(" 203.0.113.7 ")) == "203.0.113.7"
    assert client_ip(request_with_host("fe80::1%eth0")) == "unknown"
    assert client_ip(request_with_host("fe80::1%" + "a" * 500)) == "unknown"
    assert client_ip(request_with_host("1.2.3.4, 5.6.7.8")) == "unknown"
    assert client_ip(request_with_host("not-an-ip")) == "unknown"
    assert client_ip(request_with_host("")) == "unknown"


def test_request_body_size_cap_returns_413_for_large_and_streamed_bodies(client):
    oversized = b"x" * (MAX_REQUEST_BYTES + 1)
    r = client.post(
        "/signup", content=oversized, headers={"Content-Type": "application/x-www-form-urlencoded", **headers()}
    )
    assert r.status_code == 413
    assert r.headers["content-type"].startswith("text/html")
    assert "درخواست بسیار بزرگ" in r.text and "صفحه پیدا نشد" not in r.text
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["x-frame-options"] == "DENY"

    def stream():
        chunk = b"x" * (1024 * 1024)
        for _ in range((MAX_REQUEST_BYTES // len(chunk)) + 2):
            yield chunk

    r = client.post(
        "/signup", content=stream(), headers={"Content-Type": "application/x-www-form-urlencoded", **headers()}
    )
    assert r.status_code == 413
    assert r.headers["content-type"].startswith("text/html")
    assert "درخواست بسیار بزرگ" in r.text


def test_image_format_restriction_and_allowed_jpeg(client):
    assert signup(client, handle="imagefmt", store="Image Format").status_code == 303
    assert onboard(client, slug="image-format", name="Image Format").status_code == 303
    gif = io.BytesIO()
    Image.new("RGB", (16, 16), (0, 200, 0)).save(gif, format="GIF")
    r = create_product(client, title="GIF Product", sku="GIF-1", content=gif.getvalue(), filename="anim.gif")
    assert r.status_code == 200 and "نوع فایل تصویر مجاز نیست" in r.text
    with SessionLocal() as db:
        assert db.scalar(select(Product).where(Product.title == "GIF Product")) is None
    assert not list(MEDIA.glob("*.webp"))

    jpeg = io.BytesIO()
    Image.new("RGB", (32, 32), (20, 60, 120)).save(jpeg, format="JPEG")
    r = create_product(client, title="JPEG Product", sku="JPG-1", content=jpeg.getvalue(), filename="photo.jpg")
    assert r.status_code == 303
    with SessionLocal() as db:
        assert db.scalar(select(Product).where(Product.title == "JPEG Product")) is not None


def test_admin_redirect_and_audit_filter_bounds(client):
    assert signup(client, handle="redirectseller", store="Redirect Store").status_code == 303
    assert onboard(client, slug="redirect-store", name="Redirect Store").status_code == 303
    with SessionLocal() as db:
        store_id = db.scalar(select(Store.id).where(Store.slug == "redirect-store"))
    make_admin("redirectadmin@example.com")
    admin = login_as(client.app, "redirectadmin@example.com", "AdminPassword123!")
    try:
        token = csrf_from(admin.get(f"/admin/stores/{store_id}").text)
        r = admin.post(
            f"/admin/stores/{store_id}/plan",
            data={"plan": "free", "ends_at": "", "csrf": token, "next": "https://evil.example/phish"},
            headers=headers(), follow_redirects=False,
        )
        assert r.status_code == 303 and r.headers["location"] == "/admin"
        r = admin.post(
            f"/admin/stores/{store_id}/visibility",
            data={"action": "hide", "csrf": token, "next": "//evil.example"},
            headers=headers(), follow_redirects=False,
        )
        assert r.status_code == 303 and r.headers["location"] == "/admin/stores?ok=visibility"
        assert admin.get("/admin/audit?action=" + "a" * 1000).status_code == 200
        assert admin.post(
            f"/admin/stores/{store_id}/visibility",
            data={"action": "show", "csrf": "x" * 300},
            headers=headers(),
        ).status_code == 403
        r = admin.post(
            f"/admin/stores/{store_id}/plan",
            data={"plan": "pro", "ends_at": "0001-01-01T00:00:00+14:00", "csrf": token},
            headers=headers(),
        )
        assert r.status_code == 400
        r = admin.post(
            f"/admin/stores/{store_id}/plan",
            data={"plan": "pro", "ends_at": "2" * 65, "csrf": token},
            headers=headers(),
        )
        assert r.status_code == 400
    finally:
        admin.__exit__(None, None, None)


def test_non_ascii_csrf_values_do_not_trigger_500(client):
    page = client.get("/signup")
    token = csrf_from(page.text)
    payload = {
        "full_name": "Unicode CSRF", "instagram_handle": "unicodecsrf",
        "store_name": "Unicode CSRF", "password": "Password123!",
        "password_confirm": "Password123!", "website": "",
    }
    r = client.post(
        "/signup", data={**payload, "csrf": "سلام" * 10}, headers=headers()
    )
    assert r.status_code == 403
    assert not valid_signed_csrf("nonce." + "é" * 64)
    assert not csrf_valid("x", "é" * 64)
    assert not session_csrf_valid("س" * 64, "a" * 64)


def test_stale_session_cookie_does_not_delete_new_login_cookie(client):
    assert signup(client, handle="stalesession", store="Stale Session").status_code == 303
    with client.__class__(client.app, base_url=ORIGIN) as fresh:
        login_page = fresh.get("/login")
        token = csrf_from(login_page.text)
        fresh.cookies.set("shelf_session", "stale-token-value", domain="testserver.local", path="/")
        r = fresh.post(
            "/login",
            data={
                "identifier": "stalesession", "password": "Password123!",
                "csrf": token, "website": "",
            },
            headers=headers(),
            follow_redirects=False,
        )
        assert r.status_code == 303 and r.headers["location"] == "/seller/onboarding"
        assert fresh.cookies.get("shelf_session") not in {None, "", "stale-token-value"}
        assert fresh.get("/seller/onboarding", follow_redirects=False).status_code == 200


def test_config_validation_rejects_unsafe_production_values():
    root = Path(__file__).resolve().parents[1]
    base = os.environ.copy()
    base.update({
        "APP_ENV": "production",
        "APP_SECRET_KEY": "s" * 40,
        "DATABASE_URL": "postgresql+psycopg://shelf:VeryStrongPassword123!@db:5432/shelf",
        "PUBLIC_BASE_URL": "https://shelf.example.com",
        "COOKIE_SECURE": "true",
    })

    def run(extra):
        env = {**base, **extra}
        return subprocess.run(
            [sys.executable, "-c", "import app.config"],
            cwd=root, env=env, capture_output=True, text=True, timeout=30,
        )

    assert run({}).returncode == 0
    for extra in (
        {"COOKIE_SECURE": "false"},
        {"PUBLIC_BASE_URL": "http://shelf.example.com"},
        {"PUBLIC_BASE_URL": "https://shelf.example.com/store"},
        {"PUBLIC_BASE_URL": "https://user@shelf.example.com"},
        {"PUBLIC_BASE_URL": "https://shelf.example.com?a=b"},
        {"PUBLIC_BASE_URL": "https://shelf.example.com#frag"},
        {"PUBLIC_BASE_URL": "https://shelf.example.com\\evil"},
        {"DATABASE_URL": "postgresql+psycopg://shelf:shelf_dev_password@db:5432/shelf"},
        {"DATABASE_URL": "postgresql+psycopg://shelf:replace-with-a-long-random-password@db:5432/shelf"},
        {"DATABASE_URL": "postgresql+psycopg://shelf:short@db:5432/shelf"},
        {"APP_SECRET_KEY": "replace-with-at-least-32-random-bytes"},
    ):
        result = run(extra)
        assert result.returncode != 0, extra


def test_store_settings_contact_display_and_validation(client):
    assert signup(client, handle="settingsseller", store="Old Name").status_code == 303
    assert onboard(client, slug="settings-store", name="Old Name").status_code == 303
    with SessionLocal() as db:
        store = db.scalar(select(Store).where(Store.slug == "settings-store"))
        assert store is not None
        store_id = store.id
        original_onboarded = store.onboarding_completed_at
        cat_ids = db.scalars(select(Category.id).order_by(Category.id)).all()
        assert len(cat_ids) >= 2
        first_cat_id, new_cat_id = cat_ids[0], cat_ids[1]
        assert store.primary_category_id == first_cat_id
        new_cat_slug = db.scalar(select(Category.slug).where(Category.id == new_cat_id))
        assert new_cat_slug is not None

    settings = client.get("/seller/store/settings")
    assert settings.status_code == 200
    for snippet in (
        'action="/seller/store/settings"', 'action="/seller/store/contact"',
        'action="/seller/store/publish"', "/seller/store/preview",
    ):
        assert snippet in settings.text
    token = csrf_from(settings.text)

    settings_payload = {
        "name": "Valid Store", "description": "Valid description",
        "category_id": str(new_cat_id), "csrf": token,
    }
    assert client.post(
        "/seller/store/settings", data={**settings_payload, "csrf": "bad"}, headers=headers(),
    ).status_code == 403
    assert client.post(
        "/seller/store/settings", data=settings_payload, headers=headers("http://evil.example"),
    ).status_code == 403
    for patch in (
        {"name": "A"}, {"name": "x" * 121}, {"description": "x" * 2001},
        {"category_id": "999999"}, {"category_id": "0"},
    ):
        r = client.post(
            "/seller/store/settings", data={**settings_payload, **patch}, headers=headers(),
        )
        assert r.status_code == 200 and "اطلاعات فروشگاه یا دسته‌بندی معتبر نیست." in r.text
    with SessionLocal() as db:
        unchanged = db.get(Store, store_id)
        assert unchanged is not None
        assert unchanged.name == "Old Name" and unchanged.primary_category_id == first_cat_id

    r = client.post(
        "/seller/store/settings",
        data={
            "name": "New <b>Name</b>", "description": "توضیح <script>alert(1)</script>",
            "category_id": str(new_cat_id), "csrf": token,
        },
        headers=headers(), follow_redirects=False,
    )
    assert r.status_code == 303 and r.headers["location"] == "/seller/store/settings?ok=settings"
    notice_page = client.get(r.headers["location"])
    assert notice_page.status_code == 200 and "اطلاعات فروشگاه ذخیره شد." in notice_page.text
    with SessionLocal() as db:
        store = db.get(Store, store_id)
        assert store is not None
        assert store.name == "New <b>Name</b>"
        assert store.description == "توضیح <script>alert(1)</script>"
        assert store.primary_category_id == new_cat_id
        assert store.slug == "settings-store"
        assert store.onboarding_completed_at == original_onboarded

    public = client.get("/settings-store")
    assert public.status_code == 200
    assert "New &lt;b&gt;Name&lt;/b&gt;" in public.text
    assert "New <b>Name</b>" not in public.text
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in public.text
    assert "<script>alert(1)</script>" not in public.text

    contact_base = {
        "phone": "", "email": "", "instagram": "", "telegram": "", "website": "", "csrf": token,
    }
    assert client.post(
        "/seller/store/contact",
        data={**contact_base, "phone": "09120000000", "csrf": "bad"},
        headers=headers(),
    ).status_code == 403
    invalid_contacts = [
        ({"phone": "abc"}, "شماره تماس"),
        ({"phone": "12"}, "شماره تماس"),
        ({"phone": "1234567890123456789012345678901"}, "شماره تماس"),
        ({"email": "bad-email"}, "ایمیل"),
        ({"instagram": "bad handle!"}, "اینستاگرام"),
        ({"instagram": "@"}, "اینستاگرام"),
        ({"telegram": "bad-name"}, "تلگرام"),
        ({"website": "javascript:alert(1)"}, "وب‌سایت"),
        ({"website": "https://user:pass@example.com"}, "وب‌سایت"),
        ({"website": "https://example.com/\\evil"}, "وب‌سایت"),
        ({"website": 'https://example.com/"><script>alert(1)</script>'}, "وب‌سایت"),
        ({"website": "x" * 256}, "وب‌سایت"),
    ]
    for patch, expected_error in invalid_contacts:
        r = client.post(
            "/seller/store/contact", data={**contact_base, **patch}, headers=headers(),
        )
        assert r.status_code == 200 and expected_error in r.text, patch
        assert "<script>alert(1)</script>" not in r.text
    with SessionLocal() as db:
        store = db.get(Store, store_id)
        assert store is not None
        assert all(getattr(store, field) is None for field in (
            "contact_phone", "contact_email", "contact_instagram", "contact_telegram",
            "contact_website",
        ))

    r = client.post(
        "/seller/store/contact",
        data={
            "phone": "+98 912 345 6789", "email": "Store@Example.COM",
            "instagram": "@My_Shop.1", "telegram": "@my_shop",
            "website": "example.com/path?x=1", "csrf": token,
        },
        headers=headers(), follow_redirects=False,
    )
    assert r.status_code == 303 and r.headers["location"] == "/seller/store/settings?ok=contact"
    notice_page = client.get(r.headers["location"])
    assert notice_page.status_code == 200 and "اطلاعات تماس فروشگاه ذخیره شد." in notice_page.text
    with SessionLocal() as db:
        store = db.get(Store, store_id)
        assert store is not None
        assert store.contact_phone == "+98 912 345 6789"
        assert store.contact_email == "store@example.com"
        assert store.contact_instagram == "my_shop.1"
        assert store.contact_telegram == "my_shop"
        assert store.contact_website == "https://example.com/path?x=1"

    prefilled = client.get("/seller/store/settings").text
    for value in (
        "store@example.com", "my_shop.1", "my_shop", "https://example.com/path?x=1",
        "New &lt;b&gt;Name&lt;/b&gt;",
    ):
        assert value in prefilled

    public = client.get("/settings-store").text
    assert "store-contact-panel" in public and "راه‌های تماس" in public
    assert 'href="tel:+989123456789"' in public
    assert 'href="mailto:store@example.com"' in public
    assert 'href="https://instagram.com/my_shop.1"' in public
    assert 'href="https://t.me/my_shop"' in public
    assert 'href="https://example.com/path?x=1"' in public
    assert public.count('rel="noopener noreferrer"') >= 3

    assert create_product(client, title="Contact Product", sku="CONTACT-1").status_code == 303
    with SessionLocal() as db:
        product_id = db.scalar(select(Product.id).where(Product.title == "Contact Product"))
        assert product_id is not None
    product_page = client.get(f"/settings-store/p/{product_id}").text
    assert "store-contact-chips" in product_page
    assert "store@example.com" in product_page and "+98 912 345 6789" in product_page

    r = client.post(
        "/seller/store/contact",
        data={"phone": "", "email": "", "instagram": "", "telegram": "", "website": "", "csrf": token},
        headers=headers(), follow_redirects=False,
    )
    assert r.status_code == 303 and r.headers["location"] == "/seller/store/settings?ok=contact"
    with SessionLocal() as db:
        store = db.get(Store, store_id)
        assert store is not None
        assert all(getattr(store, field) is None for field in (
            "contact_phone", "contact_email", "contact_instagram", "contact_telegram",
            "contact_website",
        ))
    public = client.get("/settings-store").text
    assert "store-contact-panel" not in public and "راه‌های تماس" not in public


def test_seller_publishing_private_preview_and_media_access(client):
    assert signup(client, handle="pubseller", store="Publish Store").status_code == 303
    with SessionLocal() as db:
        store = db.scalar(select(Store).where(Store.slug == "publish-store"))
        assert store is not None
        store_id = store.id
        assert store.is_public is False
        assert store.is_published is False
        assert store.onboarding_completed_at is None

    settings = client.get("/seller/store/settings", follow_redirects=False)
    assert settings.status_code == 303 and settings.headers["location"] == "/seller/onboarding"
    onboarding_page = client.get("/seller/onboarding")
    assert onboarding_page.status_code == 200 and "راه‌اندازی فروشگاه" in onboarding_page.text
    token = csrf_from(onboarding_page.text)
    r = client.post(
        "/seller/store/publish", data={"action": "publish", "csrf": token}, headers=headers(),
        follow_redirects=False,
    )
    assert r.status_code == 303 and r.headers["location"] == "/seller/onboarding"
    with SessionLocal() as db:
        store = db.get(Store, store_id)
        assert store is not None and store.is_published is False

    assert onboard(client, slug="publish-store", name="Publish Store").status_code == 303
    with SessionLocal() as db:
        store = db.get(Store, store_id)
        assert store is not None
        assert store.is_public is True and store.is_published is True
        assert store.onboarding_completed_at is not None

    assert create_product(client, title="Preview Product", sku="PUB-1").status_code == 303
    with SessionLocal() as db:
        product = db.scalar(select(Product).where(Product.sku == "PUB-1"))
        assert product is not None
        product_id = product.id
        product_key = db.scalar(select(ProductImage.storage_key).where(
            ProductImage.product_id == product_id
        ))
        assert product_key is not None
    dash_token = csrf_from(client.get("/seller/dashboard").text)
    r = client.post(
        "/seller/store/media",
        data={"csrf": dash_token, "remove_logo": "false", "remove_cover": "false"},
        files={"logo": ("logo.png", png_bytes(), "image/png")},
        headers=headers(), follow_redirects=False,
    )
    assert r.status_code == 303
    with SessionLocal() as db:
        store = db.get(Store, store_id)
        assert store is not None and store.logo_key is not None
        logo_key = store.logo_key

    assert client.get("/publish-store").status_code == 200
    assert client.get(f"/publish-store/p/{product_id}").status_code == 200
    assert "Preview Product" in client.get("/catalog").text
    assert "Preview Product" in client.get("/").text
    image_response = client.get(f"/media/{product_key}")
    assert image_response.status_code == 200
    assert image_response.headers["cache-control"] == "no-store"
    assert client.get(f"/media/{logo_key}").status_code == 200
    with client.__class__(client.app, base_url=ORIGIN) as anon:
        public_image = anon.get(f"/media/{product_key}")
        assert public_image.status_code == 200
        assert public_image.headers["cache-control"] == "private, max-age=3600"
        assert anon.get(f"/media/{logo_key}").status_code == 200

    settings = client.get("/seller/store/settings")
    assert settings.status_code == 200
    assert "منتشرشده" in settings.text and "خارج کردن از انتشار عمومی" in settings.text
    token = csrf_from(settings.text)
    assert client.post(
        "/seller/store/publish", data={"action": "pause", "csrf": token}, headers=headers(),
    ).status_code == 400
    assert client.post(
        "/seller/store/publish", data={"action": "unpublish", "csrf": "bad"}, headers=headers(),
    ).status_code == 403
    assert client.post(
        "/seller/store/publish", data={"action": "unpublish", "csrf": token},
        headers=headers("http://evil.example"),
    ).status_code == 403
    r = client.post(
        "/seller/store/publish", data={"action": "unpublish", "csrf": token},
        headers=headers(), follow_redirects=False,
    )
    assert r.status_code == 303 and r.headers["location"] == "/seller/store/settings?ok=unpublished"
    notice = client.get(r.headers["location"])
    assert notice.status_code == 200 and "فروشگاه از نمایش عمومی خارج شد" in notice.text
    with SessionLocal() as db:
        store = db.get(Store, store_id)
        assert store is not None and store.is_published is False and store.is_public is True

    with TestClient(client.app, base_url=ORIGIN) as anon:
        assert anon.get("/publish-store").status_code == 404
        assert anon.get(f"/publish-store/p/{product_id}").status_code == 404
        assert "Preview Product" not in anon.get("/catalog").text
        assert "Preview Product" not in anon.get("/").text
        assert anon.get(f"/media/{product_key}").status_code == 404
        assert anon.get(f"/media/{logo_key}").status_code == 404
        r = anon.get("/seller/store/preview", follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"] == "/login"
        r = anon.get(f"/seller/store/preview/p/{product_id}", follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"] == "/login"
    owner_media = client.get(f"/media/{product_key}")
    assert owner_media.status_code == 200 and owner_media.headers["cache-control"] == "no-store"
    assert client.get(f"/media/{logo_key}").status_code == 200

    with client.__class__(client.app, base_url=ORIGIN) as other:
        assert signup(other, handle="pubother", store="Other Pub").status_code == 303
        assert onboard(other, slug="other-pub", name="Other Pub").status_code == 303
        other_preview = other.get("/seller/store/preview")
        assert other_preview.status_code == 200 and "Other Pub" in other_preview.text
        assert "Preview Product" not in other_preview.text
        assert other.get(f"/seller/store/preview/p/{product_id}").status_code == 404
        assert other.get(f"/media/{product_key}").status_code == 404
        assert other.get(f"/media/{logo_key}").status_code == 404

    preview = client.get("/seller/store/preview")
    assert preview.status_code == 200
    assert "پیش‌نمایش خصوصی" in preview.text and "Publish Store" in preview.text
    assert "Preview Product" in preview.text
    assert f"/seller/store/preview/p/{product_id}" in preview.text
    preview_product = client.get(f"/seller/store/preview/p/{product_id}")
    assert preview_product.status_code == 200
    assert "پیش‌نمایش خصوصی محصول" in preview_product.text
    assert "Preview Product" in preview_product.text
    assert f"/seller/products/{product_id}/edit" in preview_product.text
    assert f'action="/publish-store/p/{product_id}/inquire"' not in preview_product.text
    assert 'name="message"' not in preview_product.text

    make_admin("pubadmin@example.com")
    admin = login_as(client.app, "pubadmin@example.com", "AdminPassword123!")
    try:
        assert admin.get("/seller/store/preview").status_code == 404
        assert admin.get(f"/seller/store/preview/p/{product_id}").status_code == 404
        assert admin.get("/seller/store/settings").status_code == 404
        assert admin.get("/seller/account").status_code == 404
        hidden_filter = admin.get("/admin/stores?visibility=hidden")
        assert hidden_filter.status_code == 200
        assert "Publish Store" in hidden_filter.text and "Other Pub" not in hidden_filter.text
        detail = admin.get(f"/admin/stores/{store_id}")
        assert detail.status_code == 200 and "انتشار توسط فروشنده متوقف شده" in detail.text
        assert "پنهان کردن از کاتالوگ" in detail.text and "نمایش در کاتالوگ" not in detail.text

        admin_token = csrf_from(admin.get(f"/admin/stores/{store_id}").text)
        r = admin.post(
            f"/admin/stores/{store_id}/visibility",
            data={"action": "hide", "csrf": admin_token},
            headers=headers(), follow_redirects=False,
        )
        assert r.status_code == 303
        hidden_detail = admin.get(f"/admin/stores/{store_id}")
        assert hidden_detail.status_code == 200 and "نمایش در کاتالوگ" in hidden_detail.text
        assert "پنهان کردن از کاتالوگ" not in hidden_detail.text
        settings = client.get("/seller/store/settings")
        assert settings.status_code == 200 and "توسط مدیریت محدود شده" in settings.text
        seller_token = csrf_from(settings.text)
        r = client.post(
            "/seller/store/publish", data={"action": "publish", "csrf": seller_token},
            headers=headers(), follow_redirects=False,
        )
        assert r.status_code == 303
        assert r.headers["location"] == "/seller/store/settings?ok=published_limited"
        limited = client.get(r.headers["location"])
        assert limited.status_code == 200
        assert "نمایش عمومی فروشگاه توسط مدیریت محدود شده است" in limited.text
        assert "محدودشده توسط مدیریت" in limited.text
        assert "خارج کردن از انتشار عمومی" in limited.text
        assert "محدودشده توسط مدیریت" in client.get("/seller/dashboard").text
        with SessionLocal() as db:
            store = db.get(Store, store_id)
            assert store is not None and store.is_published is True and store.is_public is False
        assert client.get("/publish-store").status_code == 404
        assert client.get(f"/media/{product_key}").status_code == 200
        assert client.get(f"/media/{product_key}").headers["cache-control"] == "no-store"

        r = admin.post(
            f"/admin/stores/{store_id}/visibility",
            data={"action": "show", "csrf": admin_token},
            headers=headers(), follow_redirects=False,
        )
        assert r.status_code == 303
        shown_detail = admin.get(f"/admin/stores/{store_id}")
        assert shown_detail.status_code == 200 and "پنهان کردن از کاتالوگ" in shown_detail.text
        assert client.get("/publish-store").status_code == 200
        assert "Preview Product" in client.get("/catalog").text
    finally:
        admin.__exit__(None, None, None)

    settings = client.get("/seller/store/settings")
    token = csrf_from(settings.text)
    r = client.post(
        "/seller/store/publish", data={"action": "unpublish", "csrf": token},
        headers=headers(), follow_redirects=False,
    )
    assert r.status_code == 303
    assert client.get("/publish-store").status_code == 404
    r = client.post(
        "/seller/store/publish", data={"action": "publish", "csrf": token},
        headers=headers(), follow_redirects=False,
    )
    assert r.status_code == 303 and r.headers["location"] == "/seller/store/settings?ok=published"
    assert client.get("/publish-store").status_code == 200
    assert client.get(f"/publish-store/p/{product_id}").status_code == 200
    assert client.get(f"/media/{product_key}").status_code == 200
    assert client.get(f"/media/{logo_key}").status_code == 200


def test_seller_account_profile_and_password_management(client):
    assert signup(client, handle="accountseller", store="Account Store").status_code == 303
    assert onboard(client, slug="account-store", name="Account Store").status_code == 303
    with SessionLocal() as db:
        user = db.scalar(select(User).where(User.instagram_handle == "accountseller"))
        assert user is not None
        user_id = user.id
        assert user.email is None

    page = client.get("/seller/account")
    assert page.status_code == 200
    for text in ("حساب کاربری", "@accountseller", "ذخیره اطلاعات حساب", "تغییر رمز عبور"):
        assert text in page.text
    token = csrf_from(page.text)
    payload = {
        "full_name": "Updated Name", "instagram_handle": "@Updated.Seller",
        "email": "Updated@Example.com", "csrf": token,
    }
    assert client.post(
        "/seller/account/profile", data={**payload, "csrf": "bad"}, headers=headers(),
    ).status_code == 403
    assert client.post(
        "/seller/account/profile", data=payload, headers=headers("http://evil.example"),
    ).status_code == 403
    for patch, expected_error in (
        ({"full_name": "A"}, "نام یا شناسه"),
        ({"full_name": "x" * 121}, "نام یا شناسه"),
        ({"instagram_handle": "bad handle"}, "نام یا شناسه"),
        ({"instagram_handle": "x!"}, "نام یا شناسه"),
        ({"email": "not-an-email"}, "ایمیل واردشده معتبر نیست"),
        ({"email": "x" * 250 + "@example.com"}, "ایمیل واردشده معتبر نیست"),
    ):
        r = client.post(
            "/seller/account/profile", data={**payload, **patch}, headers=headers(),
        )
        assert r.status_code == 200 and expected_error in r.text, patch
    with SessionLocal() as db:
        unchanged = db.get(User, user_id)
        assert unchanged is not None
        assert unchanged.full_name == "Test Seller"
        assert unchanged.instagram_handle == "accountseller"
        assert unchanged.email is None

    with client.__class__(client.app, base_url=ORIGIN) as second:
        assert signup(second, handle="seller2", store="Second Store").status_code == 303
    with SessionLocal() as db:
        other = db.scalar(select(User).where(User.instagram_handle == "seller2"))
        assert other is not None
        other.email = "taken@example.com"
        db.commit()
    for patch in ({"instagram_handle": "SELLER2"}, {"email": "TAKEN@EXAMPLE.COM"}):
        r = client.post(
            "/seller/account/profile", data={**payload, **patch}, headers=headers(),
        )
        assert r.status_code == 200 and "قبلاً ثبت شده است" in r.text, patch

    r = client.post(
        "/seller/account/profile", data=payload, headers=headers(), follow_redirects=False,
    )
    assert r.status_code == 303 and r.headers["location"] == "/seller/account?ok=profile"
    notice = client.get(r.headers["location"])
    assert notice.status_code == 200 and "اطلاعات حساب کاربری به‌روزرسانی شد." in notice.text
    with SessionLocal() as db:
        user = db.get(User, user_id)
        assert user is not None
        assert user.full_name == "Updated Name"
        assert user.instagram_handle == "updated.seller"
        assert user.email == "updated@example.com"
    assert "Updated Name" in client.get("/seller/dashboard").text
    assert client.get("/seller/account").status_code == 200

    with client.__class__(client.app, base_url=ORIGIN) as login_client:
        login_token = csrf_from(login_client.get("/login").text)
        r = login_client.post(
            "/login",
            data={
                "identifier": "accountseller", "password": "Password123!",
                "csrf": login_token, "website": "",
            },
            headers=headers(),
        )
        assert r.status_code == 200 and "شناسه یا رمز عبور اشتباه است." in r.text
    second_session = login_as(client.app, "UPDATED.SELLER", "Password123!")
    email_session = login_as(client.app, "Updated@Example.com", "Password123!")
    try:
        assert second_session.get("/seller/dashboard").status_code == 200
        assert email_session.get("/seller/dashboard").status_code == 200

        page = client.get("/seller/account")
        token = csrf_from(page.text)

        def change_password(current, new, confirm, csrf=token, follow=True):
            return client.post(
                "/seller/account/password",
                data={
                    "current_password": current, "new_password": new,
                    "confirm_password": confirm, "csrf": csrf,
                },
                headers=headers(), follow_redirects=follow,
            )

        r = change_password("wrong-password", "NewPassword123!", "NewPassword123!")
        assert r.status_code == 200 and "رمز عبور فعلی اشتباه است." in r.text
        r = change_password("Password123!", "short", "short")
        assert r.status_code == 200 and "حداقل ۸ کاراکتر" in r.text
        r = change_password("Password123!", "NewPassword123!", "Different123!")
        assert r.status_code == 200 and "مطابقت ندارد" in r.text
        r = change_password("Password123!", "Password123!", "Password123!")
        assert r.status_code == 200 and "متفاوت باشد" in r.text
        r = change_password("x" * 300, "NewPassword123!", "NewPassword123!")
        assert r.status_code == 200 and "رمز عبور فعلی اشتباه است." in r.text
        r = change_password("Password123!", "x" * 300, "x" * 300)
        assert r.status_code == 200 and "رمز عبور جدید" in r.text
        assert change_password(
            "Password123!", "NewPassword123!", "NewPassword123!", csrf="bad"
        ).status_code == 403
        assert change_password(
            "Password123!", "NewPassword123!", "x" * 300
        ).status_code == 200
        with SessionLocal() as db:
            stored = db.get(User, user_id)
            assert stored is not None and verify_password(stored.password_hash, "Password123!")

        r = change_password(
            "Password123!", "NewPassword123!", "NewPassword123!", follow=False
        )
        assert r.status_code == 303 and r.headers["location"] == "/seller/account?ok=password"
        notice = client.get(r.headers["location"])
        assert notice.status_code == 200
        assert "رمز عبور تغییر کرد و سایر نشست‌های فعال بسته شدند." in notice.text
        assert client.get("/seller/account").status_code == 200
        for stale_session in (second_session, email_session):
            r = stale_session.get("/seller/dashboard", follow_redirects=False)
            assert r.status_code == 303 and r.headers["location"] == "/login"
        with SessionLocal() as db:
            updated = db.get(User, user_id)
            assert updated is not None
            assert verify_password(updated.password_hash, "NewPassword123!")
            assert not verify_password(updated.password_hash, "Password123!")
            log = db.scalar(select(AuditLog).where(AuditLog.action == "seller.password_changed"))
            assert log is not None and log.actor_user_id == user_id and log.entity_id == str(user_id)
            active_sessions = db.scalar(select(func.count(AuthSession.id)).where(
                AuthSession.user_id == user_id, AuthSession.revoked_at.is_(None),
            ))
            assert active_sessions == 1

        with client.__class__(client.app, base_url=ORIGIN) as login_client:
            login_token = csrf_from(login_client.get("/login").text)
            r = login_client.post(
                "/login",
                data={
                    "identifier": "updated.seller", "password": "Password123!",
                    "csrf": login_token, "website": "",
                },
                headers=headers(),
            )
            assert r.status_code == 200 and "شناسه یا رمز عبور اشتباه است." in r.text
        fresh = login_as(client.app, "updated.seller", "NewPassword123!")
        try:
            assert fresh.get("/seller/dashboard").status_code == 200
        finally:
            fresh.__exit__(None, None, None)
    finally:
        second_session.__exit__(None, None, None)
        email_session.__exit__(None, None, None)


def test_product_editing_fields_sku_images_and_tenant_isolation(client):
    assert signup(client, handle="editseller", store="Edit Store").status_code == 303
    assert onboard(client, slug="edit-store", name="Edit Store").status_code == 303
    with SessionLocal() as db:
        cat_ids = db.scalars(select(Category.id).order_by(Category.id)).all()
        assert len(cat_ids) >= 2
        first_cat_id, second_cat_id = cat_ids[0], cat_ids[1]
        first_cat_slug = db.scalar(select(Category.slug).where(Category.id == first_cat_id))
        second_cat_slug = db.scalar(select(Category.slug).where(Category.id == second_cat_id))
        assert first_cat_slug and second_cat_slug

    new_page = client.get("/seller/products/new")
    create_token = csrf_from(new_page.text)
    r = client.post(
        "/seller/products/new",
        data={
            "title": "Original <Title>", "description": "Original desc",
            "price_toman": "120000", "category_id": str(first_cat_id),
            "sku": "SKU-EDIT", "is_available": "true", "csrf": create_token,
        },
        files=[
            ("images", ("one.png", png_bytes(), "image/png")),
            ("images", ("two.png", png_bytes(), "image/png")),
        ],
        headers=headers(), follow_redirects=False,
    )
    assert r.status_code == 303 and r.headers["location"] == "/seller/products"
    with SessionLocal() as db:
        product = db.scalar(select(Product).where(Product.sku == "SKU-EDIT"))
        assert product is not None
        product_id = product.id
        original_created = product.created_at
        original_images = list(product.images)
        assert len(original_images) == 2
        original_image_ids = [img.id for img in original_images]
        original_keys = [img.storage_key for img in original_images]
        assert [img.sort_order for img in original_images] == [0, 1]
    assert create_product(client, title="Second Product", sku="SKU-OTHER").status_code == 303
    with SessionLocal() as db:
        second_id = db.scalar(select(Product.id).where(Product.sku == "SKU-OTHER"))
        assert second_id is not None
        second_image_id = db.scalar(select(ProductImage.id).where(ProductImage.product_id == second_id))
        assert second_image_id is not None

    products_page = client.get("/seller/products")
    assert products_page.status_code == 200
    assert f"/seller/products/{product_id}/edit" in products_page.text
    assert f"/seller/products/{second_id}/edit" in products_page.text
    assert "ویرایش" in products_page.text

    edit_page = client.get(f"/seller/products/{product_id}/edit")
    assert edit_page.status_code == 200
    for snippet in (
        "ویرایش محصول", "Original &lt;Title&gt;", "Original desc", 'value="120000"',
        'value="SKU-EDIT"', f'action="/seller/products/{product_id}/edit"',
        f'value="{original_image_ids[0]}"', f'value="{original_image_ids[1]}"',
        f'<option value="{first_cat_id}" selected>',
    ):
        assert snippet in edit_page.text, snippet
    token = csrf_from(edit_page.text)
    assert client.get("/seller/products/999999/edit").status_code == 404

    with client.__class__(client.app, base_url=ORIGIN) as other:
        assert signup(other, handle="editseller2", store="Other Edit").status_code == 303
        assert onboard(other, slug="other-edit", name="Other Edit").status_code == 303
        other_token = csrf_from(other.get("/seller/products").text)
        assert other.get(f"/seller/products/{product_id}/edit").status_code == 404
        r = other.post(
            f"/seller/products/{product_id}/edit",
            data={
                "title": "Hijacked", "description": "Hijacked", "price_toman": "1",
                "category_id": str(first_cat_id), "sku": "HIJACK", "csrf": other_token,
            },
            headers=headers(),
        )
        assert r.status_code == 404
    with SessionLocal() as db:
        unchanged = db.get(Product, product_id)
        assert unchanged is not None and unchanged.title == "Original <Title>"

    base_edit = {
        "title": "Updated Title", "description": "Updated desc", "price_toman": "250000",
        "category_id": str(second_cat_id), "sku": "sku-edit", "csrf": token,
    }
    assert client.post(
        f"/seller/products/{product_id}/edit",
        data={**base_edit, "csrf": "bad"}, headers=headers(),
    ).status_code == 403
    assert client.post(
        f"/seller/products/{product_id}/edit",
        data=base_edit, headers=headers("http://evil.example"),
    ).status_code == 403
    invalid_edits = [
        ({"title": "   "}, "اطلاعات محصول یا تعداد تصاویر معتبر نیست."),
        ({"title": "x" * 161}, "اطلاعات محصول یا تعداد تصاویر معتبر نیست."),
        ({"description": "x" * 5001}, "اطلاعات محصول یا تعداد تصاویر معتبر نیست."),
        ({"price_toman": "0"}, "اطلاعات محصول یا تعداد تصاویر معتبر نیست."),
        ({"price_toman": str(10**30)}, "اطلاعات محصول یا تعداد تصاویر معتبر نیست."),
        ({"category_id": "999999"}, "اطلاعات محصول یا تعداد تصاویر معتبر نیست."),
        ({"sku": "x" * 65}, "کد محصول بیش از حد طولانی است."),
        ({"sku": "sku-other"}, "این کد محصول قبلاً در فروشگاه استفاده شده است."),
        ({"sku": "SKU-OTHER"}, "این کد محصول قبلاً در فروشگاه استفاده شده است."),
    ]
    for patch, expected_error in invalid_edits:
        r = client.post(
            f"/seller/products/{product_id}/edit",
            data={**base_edit, **patch}, headers=headers(),
        )
        assert r.status_code == 200 and expected_error in r.text, patch

    r = client.post(
        f"/seller/products/{product_id}/edit",
        data={**base_edit, "remove_image_ids": [str(second_image_id)]},
        headers=headers(),
    )
    assert r.status_code == 200 and "تصویر انتخاب‌شده برای حذف معتبر نیست." in r.text
    r = client.post(
        f"/seller/products/{product_id}/edit",
        data={**base_edit, "remove_image_ids": [str(image_id) for image_id in original_image_ids]},
        headers=headers(),
    )
    assert r.status_code == 200 and "اطلاعات محصول یا تعداد تصاویر معتبر نیست." in r.text
    with SessionLocal() as db:
        unchanged = db.scalar(
            select(Product).options(joinedload(Product.images)).where(Product.id == product_id)
        )
        assert unchanged is not None
        assert unchanged.title == "Original <Title>"
        assert [img.id for img in unchanged.images] == original_image_ids
        assert [img.storage_key for img in unchanged.images] == original_keys
        assert all((MEDIA / key).is_file() for key in original_keys)

    r = client.post(
        f"/seller/products/{product_id}/edit",
        data=base_edit, headers=headers(), follow_redirects=False,
    )
    assert r.status_code == 303 and r.headers["location"] == "/seller/products?ok=product_updated"
    notice = client.get(r.headers["location"])
    assert notice.status_code == 200 and "محصول به‌روزرسانی شد." in notice.text
    with SessionLocal() as db:
        updated = db.scalar(
            select(Product).options(joinedload(Product.images)).where(Product.id == product_id)
        )
        assert updated is not None
        assert updated.title == "Updated Title" and updated.description == "Updated desc"
        assert updated.price_toman == 250000 and updated.category_id == second_cat_id
        assert updated.sku == "sku-edit" and updated.is_available is False
        assert updated.created_at == original_created
        assert [img.id for img in updated.images] == original_image_ids
        assert [img.storage_key for img in updated.images] == original_keys
        assert all((MEDIA / key).is_file() for key in original_keys)

    public_product = client.get(f"/edit-store/p/{product_id}")
    assert public_product.status_code == 200
    assert "Updated Title" in public_product.text and "۲۵۰٬۰۰۰ تومان" in public_product.text
    assert "250,000" not in public_product.text
    assert "ناموجود" in public_product.text and "Original desc" not in public_product.text
    assert "Updated Title" in client.get(f"/catalog?category={second_cat_slug}").text
    assert "Updated Title" not in client.get(f"/catalog?category={first_cat_slug}").text
    refreshed_edit = client.get(f"/seller/products/{product_id}/edit")
    assert refreshed_edit.status_code == 200
    for snippet in ("Updated Title", "Updated desc", 'value="250000"', 'value="sku-edit"'):
        assert snippet in refreshed_edit.text

    r = client.post(
        f"/seller/products/{product_id}/edit",
        data=base_edit,
        files=[("images", ("three.png", png_bytes((80, 80)), "image/png"))],
        headers=headers(), follow_redirects=False,
    )
    assert r.status_code == 303
    with SessionLocal() as db:
        updated = db.scalar(
            select(Product).options(joinedload(Product.images)).where(Product.id == product_id)
        )
        assert updated is not None and len(updated.images) == 3
        assert [img.id for img in updated.images[:2]] == original_image_ids
        added_id = updated.images[2].id
        added_key = updated.images[2].storage_key
        assert added_key not in original_keys and (MEDIA / added_key).is_file()
        assert [img.sort_order for img in updated.images] == [0, 1, 2]
        current_ids = [img.id for img in updated.images]
        current_keys = [img.storage_key for img in updated.images]

    files_before = {path.name for path in MEDIA.glob("*.webp")}
    r = client.post(
        f"/seller/products/{product_id}/edit",
        data=base_edit,
        files=[
            ("images", (f"extra{i}.png", png_bytes(), "image/png")) for i in range(3)
        ],
        headers=headers(),
    )
    assert r.status_code == 200 and "اطلاعات محصول یا تعداد تصاویر معتبر نیست." in r.text
    assert {path.name for path in MEDIA.glob("*.webp")} == files_before
    with SessionLocal() as db:
        product = db.scalar(
            select(Product).options(joinedload(Product.images)).where(Product.id == product_id)
        )
        assert product is not None and [img.id for img in product.images] == current_ids

    r = client.post(
        f"/seller/products/{product_id}/edit",
        data={**base_edit, "remove_image_ids": [str(original_image_ids[0])]},
        files=[("images", ("replacement.png", png_bytes((90, 90)), "image/png"))],
        headers=headers(), follow_redirects=False,
    )
    assert r.status_code == 303
    with SessionLocal() as db:
        product = db.scalar(
            select(Product).options(joinedload(Product.images)).where(Product.id == product_id)
        )
        assert product is not None and len(product.images) == 3
        product_ids = [img.id for img in product.images]
        product_keys = [img.storage_key for img in product.images]
        assert original_image_ids[0] not in product_ids
        assert set(product_ids) == set(current_ids[1:]) | {product_ids[2]}
        assert [img.sort_order for img in product.images] == [0, 1, 2]
        replacement_key = product_keys[2]
        assert replacement_key not in current_keys and (MEDIA / replacement_key).is_file()
        assert (MEDIA / original_keys[1]).is_file() and (MEDIA / added_key).is_file()
    assert not (MEDIA / original_keys[0]).exists()
    assert client.get(f"/media/{original_keys[0]}").status_code == 404
    assert client.get(f"/media/{replacement_key}").status_code == 200

    files_before = {path.name for path in MEDIA.glob("*.webp")}
    r = client.post(
        f"/seller/products/{product_id}/edit",
        data=base_edit,
        files=[
            ("images", ("good.png", png_bytes(), "image/png")),
            ("images", ("bad.png", b"not an image", "image/png")),
        ],
        headers=headers(),
    )
    assert r.status_code == 200 and "فایل تصویر معتبر نیست" in r.text
    assert {path.name for path in MEDIA.glob("*.webp")} == files_before
    with SessionLocal() as db:
        product = db.scalar(
            select(Product).options(joinedload(Product.images)).where(Product.id == product_id)
        )
        assert product is not None
        assert [img.storage_key for img in product.images] == product_keys

    r = client.post(
        f"/seller/products/{product_id}/edit",
        data={**base_edit, "remove_image_ids": [str(product_ids[0])]},
        headers=headers(), follow_redirects=False,
    )
    assert r.status_code == 303
    with SessionLocal() as db:
        product = db.scalar(
            select(Product).options(joinedload(Product.images)).where(Product.id == product_id)
        )
        assert product is not None and len(product.images) == 2
        assert [img.storage_key for img in product.images] == product_keys[1:]
        assert [img.sort_order for img in product.images] == [0, 1]
    assert not (MEDIA / product_keys[0]).exists()


def test_product_image_management_reorder_replace_remove_and_security(client):
    assert signup(client, handle="imgmanager", store="Image Store").status_code == 303
    assert onboard(client, slug="image-store", name="Image Store").status_code == 303
    r = create_product(client, title="Gallery Product", sku="GAL-1", count=3)
    assert r.status_code == 303 and r.headers["location"] == "/seller/products"
    with SessionLocal() as db:
        product = db.scalar(select(Product).where(Product.sku == "GAL-1"))
        assert product is not None
        product_id = product.id
        images = sorted(product.images, key=lambda img: (img.sort_order, img.id))
        image_ids = [img.id for img in images]
        image_keys = [img.storage_key for img in images]
        assert [img.sort_order for img in images] == [0, 1, 2]
    assert len(set(image_keys)) == 3 and all((MEDIA / key).is_file() for key in image_keys)
    assert {path.name for path in MEDIA.glob("*.webp")} == set(image_keys)

    edit_page = client.get(f"/seller/products/{product_id}/edit")
    assert edit_page.status_code == 200
    for snippet in (
        "مدیریت تصاویر محصول",
        f"/seller/products/{product_id}/images/{image_ids[1]}/replace",
        f"/seller/products/{product_id}/images/{image_ids[1]}/remove",
        f"/seller/products/{product_id}/images/{image_ids[1]}/move",
        "انتقال تصویر", "جایگزینی تصویر", "حذف تصویر",
    ):
        assert snippet in edit_page.text, snippet
    token = csrf_from(edit_page.text)

    for path, extra in (
        (f"/seller/products/{product_id}/images/{image_ids[0]}/move", {"direction": "down"}),
        (f"/seller/products/{product_id}/images/{image_ids[0]}/replace", {}),
        (f"/seller/products/{product_id}/images/{image_ids[0]}/remove", {}),
    ):
        assert client.post(
            path, data={**extra, "csrf": "bad"}, headers=headers(),
        ).status_code == 403
        assert client.post(
            path, data={**extra, "csrf": token}, headers=headers("http://evil.example"),
        ).status_code == 403

    r = client.post(
        f"/seller/products/{product_id}/images/{image_ids[1]}/move",
        data={"direction": "up", "csrf": token}, headers=headers(), follow_redirects=False,
    )
    assert r.status_code == 303
    assert r.headers["location"] == f"/seller/products/{product_id}/edit?ok=image_reordered"
    reordered_page = client.get(r.headers["location"])
    assert "ترتیب تصاویر محصول به‌روزرسانی شد." in reordered_page.text
    with SessionLocal() as db:
        images = sorted(
            db.scalars(select(ProductImage).where(ProductImage.product_id == product_id)).all(),
            key=lambda img: (img.sort_order, img.id),
        )
        assert [img.id for img in images] == [image_ids[1], image_ids[0], image_ids[2]]
        assert [img.storage_key for img in images] == [image_keys[1], image_keys[0], image_keys[2]]
        assert [img.sort_order for img in images] == [0, 1, 2]
    public_page = client.get(f"/image-store/p/{product_id}")
    assert public_page.status_code == 200
    assert f'class="detail-img" src="/media/{image_keys[1]}"' in public_page.text

    r = client.post(
        f"/seller/products/{product_id}/images/{image_ids[1]}/move",
        data={"direction": "down", "csrf": token}, headers=headers(), follow_redirects=False,
    )
    assert r.status_code == 303
    with SessionLocal() as db:
        ordered = sorted(
            db.scalars(select(ProductImage).where(ProductImage.product_id == product_id)).all(),
            key=lambda img: (img.sort_order, img.id),
        )
        assert [img.id for img in ordered] == image_ids
        assert [img.storage_key for img in ordered] == image_keys

    r = client.post(
        f"/seller/products/{product_id}/images/{image_ids[0]}/move",
        data={"direction": "up", "csrf": token}, headers=headers(),
    )
    assert r.status_code == 200 and "جابه‌جایی تصویر در این موقعیت امکان‌پذیر نیست." in r.text
    r = client.post(
        f"/seller/products/{product_id}/images/{image_ids[2]}/move",
        data={"direction": "down", "csrf": token}, headers=headers(),
    )
    assert r.status_code == 200 and "جابه‌جایی تصویر در این موقعیت امکان‌پذیر نیست." in r.text
    assert client.post(
        f"/seller/products/{product_id}/images/{image_ids[1]}/move",
        data={"direction": "left", "csrf": token}, headers=headers(),
    ).status_code == 400

    r = client.post(
        f"/seller/products/{product_id}/images/{image_ids[1]}/replace",
        data={"csrf": token},
        files={"image": ("replacement.png", png_bytes((110, 110)), "image/png")},
        headers=headers(), follow_redirects=False,
    )
    assert r.status_code == 303
    assert r.headers["location"] == f"/seller/products/{product_id}/edit?ok=image_replaced"
    replaced_page = client.get(r.headers["location"])
    assert "تصویر محصول جایگزین شد." in replaced_page.text
    old_middle_key = image_keys[1]
    with SessionLocal() as db:
        ordered = sorted(
            db.scalars(select(ProductImage).where(ProductImage.product_id == product_id)).all(),
            key=lambda img: (img.sort_order, img.id),
        )
        assert [img.id for img in ordered] == image_ids
        assert [img.sort_order for img in ordered] == [0, 1, 2]
        new_key = ordered[1].storage_key
        assert new_key != old_middle_key
        assert ordered[1].mime_type == "image/webp" and ordered[1].size_bytes > 0
        image_keys = [img.storage_key for img in ordered]
    assert (MEDIA / new_key).is_file()
    assert not (MEDIA / old_middle_key).exists()
    assert set(path.name for path in MEDIA.glob("*.webp")) == set(image_keys)
    assert client.get(f"/media/{old_middle_key}").status_code == 404
    assert client.get(f"/media/{new_key}").status_code == 200

    files_before = {path.name for path in MEDIA.glob("*.webp")}
    r = client.post(
        f"/seller/products/{product_id}/images/{image_ids[1]}/replace",
        data={"csrf": token},
        files={"image": ("bad.png", b"not an image", "image/png")},
        headers=headers(),
    )
    assert r.status_code == 200 and "فایل تصویر معتبر نیست" in r.text
    r = client.post(
        f"/seller/products/{product_id}/images/{image_ids[1]}/replace",
        data={"csrf": token}, headers=headers(),
    )
    assert r.status_code == 200 and "فایل تصویر معتبر نیست." in r.text
    assert {path.name for path in MEDIA.glob("*.webp")} == files_before
    with SessionLocal() as db:
        ordered = sorted(
            db.scalars(select(ProductImage).where(ProductImage.product_id == product_id)).all(),
            key=lambda img: (img.sort_order, img.id),
        )
        assert [img.storage_key for img in ordered] == image_keys

    with client.__class__(client.app, base_url=ORIGIN) as other:
        assert signup(other, handle="imgother", store="Other Image Store").status_code == 303
        assert onboard(other, slug="other-image-store", name="Other Image Store").status_code == 303
        other_token = csrf_from(other.get("/seller/products").text)
        assert other.post(
            f"/seller/products/{product_id}/images/{image_ids[0]}/move",
            data={"direction": "down", "csrf": other_token}, headers=headers(),
        ).status_code == 404
        assert other.post(
            f"/seller/products/{product_id}/images/{image_ids[0]}/remove",
            data={"csrf": other_token}, headers=headers(),
        ).status_code == 404
        assert other.post(
            f"/seller/products/{product_id}/images/{image_ids[0]}/replace",
            data={"csrf": other_token},
            files={"image": ("hijack.png", png_bytes(), "image/png")},
            headers=headers(),
        ).status_code == 404
        assert other.get(f"/seller/products/{product_id}/edit").status_code == 404
    assert {path.name for path in MEDIA.glob("*.webp")} == files_before

    assert create_product(client, title="Second Gallery", sku="GAL-2").status_code == 303
    with SessionLocal() as db:
        second_product_id = db.scalar(select(Product.id).where(Product.sku == "GAL-2"))
        second_image = db.scalar(
            select(ProductImage).where(ProductImage.product_id == second_product_id)
        )
        assert second_image is not None
        foreign_image_id = second_image.id
        second_image_key = second_image.storage_key
    files_before = {path.name for path in MEDIA.glob("*.webp")}
    assert client.post(
        f"/seller/products/{product_id}/images/{foreign_image_id}/move",
        data={"direction": "up", "csrf": token}, headers=headers(),
    ).status_code == 404
    assert client.post(
        f"/seller/products/{product_id}/images/{foreign_image_id}/remove",
        data={"csrf": token}, headers=headers(),
    ).status_code == 404
    assert client.post(
        f"/seller/products/{product_id}/images/{foreign_image_id}/replace",
        data={"csrf": token},
        files={"image": ("wrong.png", png_bytes(), "image/png")},
        headers=headers(),
    ).status_code == 404
    assert {path.name for path in MEDIA.glob("*.webp")} == files_before
    with SessionLocal() as db:
        assert db.get(ProductImage, foreign_image_id) is not None

    removed_key = image_keys[1]
    r = client.post(
        f"/seller/products/{product_id}/images/{image_ids[1]}/remove",
        data={"csrf": token}, headers=headers(), follow_redirects=False,
    )
    assert r.status_code == 303
    assert r.headers["location"] == f"/seller/products/{product_id}/edit?ok=image_removed"
    removed_page = client.get(r.headers["location"])
    assert "تصویر محصول حذف شد." in removed_page.text
    with SessionLocal() as db:
        assert db.get(ProductImage, image_ids[1]) is None
        ordered = sorted(
            db.scalars(select(ProductImage).where(ProductImage.product_id == product_id)).all(),
            key=lambda img: (img.sort_order, img.id),
        )
        assert [img.id for img in ordered] == [image_ids[0], image_ids[2]]
        assert [img.storage_key for img in ordered] == [image_keys[0], image_keys[2]]
        assert [img.sort_order for img in ordered] == [0, 1]
    assert not (MEDIA / removed_key).exists()
    assert (MEDIA / image_keys[0]).is_file() and (MEDIA / image_keys[2]).is_file()
    assert client.get(f"/media/{removed_key}").status_code == 404
    assert {path.name for path in MEDIA.glob("*.webp")} == {
        image_keys[0], image_keys[2], second_image_key
    }

    r = client.post(
        f"/seller/products/{product_id}/images/{image_ids[0]}/remove",
        data={"csrf": token}, headers=headers(), follow_redirects=False,
    )
    assert r.status_code == 303
    remaining_id, remaining_key = image_ids[2], image_keys[2]
    assert not (MEDIA / image_keys[0]).exists()
    r = client.post(
        f"/seller/products/{product_id}/images/{remaining_id}/remove",
        data={"csrf": token}, headers=headers(),
    )
    assert r.status_code == 200 and "حداقل یک تصویر برای محصول لازم است." in r.text
    with SessionLocal() as db:
        remaining = db.scalars(
            select(ProductImage).where(ProductImage.product_id == product_id)
        ).all()
        assert [(img.id, img.storage_key, img.sort_order) for img in remaining] == [
            (remaining_id, remaining_key, 0)
        ]
    assert (MEDIA / remaining_key).is_file()
    assert {path.name for path in MEDIA.glob("*.webp")} == {remaining_key, second_image_key}


def test_product_lifecycle_draft_publish_unpublish_archive_restore_visibility_and_limits(client):
    assert signup(client, handle="lifecycle", store="Lifecycle Store").status_code == 303
    assert onboard(client, slug="lifecycle-store", name="Lifecycle Store").status_code == 303
    r = create_product(
        client, title="Lifecycle Product", sku="LIFE-1", status="draft", count=2,
    )
    assert r.status_code == 303
    assert r.headers["location"] == "/seller/products?ok=product_draft"
    with SessionLocal() as db:
        product = db.scalar(select(Product).where(Product.sku == "LIFE-1"))
        store = db.scalar(select(Store).where(Store.slug == "lifecycle-store"))
        assert product is not None and store is not None
        product_id, store_id = product.id, store.id
        images = sorted(product.images, key=lambda img: (img.sort_order, img.id))
        image_keys = [img.storage_key for img in images]
        image_ids = [img.id for img in images]
        assert product.status == "draft" and product.is_active is True
        assert [img.sort_order for img in images] == [0, 1]
    assert all((MEDIA / key).is_file() for key in image_keys)

    draft_notice = client.get(r.headers["location"])
    assert draft_notice.status_code == 200
    assert "به‌عنوان پیش‌نویس ذخیره شد" in draft_notice.text
    active_list = client.get("/seller/products")
    assert active_list.status_code == 200
    assert "Lifecycle Product" in active_list.text and "پیش‌نویس" in active_list.text
    assert f"/seller/products/{product_id}/publish" in active_list.text
    archived_list = client.get("/seller/products?view=archived")
    assert archived_list.status_code == 200 and "Lifecycle Product" not in archived_list.text
    assert "هنوز محصولی در آرشیو نیست." in archived_list.text
    dashboard = client.get("/seller/dashboard")
    assert dashboard.status_code == 200
    assert '۱ <span class="stat-divider">/</span> ۱۰' in dashboard.text
    edit_page = client.get(f"/seller/products/{product_id}/edit")
    assert edit_page.status_code == 200
    assert "وضعیت: پیش‌نویس" in edit_page.text
    assert f"/seller/products/{product_id}/publish" in edit_page.text
    token = csrf_from(edit_page.text)
    preview = client.get("/seller/store/preview")
    assert preview.status_code == 200
    assert "Lifecycle Product" in preview.text and "پیش‌نویس" in preview.text
    preview_product = client.get(f"/seller/store/preview/p/{product_id}")
    assert preview_product.status_code == 200
    assert "پیش‌نمایش خصوصی محصول" in preview_product.text
    assert "Lifecycle Product" in preview_product.text and "پیش‌نویس" in preview_product.text
    assert f'action="/lifecycle-store/p/{product_id}/inquire"' not in preview_product.text
    owner_media = client.get(f"/media/{image_keys[0]}")
    assert owner_media.status_code == 200
    assert owner_media.headers["cache-control"] == "no-store"

    with client.__class__(client.app, base_url=ORIGIN) as anon:
        assert anon.get("/lifecycle-store").status_code == 200
        assert "Lifecycle Product" not in anon.get("/lifecycle-store").text
        assert anon.get(f"/lifecycle-store/p/{product_id}").status_code == 404
        assert "Lifecycle Product" not in anon.get("/catalog").text
        assert "Lifecycle Product" not in anon.get("/").text
        assert anon.get(f"/media/{image_keys[0]}").status_code == 404
        anon_token = csrf_from(anon.get("/login").text)
        assert anon.post(
            f"/lifecycle-store/p/{product_id}/inquire",
            data={
                "name": "Hidden Customer", "instagram": "@hidden", "phone": "09120000000",
                "message": "Can I ask?", "csrf": anon_token, "website": "",
            },
            headers=headers(), follow_redirects=False,
        ).status_code == 404
    with SessionLocal() as db:
        assert db.scalar(select(func.count(Inquiry.id))) == 0

    assert client.post(
        f"/seller/products/{product_id}/unpublish",
        data={"csrf": token}, headers=headers(),
    ).status_code == 409
    assert client.post(
        f"/seller/products/{product_id}/restore",
        data={"csrf": token}, headers=headers(),
    ).status_code == 409
    assert client.post(
        f"/seller/products/{product_id}/publish",
        data={"csrf": "bad"}, headers=headers(),
    ).status_code == 403

    r = client.post(
        f"/seller/products/{product_id}/publish",
        data={"csrf": token}, headers=headers(), follow_redirects=False,
    )
    assert r.status_code == 303
    assert r.headers["location"] == "/seller/products?ok=product_published"
    assert "محصول منتشر شد" in client.get(r.headers["location"]).text
    with SessionLocal() as db:
        published = db.get(Product, product_id)
        assert published is not None and published.status == "published"
        assert published.is_active is True
    assert client.post(
        f"/seller/products/{product_id}/publish",
        data={"csrf": token}, headers=headers(),
    ).status_code == 409

    with client.__class__(client.app, base_url=ORIGIN) as anon:
        assert "Lifecycle Product" in anon.get("/lifecycle-store").text
        detail = anon.get(f"/lifecycle-store/p/{product_id}")
        assert detail.status_code == 200 and "Lifecycle Product" in detail.text
        assert "Lifecycle Product" in anon.get("/catalog").text
        assert "Lifecycle Product" in anon.get("/").text
        media = anon.get(f"/media/{image_keys[0]}")
        assert media.status_code == 200
        assert media.headers["cache-control"] == "private, max-age=3600"
        anon_token = csrf_from(detail.text)
        r = anon.post(
            f"/lifecycle-store/p/{product_id}/inquire",
            data={
                "name": "Real Customer", "instagram": "@realcustomer", "phone": "09120000000",
                "message": "Is it available?", "csrf": anon_token, "website": "",
            },
            headers=headers(), follow_redirects=False,
        )
        assert r.status_code == 303
        assert r.headers["location"] == f"/lifecycle-store/p/{product_id}?sent=1"
    with SessionLocal() as db:
        inquiry = db.scalar(select(Inquiry))
        assert inquiry is not None and inquiry.product_id == product_id
        assert inquiry.message == "Is it available?"

    r = client.post(
        f"/seller/products/{product_id}/unpublish",
        data={"csrf": token}, headers=headers(), follow_redirects=False,
    )
    assert r.status_code == 303
    assert r.headers["location"] == "/seller/products?ok=product_unpublished"
    assert "انتشار محصول متوقف شد" in client.get(r.headers["location"]).text
    with SessionLocal() as db:
        unpublished = db.get(Product, product_id)
        assert unpublished is not None and unpublished.status == "unpublished"
    with client.__class__(client.app, base_url=ORIGIN) as anon:
        assert anon.get(f"/lifecycle-store/p/{product_id}").status_code == 404
        assert "Lifecycle Product" not in anon.get("/lifecycle-store").text
        assert "Lifecycle Product" not in anon.get("/catalog").text
        assert "Lifecycle Product" not in anon.get("/").text
        assert anon.get(f"/media/{image_keys[0]}").status_code == 404
        anon_token = csrf_from(anon.get("/login").text)
        assert anon.post(
            f"/lifecycle-store/p/{product_id}/inquire",
            data={
                "name": "Blocked Customer", "instagram": "@blocked", "phone": "09120000001",
                "message": "Blocked", "csrf": anon_token, "website": "",
            },
            headers=headers(), follow_redirects=False,
        ).status_code == 404
    with SessionLocal() as db:
        assert db.scalar(select(func.count(Inquiry.id))) == 1
    unpublished_list = client.get("/seller/products")
    assert "Lifecycle Product" in unpublished_list.text
    assert "منتشرنشده" in unpublished_list.text
    preview_unpublished = client.get(f"/seller/store/preview/p/{product_id}")
    assert preview_unpublished.status_code == 200
    assert "Lifecycle Product" in preview_unpublished.text
    assert "منتشرنشده" in preview_unpublished.text
    edit_unpublished = client.get(f"/seller/products/{product_id}/edit")
    assert "منتشرنشده" in edit_unpublished.text
    assert f"/seller/products/{product_id}/publish" in edit_unpublished.text
    token = csrf_from(edit_unpublished.text)

    r = client.post(
        f"/seller/products/{product_id}/publish",
        data={"csrf": token}, headers=headers(), follow_redirects=False,
    )
    assert r.status_code == 303
    assert r.headers["location"] == "/seller/products?ok=product_published"
    assert client.get(f"/lifecycle-store/p/{product_id}").status_code == 200

    r = client.post(
        f"/seller/products/{product_id}/archive",
        data={"csrf": token}, headers=headers(), follow_redirects=False,
    )
    assert r.status_code == 303
    assert r.headers["location"] == "/seller/products?ok=product_archived"
    assert "محصول آرشیو شد" in client.get(r.headers["location"]).text
    with SessionLocal() as db:
        archived = db.scalar(
            select(Product).options(joinedload(Product.images)).where(Product.id == product_id)
        )
        assert archived is not None
        assert archived.status == "archived" and archived.is_active is True
        assert len(archived.images) == 2
    assert all((MEDIA / key).is_file() for key in image_keys)
    active_list = client.get("/seller/products")
    assert "Lifecycle Product" not in active_list.text
    archived_list = client.get("/seller/products?view=archived")
    assert archived_list.status_code == 200
    assert "Lifecycle Product" in archived_list.text and "آرشیوشده" in archived_list.text
    assert f"/seller/products/{product_id}/restore" in archived_list.text
    archived_dashboard = client.get("/seller/dashboard")
    assert archived_dashboard.status_code == 200
    assert '۰ <span class="stat-divider">/</span> ۱۰' in archived_dashboard.text
    assert "Lifecycle Product" not in client.get("/seller/store/preview").text
    assert client.get(f"/seller/store/preview/p/{product_id}").status_code == 404
    assert client.get(f"/seller/products/{product_id}/edit").status_code == 404
    assert client.post(
        f"/seller/products/{product_id}/images/{image_ids[0]}/remove",
        data={"csrf": token}, headers=headers(),
    ).status_code == 404
    for action in ("publish", "unpublish", "archive"):
        assert client.post(
            f"/seller/products/{product_id}/{action}",
            data={"csrf": token}, headers=headers(),
        ).status_code == 409
    with client.__class__(client.app, base_url=ORIGIN) as anon:
        assert anon.get(f"/lifecycle-store/p/{product_id}").status_code == 404
        assert "Lifecycle Product" not in anon.get("/lifecycle-store").text
        assert "Lifecycle Product" not in anon.get("/catalog").text
        assert "Lifecycle Product" not in anon.get("/").text
        assert anon.get(f"/media/{image_keys[0]}").status_code == 404
    owner_archived_media = client.get(f"/media/{image_keys[0]}")
    assert owner_archived_media.status_code == 200
    assert owner_archived_media.headers["cache-control"] == "no-store"

    r = client.post(
        f"/seller/products/{product_id}/restore",
        data={"csrf": token}, headers=headers(), follow_redirects=False,
    )
    assert r.status_code == 303
    assert r.headers["location"] == "/seller/products?ok=product_restored"
    assert "بازگردانده شد" in client.get(r.headers["location"]).text
    with SessionLocal() as db:
        restored = db.get(Product, product_id)
        assert restored is not None and restored.status == "draft"
        assert restored.is_active is True
        assert db.scalar(
            select(func.count(ProductImage.id)).where(ProductImage.product_id == product_id)
        ) == 2
    assert "Lifecycle Product" in client.get("/seller/products").text
    assert "Lifecycle Product" not in client.get("/seller/products?view=archived").text
    assert client.get(f"/lifecycle-store/p/{product_id}").status_code == 404
    assert client.get(f"/seller/store/preview/p/{product_id}").status_code == 200
    assert client.post(
        f"/seller/products/{product_id}/restore",
        data={"csrf": token}, headers=headers(),
    ).status_code == 409

    with SessionLocal() as db:
        cat = db.scalar(select(Category.id).order_by(Category.id))
        for n in range(9):
            seed = Product(
                store_id=store_id, category_id=cat, title=f"Seed Draft {n}",
                description="seed", price_toman=10000, sku=f"SEED-{n}",
                is_available=True, is_active=True, status="draft",
            )
            db.add(seed)
            db.flush()
            db.add(ProductImage(
                product_id=seed.id, storage_key=f"{n + 1:048x}.webp",
                mime_type="image/webp", size_bytes=1, sort_order=0,
            ))
        db.commit()
        active_count = db.scalar(
            select(func.count(Product.id)).where(
                Product.store_id == store_id, Product.is_active == True,
                Product.status != "archived",
            )
        )
        assert active_count == 10

    r = client.post(
        f"/seller/products/{product_id}/archive",
        data={"csrf": token}, headers=headers(), follow_redirects=False,
    )
    assert r.status_code == 303
    assert create_product(
        client, title="Quota Product", sku="QUOTA-1", status="draft",
    ).status_code == 303
    assert client.post(
        f"/seller/products/{product_id}/restore",
        data={"csrf": token}, headers=headers(),
    ).status_code == 409
    with SessionLocal() as db:
        archived_product = db.get(Product, product_id)
        assert archived_product is not None and archived_product.status == "archived"
        quota_product_id = db.scalar(select(Product.id).where(Product.sku == "QUOTA-1"))
        assert quota_product_id is not None
    r = client.post(
        f"/seller/products/{quota_product_id}/archive",
        data={"csrf": token}, headers=headers(), follow_redirects=False,
    )
    assert r.status_code == 303
    r = client.post(
        f"/seller/products/{product_id}/restore",
        data={"csrf": token}, headers=headers(), follow_redirects=False,
    )
    assert r.status_code == 303
    with SessionLocal() as db:
        restored = db.get(Product, product_id)
        assert restored is not None and restored.status == "draft"
    media_before_limit = {path.name for path in MEDIA.glob("*.webp")}
    r = create_product(client, title="Over Limit", sku="OVER-1", status="draft")
    assert r.status_code == 200
    assert "در پلن رایگان حداکثر ۱۰ محصول فعال دارید." in r.text
    assert {path.name for path in MEDIA.glob("*.webp")} == media_before_limit
    with SessionLocal() as db:
        assert db.scalar(select(Product).where(Product.sku == "OVER-1")) is None
        assert db.scalar(select(func.count(Product.id))) == 11

    make_admin("lifecycleadmin@example.com")
    admin = login_as(client.app, "lifecycleadmin@example.com", "AdminPassword123!")
    try:
        detail = admin.get(f"/admin/stores/{store_id}")
        assert detail.status_code == 200
        assert "۱۰ فعال از ۱۱" in detail.text
        assert "آرشیوشده" in detail.text
        overview = admin.get("/admin")
        assert overview.status_code == 200
        assert re.search(
            r'محصولات فعال</span>\s*<b class="kpi-value">۱۰</b>', overview.text
        )
    finally:
        admin.__exit__(None, None, None)


def test_new_seller_routes_role_and_auth_boundaries(client):
    make_admin("newroutesadmin@example.com")
    admin = login_as(client.app, "newroutesadmin@example.com", "AdminPassword123!")
    try:
        admin_token = csrf_from(admin.get("/admin").text)
        for path in (
            "/seller/store/settings", "/seller/account", "/seller/store/preview",
            "/seller/products/1/edit",
        ):
            assert admin.get(path).status_code == 404
        form_posts = (
            (
                "/seller/store/settings",
                {
                    "name": "Blocked", "description": "", "category_id": str(category_id()),
                    "csrf": admin_token,
                },
            ),
            ("/seller/store/contact", {"phone": "09120000000", "csrf": admin_token}),
            ("/seller/store/publish", {"action": "publish", "csrf": admin_token}),
            ("/seller/products/1/publish", {"csrf": admin_token}),
            ("/seller/products/1/unpublish", {"csrf": admin_token}),
            ("/seller/products/1/archive", {"csrf": admin_token}),
            ("/seller/products/1/restore", {"csrf": admin_token}),
            (
                "/seller/products/1/images/1/replace",
                {"csrf": admin_token},
            ),
            ("/seller/products/1/images/1/remove", {"csrf": admin_token}),
            ("/seller/products/1/images/1/move", {"direction": "up", "csrf": admin_token}),
            (
                "/seller/account/profile",
                {
                    "full_name": "Blocked", "instagram_handle": "blocked",
                    "email": "", "csrf": admin_token,
                },
            ),
            (
                "/seller/account/password",
                {
                    "current_password": "AdminPassword123!", "new_password": "NewAdminPassword123!",
                    "confirm_password": "NewAdminPassword123!", "csrf": admin_token,
                },
            ),
            (
                "/seller/products/1/edit",
                {
                    "title": "Blocked", "description": "", "price_toman": "1000",
                    "category_id": str(category_id()), "csrf": admin_token,
                },
            ),
        )
        for path, data in form_posts:
            r = client.post(path, data=data, headers=headers(), follow_redirects=False)
            assert r.status_code == 303 and r.headers["location"] == "/login"
            assert admin.post(path, data=data, headers=headers()).status_code == 404, path
        for path in (
            "/seller/store/settings", "/seller/account", "/seller/store/preview",
            "/seller/products/1/edit", "/seller/products/new", "/seller/products",
        ):
            r = client.get(path, follow_redirects=False)
            assert r.status_code == 303 and r.headers["location"] == "/login", path
    finally:
        admin.__exit__(None, None, None)


def test_seller_subscription_requests_admin_approval_renewal_rejection_and_notes(client):
    assert signup(client, handle="subseller1", store="Sub Store One").status_code == 303
    assert onboard(client, slug="sub-store-one", name="Sub Store One").status_code == 303
    dashboard = client.get("/seller/dashboard")
    assert dashboard.status_code == 200 and "/seller/subscription" in dashboard.text
    page = client.get("/seller/subscription")
    assert page.status_code == 200
    for text in (
        "اشتراک فروشگاه", "پلن رایگان", '۰ <span class="stat-divider">/</span> ۱۰',
        "درخواست ارتقا به حرفه‌ای", "هنوز درخواست اشتراکی ثبت نکرده‌اید.",
    ):
        assert text in page.text, text
    token = csrf_from(page.text)
    with SessionLocal() as db:
        seller1 = db.scalar(select(User).where(User.instagram_handle == "subseller1"))
        store1 = db.scalar(select(Store).where(Store.slug == "sub-store-one"))
        assert seller1 is not None and store1 is not None
        seller1_id, store1_id = seller1.id, store1.id
        initial_sub = db.scalar(select(Subscription).where(
            Subscription.store_id == store1_id, Subscription.status == "active"
        ))
        assert initial_sub is not None and initial_sub.plan == "free"
        initial_sub_id = initial_sub.id

    assert client.post(
        "/seller/subscription/request", data={"csrf": "bad"}, headers=headers()
    ).status_code == 403
    assert client.post(
        "/seller/subscription/request", data={"csrf": token},
        headers=headers("http://evil.example"),
    ).status_code == 403
    r = client.post(
        "/seller/subscription/request", data={"csrf": token},
        headers=headers(), follow_redirects=False,
    )
    assert r.status_code == 303 and r.headers["location"] == "/seller/subscription?ok=subscription_requested"
    request_page = client.get(r.headers["location"])
    assert request_page.status_code == 200
    for text in (
        "درخواست اشتراک ثبت شد", "در انتظار بررسی", "لغو درخواست در انتظار",
        "ارتقا به حرفه‌ای",
    ):
        assert text in request_page.text, text
    with SessionLocal() as db:
        req1 = db.scalar(select(SubscriptionRequest).where(SubscriptionRequest.store_id == store1_id))
        assert req1 is not None
        req1_id = req1.id
        assert req1.status == "pending" and req1.plan == "pro" and req1.kind == "upgrade"
        assert req1.admin_note is None and req1.reviewed_at is None and req1.reviewed_by_user_id is None
        initial_sub = db.get(Subscription, initial_sub_id)
        assert initial_sub is not None and initial_sub.status == "active"
        assert db.scalar(select(func.count(Subscription.id)).where(
            Subscription.store_id == store1_id
        )) == 1
        audit = db.scalar(select(AuditLog).where(AuditLog.action == "subscription.requested"))
        assert audit is not None and audit.actor_user_id == seller1_id
        assert audit.entity_type == "subscription_request" and audit.entity_id == str(req1_id)
    assert client.post(
        "/seller/subscription/request", data={"csrf": token}, headers=headers()
    ).status_code == 409
    with SessionLocal() as db:
        assert db.scalar(select(func.count(SubscriptionRequest.id)).where(
            SubscriptionRequest.store_id == store1_id, SubscriptionRequest.status == "pending"
        )) == 1

    with client.__class__(client.app, base_url=ORIGIN) as seller2:
        assert signup(seller2, handle="subseller2", store="Sub Store Two").status_code == 303
        assert onboard(seller2, slug="sub-store-two", name="Sub Store Two").status_code == 303
        token2 = csrf_from(seller2.get("/seller/subscription").text)
        r = seller2.post(
            "/seller/subscription/request", data={"csrf": token2},
            headers=headers(), follow_redirects=False,
        )
        assert r.status_code == 303 and r.headers["location"] == "/seller/subscription?ok=subscription_requested"
        with SessionLocal() as db:
            store2 = db.scalar(select(Store).where(Store.slug == "sub-store-two"))
            assert store2 is not None
            store2_id = store2.id
            req2 = db.scalar(select(SubscriptionRequest).where(SubscriptionRequest.store_id == store2_id))
            assert req2 is not None and req2.status == "pending" and req2.kind == "upgrade"
            req2_id = req2.id
            sub2_initial_id = db.scalar(select(Subscription.id).where(
                Subscription.store_id == store2_id, Subscription.status == "active"
            ))
            assert sub2_initial_id is not None
        # Tenant isolation: another seller cannot cancel or approve this store's request.
        assert seller2.post(
            f"/seller/subscription/requests/{req1_id}/cancel",
            data={"csrf": token2}, headers=headers(),
        ).status_code == 404
        assert seller2.post(
            f"/admin/subscriptions/requests/{req1_id}/approve",
            data={"csrf": token2, "duration_days": "30"}, headers=headers(),
        ).status_code == 404
    with SessionLocal() as db:
        unchanged_req = db.get(SubscriptionRequest, req1_id)
        assert unchanged_req is not None and unchanged_req.status == "pending"

    admin_id = make_admin("subadmin@example.com")
    admin = login_as(client.app, "subadmin@example.com", "AdminPassword123!")
    try:
        overview = admin.get("/admin")
        assert overview.status_code == 200
        for text in ("درخواست‌های اشتراک", "حرفه‌ای منقضی‌شده"):
            assert text in overview.text
        listing = admin.get("/admin/subscriptions")
        assert listing.status_code == 200
        req1_fa, req2_fa = persian_digits(req1_id), persian_digits(req2_id)
        for text in (
            "اشتراک‌ها", "Sub Store One", "Sub Store Two", "sub-store-one",
            "subseller1", "subseller2", f"#{req1_fa}", f"#{req2_fa}", "در انتظار بررسی",
        ):
            assert text in listing.text, text
        assert f"#{req1_id}" not in listing.text and f"#{req2_id}" not in listing.text
        filtered = admin.get("/admin/subscriptions?status=pending&kind=upgrade&q=sub-store-one")
        assert filtered.status_code == 200
        assert f"#{req1_fa}" in filtered.text and "Sub Store One" in filtered.text
        assert "Sub Store Two" not in filtered.text
        empty = admin.get("/admin/subscriptions?status=approved&kind=renewal")
        assert empty.status_code == 200
        assert f"#{req1_fa}" not in empty.text and f"#{req2_fa}" not in empty.text
        assert "درخواست اشتراکی با این فیلترها پیدا نشد." in empty.text

        detail = admin.get(f"/admin/subscriptions/requests/{req1_id}")
        assert detail.status_code == 200
        for text in (
            "Sub Store One", "subseller1", "ارتقا به حرفه‌ای",
            "تصمیم‌گیری درباره درخواست", "تأیید و فعال‌سازی حرفه‌ای",
        ):
            assert text in detail.text, text
        admin_token = csrf_from(detail.text)
        confirm_approve = admin.post(
            f"/admin/subscriptions/requests/{req1_id}/confirm",
            data={
                "decision": "approve", "duration_days": "30",
                "admin_note": "یادداشت محرمانه تأیید", "csrf": admin_token,
                "next": f"/admin/subscriptions/requests/{req1_id}",
            },
            headers=headers(), follow_redirects=False,
        )
        assert confirm_approve.status_code == 200
        for text in (
            "تأیید و فعال‌سازی درخواست اشتراک", "۳۰ روز",
            "یادداشت محرمانه تأیید",
            f'action="/admin/subscriptions/requests/{req1_id}/approve"',
            'name="duration_days" value="30"',
        ):
            assert text in confirm_approve.text, text
        with SessionLocal() as db:
            not_yet = db.get(SubscriptionRequest, req1_id)
            assert not_yet is not None and not_yet.status == "pending" and not_yet.admin_note is None
            initial_sub = db.get(Subscription, initial_sub_id)
            assert initial_sub is not None and initial_sub.status == "active"

        for duration in ("0", "3651", "abc"):
            assert admin.post(
                f"/admin/subscriptions/requests/{req1_id}/approve",
                data={"duration_days": duration, "csrf": admin_token},
                headers=headers(),
            ).status_code == 400
        assert admin.post(
            f"/admin/subscriptions/requests/{req1_id}/approve",
            data={"duration_days": "30", "admin_note": "x" * 1001, "csrf": admin_token},
            headers=headers(),
        ).status_code == 400
        assert admin.post(
            f"/admin/subscriptions/requests/{req1_id}/approve",
            data={"duration_days": "30", "csrf": "bad"}, headers=headers(),
        ).status_code == 403
        assert admin.post(
            f"/admin/subscriptions/requests/{req1_id}/confirm",
            data={"decision": "maybe", "csrf": admin_token}, headers=headers(),
        ).status_code == 400
        assert admin.get("/admin/subscriptions/requests/999999").status_code == 404
        with SessionLocal() as db:
            pending_req = db.get(SubscriptionRequest, req1_id)
            assert pending_req is not None and pending_req.status == "pending"

        approved_at = datetime.now(timezone.utc)
        r = admin.post(
            f"/admin/subscriptions/requests/{req1_id}/approve",
            data={
                "duration_days": "30", "admin_note": "یادداشت محرمانه تأیید",
                "csrf": admin_token, "next": f"/admin/subscriptions/requests/{req1_id}",
            },
            headers=headers(), follow_redirects=False,
        )
        assert r.status_code == 303
        assert r.headers["location"] == f"/admin/subscriptions/requests/{req1_id}?ok=request_approved"
        approved_detail = admin.get(r.headers["location"])
        assert approved_detail.status_code == 200
        for text in ("درخواست اشتراک تأیید شد", "تأییدشده", "یادداشت محرمانه تأیید"):
            assert text in approved_detail.text, text
        with SessionLocal() as db:
            approved_req = db.get(SubscriptionRequest, req1_id)
            assert approved_req is not None and approved_req.status == "approved"
            assert approved_req.admin_note == "یادداشت محرمانه تأیید"
            assert approved_req.reviewed_by_user_id == admin_id and approved_req.reviewed_at is not None
            old_sub = db.get(Subscription, initial_sub_id)
            assert old_sub is not None and old_sub.status == "expired"
            active_pro = db.scalar(select(Subscription).where(
                Subscription.store_id == store1_id, Subscription.status == "active"
            ))
            assert active_pro is not None and active_pro.plan == "pro" and active_pro.product_limit is None
            assert active_pro.starts_at is not None and active_pro.ends_at is not None
            assert abs((active_pro.ends_at - (approved_at + timedelta(days=30))).total_seconds()) < 15
            approved_log = db.scalar(select(AuditLog).where(
                AuditLog.action == "subscription.request_approved"
            ).order_by(AuditLog.id.desc()))
            assert approved_log is not None and approved_log.actor_user_id == admin_id
            assert approved_log.entity_id == str(req1_id)
            changed_logs = db.scalars(select(AuditLog).where(
                AuditLog.action == "subscription.changed", AuditLog.entity_type == "store",
                AuditLog.entity_id == str(store1_id),
            )).all()
            assert len(changed_logs) == 1 and changed_logs[0].actor_user_id == admin_id
            other_req = db.get(SubscriptionRequest, req2_id)
            assert other_req is not None and other_req.status == "pending"
            other_sub = db.get(Subscription, sub2_initial_id)
            assert other_sub is not None and other_sub.status == "active" and other_sub.plan == "free"
            pro_id = active_pro.id
        assert admin.post(
            f"/admin/subscriptions/requests/{req1_id}/approve",
            data={"duration_days": "30", "csrf": admin_token}, headers=headers(),
        ).status_code == 409
        assert admin.post(
            f"/admin/subscriptions/requests/{req1_id}/reject",
            data={"admin_note": "late", "csrf": admin_token}, headers=headers(),
        ).status_code == 409

        pro_after = client.get("/seller/subscription")
        assert pro_after.status_code == 200
        for text in (
            "حرفه‌ای", "نامحدود", "روز باقی‌مانده", "تأییدشده",
            "درخواست تمدید حرفه‌ای",
        ):
            assert text in pro_after.text, text
        assert "یادداشت محرمانه تأیید" not in pro_after.text
        renewal_token = csrf_from(pro_after.text)
        with SessionLocal() as db:
            old_pro = db.get(Subscription, pro_id)
            assert old_pro is not None
            old_pro_end = old_pro.ends_at
            assert old_pro_end is not None
        r = client.post(
            "/seller/subscription/request", data={"csrf": renewal_token},
            headers=headers(), follow_redirects=False,
        )
        assert r.status_code == 303 and r.headers["location"] == "/seller/subscription?ok=subscription_requested"
        with SessionLocal() as db:
            req3 = db.scalar(select(SubscriptionRequest).where(
                SubscriptionRequest.store_id == store1_id, SubscriptionRequest.status == "pending"
            ))
            assert req3 is not None and req3.plan == "pro" and req3.kind == "renewal"
            req3_id = req3.id
        assert client.post(
            "/seller/subscription/request", data={"csrf": renewal_token}, headers=headers()
        ).status_code == 409
        r = admin.post(
            f"/admin/subscriptions/requests/{req3_id}/confirm",
            data={
                "decision": "approve", "duration_days": "30", "admin_note": "تمدید شد",
                "csrf": admin_token,
            },
            headers=headers(), follow_redirects=False,
        )
        assert r.status_code == 200 and "تمدید از تاریخ پایان اشتراک فعال" in r.text
        r = admin.post(
            f"/admin/subscriptions/requests/{req3_id}/approve",
            data={"duration_days": "30", "admin_note": "تمدید شد", "csrf": admin_token},
            headers=headers(), follow_redirects=False,
        )
        assert r.status_code == 303
        assert r.headers["location"] == f"/admin/subscriptions/requests/{req3_id}?ok=request_approved"
        with SessionLocal() as db:
            old_pro = db.get(Subscription, pro_id)
            assert old_pro is not None and old_pro.status == "expired"
            renewed = db.scalar(select(Subscription).where(
                Subscription.store_id == store1_id, Subscription.status == "active"
            ))
            assert renewed is not None and renewed.plan == "pro"
            assert renewed.ends_at == old_pro_end + timedelta(days=30)
            assert db.scalar(select(func.count(Subscription.id)).where(
                Subscription.store_id == store1_id, Subscription.status == "active"
            )) == 1

        with SessionLocal() as db:
            sub2_before = db.get(Subscription, sub2_initial_id)
            assert sub2_before is not None
            sub2_snapshot = (
                sub2_before.status, sub2_before.plan, sub2_before.ends_at,
                db.scalar(select(func.count(Subscription.id)).where(
                    Subscription.store_id == store2_id
                )),
            )
        reject_confirm = admin.post(
            f"/admin/subscriptions/requests/{req2_id}/confirm",
            data={
                "decision": "reject", "admin_note": "یادداشت رد",
                "csrf": admin_token, "next": f"/admin/subscriptions/requests/{req2_id}",
            },
            headers=headers(), follow_redirects=False,
        )
        assert reject_confirm.status_code == 200
        assert "رد درخواست اشتراک" in reject_confirm.text
        assert "پلن فروشگاه، تاریخ پایان اشتراک و محصولات آن هیچ تغییری نمی‌کنند" in reject_confirm.text
        with SessionLocal() as db:
            pending_req2 = db.get(SubscriptionRequest, req2_id)
            assert pending_req2 is not None and pending_req2.status == "pending"
        r = admin.post(
            f"/admin/subscriptions/requests/{req2_id}/reject",
            data={
                "admin_note": "یادداشت رد", "csrf": admin_token,
                "next": f"/admin/subscriptions/requests/{req2_id}",
            },
            headers=headers(), follow_redirects=False,
        )
        assert r.status_code == 303
        assert r.headers["location"] == f"/admin/subscriptions/requests/{req2_id}?ok=request_rejected"
        rejected_detail = admin.get(r.headers["location"])
        assert rejected_detail.status_code == 200
        for text in ("درخواست اشتراک رد شد", "ردشده"):
            assert text in rejected_detail.text
        with SessionLocal() as db:
            rejected_req = db.get(SubscriptionRequest, req2_id)
            assert rejected_req is not None and rejected_req.status == "rejected"
            assert rejected_req.admin_note == "یادداشت رد"
            assert rejected_req.reviewed_by_user_id == admin_id and rejected_req.reviewed_at is not None
            sub2_after = db.get(Subscription, sub2_initial_id)
            assert sub2_after is not None
            after_snapshot = (
                sub2_after.status, sub2_after.plan, sub2_after.ends_at,
                db.scalar(select(func.count(Subscription.id)).where(
                    Subscription.store_id == store2_id
                )),
            )
            assert after_snapshot == sub2_snapshot
            assert db.scalar(select(func.count(AuditLog.id)).where(
                AuditLog.entity_type == "store", AuditLog.entity_id == str(store2_id),
                AuditLog.action == "subscription.changed",
            )) == 0
            rejected_log = db.scalar(select(AuditLog).where(
                AuditLog.action == "subscription.request_rejected"
            ))
            assert rejected_log is not None and rejected_log.actor_user_id == admin_id
            assert rejected_log.entity_id == str(req2_id)
        assert admin.post(
            f"/admin/subscriptions/requests/{req2_id}/approve",
            data={"duration_days": "30", "csrf": admin_token}, headers=headers(),
        ).status_code == 409
        assert admin.post(
            f"/admin/subscriptions/requests/{req2_id}/reject",
            data={"admin_note": "again", "csrf": admin_token}, headers=headers(),
        ).status_code == 409
        r = admin.post(
            f"/admin/subscriptions/requests/{req2_id}/note",
            data={
                "admin_note": "یادداشت تکمیلی", "csrf": admin_token,
                "next": f"/admin/subscriptions/requests/{req2_id}",
            },
            headers=headers(), follow_redirects=False,
        )
        assert r.status_code == 303
        assert r.headers["location"] == f"/admin/subscriptions/requests/{req2_id}?ok=request_noted"
        noted = admin.get(r.headers["location"])
        assert noted.status_code == 200
        for text in ("یادداشت درخواست اشتراک ذخیره شد", "یادداشت تکمیلی"):
            assert text in noted.text
        assert admin.post(
            f"/admin/subscriptions/requests/{req2_id}/note",
            data={"admin_note": "x" * 1001, "csrf": admin_token}, headers=headers(),
        ).status_code == 400
        assert admin.post(
            f"/admin/subscriptions/requests/{req2_id}/note",
            data={"admin_note": "x", "csrf": "bad"}, headers=headers(),
        ).status_code == 403
        with SessionLocal() as db:
            noted_req = db.get(SubscriptionRequest, req2_id)
            assert noted_req is not None and noted_req.status == "rejected"
            assert noted_req.admin_note == "یادداشت تکمیلی"
            assert db.scalar(select(func.count(AuditLog.id)).where(
                AuditLog.action == "subscription.request_noted"
            )) == 1
    finally:
        admin.__exit__(None, None, None)

    seller2_after = login_as(client.app, "subseller2", "Password123!")
    try:
        page2 = seller2_after.get("/seller/subscription")
        assert page2.status_code == 200
        assert "رایگان" in page2.text and "ردشده" in page2.text
        assert "یادداشت تکمیلی" not in page2.text and "یادداشت رد" not in page2.text
        assert "در انتظار بررسی" not in page2.text
    finally:
        seller2_after.__exit__(None, None, None)


def test_subscription_cancel_expired_pro_fallback_quota_and_rate_limits(client):
    assert signup(client, handle="quotaseller", store="Quota Store").status_code == 303
    assert onboard(client, slug="quota-store", name="Quota Store").status_code == 303
    with SessionLocal() as db:
        seller = db.scalar(select(User).where(User.instagram_handle == "quotaseller"))
        store = db.scalar(select(Store).where(Store.slug == "quota-store"))
        assert seller is not None and store is not None
        seller_id, store_id = seller.id, store.id
        cat = db.scalar(select(Category.id).order_by(Category.id))
        for n in range(10):
            db.add(Product(
                store_id=store_id, category_id=cat, title=f"Free Product {n}",
                description="x", price_toman=10000, sku=f"FREE-{n}",
                is_available=True, is_active=True, status="draft",
            ))
        archived = Product(
            store_id=store_id, category_id=cat, title="Archived Extra",
            description="x", price_toman=10000, sku="FREE-ARCH",
            is_available=True, is_active=True, status="archived",
        )
        db.add(archived)
        db.flush()
        db.add(ProductImage(
            product_id=archived.id, storage_key="a" * 48 + ".webp",
            mime_type="image/webp", size_bytes=1, sort_order=0,
        ))
        db.commit()
        archived_id = archived.id

    page = client.get("/seller/subscription")
    assert page.status_code == 200
    assert '۱۰ <span class="stat-divider">/</span> ۱۰' in page.text
    assert "سقف پلن رایگان ۱۰ محصول فعال است" in page.text
    assert "اشتراک حرفه‌ای منقضی شده است" not in page.text
    token = csrf_from(page.text)
    media_before = {p.name for p in MEDIA.glob("*.webp")}
    r = create_product(client, title="Blocked Free", sku="BLOCKED-1", status="draft")
    assert r.status_code == 200 and "در پلن رایگان حداکثر ۱۰ محصول فعال دارید." in r.text
    assert {p.name for p in MEDIA.glob("*.webp")} == media_before
    assert client.post(
        f"/seller/products/{archived_id}/restore", data={"csrf": token}, headers=headers()
    ).status_code == 409
    with SessionLocal() as db:
        assert db.scalar(select(func.count(Product.id)).where(
            Product.store_id == store_id
        )) == 11
        archived_after = db.get(Product, archived_id)
        assert archived_after is not None and archived_after.status == "archived"

    r = client.post(
        "/seller/subscription/request", data={"csrf": token},
        headers=headers(), follow_redirects=False,
    )
    assert r.status_code == 303
    with SessionLocal() as db:
        req = db.scalar(select(SubscriptionRequest).where(
            SubscriptionRequest.store_id == store_id, SubscriptionRequest.status == "pending"
        ))
        assert req is not None
        req_id = req.id
    assert client.post(
        f"/seller/subscription/requests/{req_id}/cancel",
        data={"csrf": "bad"}, headers=headers(),
    ).status_code == 403
    assert client.post(
        f"/seller/subscription/requests/{req_id}/cancel",
        data={"csrf": token}, headers=headers("http://evil.example"),
    ).status_code == 403
    r = client.post(
        f"/seller/subscription/requests/{req_id}/cancel",
        data={"csrf": token}, headers=headers(), follow_redirects=False,
    )
    assert r.status_code == 303 and r.headers["location"] == "/seller/subscription?ok=subscription_cancelled"
    cancelled_page = client.get(r.headers["location"])
    assert cancelled_page.status_code == 200
    for text in ("درخواست در انتظار اشتراک لغو شد.", "لغوشده"):
        assert text in cancelled_page.text
    with SessionLocal() as db:
        cancelled = db.get(SubscriptionRequest, req_id)
        assert cancelled is not None and cancelled.status == "cancelled"
        assert cancelled.reviewed_at is not None and cancelled.reviewed_by_user_id is None
        assert db.scalar(select(AuditLog.id).where(
            AuditLog.action == "subscription.request_cancelled",
            AuditLog.actor_user_id == seller_id,
        )) is not None
        assert db.scalar(select(func.count(Subscription.id)).where(
            Subscription.store_id == store_id, Subscription.status == "active"
        )) == 1
    assert client.post(
        f"/seller/subscription/requests/{req_id}/cancel",
        data={"csrf": token}, headers=headers(),
    ).status_code == 409

    r = client.post(
        "/seller/subscription/request", data={"csrf": token},
        headers=headers(), follow_redirects=False,
    )
    assert r.status_code == 303
    with SessionLocal() as db:
        pending_req = db.scalar(select(SubscriptionRequest).where(
            SubscriptionRequest.store_id == store_id, SubscriptionRequest.status == "pending"
        ))
        assert pending_req is not None
        pending_req_id = pending_req.id
    admin_id = make_admin("quotaadmin@example.com")
    admin = login_as(client.app, "quotaadmin@example.com", "AdminPassword123!")
    try:
        admin_token = csrf_from(admin.get(f"/admin/stores/{store_id}").text)
        r = admin.post(
            f"/admin/subscriptions/requests/{pending_req_id}/approve",
            data={"duration_days": "30", "admin_note": "تأیید", "csrf": admin_token},
            headers=headers(), follow_redirects=False,
        )
        assert r.status_code == 303
        with SessionLocal() as db:
            active_pro = db.scalar(select(Subscription).where(
                Subscription.store_id == store_id, Subscription.status == "active"
            ))
            assert active_pro is not None and active_pro.plan == "pro"
            pro_id = active_pro.id

        dashboard = client.get("/seller/dashboard")
        assert dashboard.status_code == 200 and "محصولات فعال نامحدود" in dashboard.text
        pro_page = client.get("/seller/subscription")
        assert pro_page.status_code == 200
        assert "روز باقی‌مانده" in pro_page.text
        assert '۱۰ <span class="stat-divider">/</span> نامحدود' in pro_page.text
        pro_token = csrf_from(pro_page.text)
        r = create_product(client, title="Pro Product", sku="PRO-1", status="draft")
        assert r.status_code == 303 and r.headers["location"] == "/seller/products?ok=product_draft"
        r = client.post(
            f"/seller/products/{archived_id}/restore",
            data={"csrf": pro_token}, headers=headers(), follow_redirects=False,
        )
        assert r.status_code == 303 and r.headers["location"] == "/seller/products?ok=product_restored"
        with SessionLocal() as db:
            assert db.scalar(select(func.count(Product.id)).where(
                Product.store_id == store_id
            )) == 12
            restored = db.get(Product, archived_id)
            assert restored is not None and restored.status == "draft"
            assert db.scalar(select(func.count(Product.id)).where(
                Product.store_id == store_id, Product.is_active == True,
                Product.status != "archived",
            )) == 12

        with SessionLocal() as db:
            pro = db.get(Subscription, pro_id)
            assert pro is not None
            pro.ends_at = datetime.now(timezone.utc) - timedelta(hours=1)
            db.commit()
        expired_page = client.get("/seller/subscription")
        assert expired_page.status_code == 200
        for text in (
            "اشتراک حرفه‌ای منقضی شده است", "پایان اشتراک حرفه‌ای",
            "پلن رایگان", "منقضی", "درخواست تمدید حرفه‌ای",
        ):
            assert text in expired_page.text, text
        assert '۱۲ <span class="stat-divider">/</span> ۱۰' in expired_page.text
        with SessionLocal() as db:
            expired_pro = db.get(Subscription, pro_id)
            assert expired_pro is not None and expired_pro.status == "expired"
            active_free = db.scalar(select(Subscription).where(
                Subscription.store_id == store_id, Subscription.status == "active"
            ))
            assert active_free is not None and active_free.plan == "free"
            assert active_free.product_limit == 10
            assert db.scalar(select(func.count(Product.id)).where(
                Product.store_id == store_id
            )) == 12
            system_log = db.scalar(select(AuditLog).where(
                AuditLog.action == "subscription.changed", AuditLog.entity_type == "store",
                AuditLog.entity_id == str(store_id), AuditLog.actor_user_id.is_(None),
            ).order_by(AuditLog.id.desc()))
            assert system_log is not None
        with SessionLocal() as db:
            cat = db.scalar(select(Category.id).order_by(Category.id))
            blocked_restore = Product(
                store_id=store_id, category_id=cat, title="Expired Extra",
                description="x", price_toman=10000, sku="EXP-ARCH",
                is_available=True, is_active=True, status="archived",
            )
            db.add(blocked_restore)
            db.flush()
            db.add(ProductImage(
                product_id=blocked_restore.id, storage_key="b" * 48 + ".webp",
                mime_type="image/webp", size_bytes=1, sort_order=0,
            ))
            db.commit()
            blocked_restore_id = blocked_restore.id
        media_before = {p.name for p in MEDIA.glob("*.webp")}
        r = create_product(client, title="Blocked Expired", sku="BLOCKED-2", status="draft")
        assert r.status_code == 200 and "در پلن رایگان حداکثر ۱۰ محصول فعال دارید." in r.text
        assert {p.name for p in MEDIA.glob("*.webp")} == media_before
        assert client.post(
            f"/seller/products/{blocked_restore_id}/restore",
            data={"csrf": pro_token}, headers=headers(),
        ).status_code == 409
        with SessionLocal() as db:
            assert db.scalar(select(func.count(Product.id)).where(
                Product.store_id == store_id
            )) == 13
            still_archived = db.get(Product, blocked_restore_id)
            assert still_archived is not None and still_archived.status == "archived"

        renewal_token = csrf_from(expired_page.text)
        r = client.post(
            "/seller/subscription/request", data={"csrf": renewal_token},
            headers=headers(), follow_redirects=False,
        )
        assert r.status_code == 303
        with SessionLocal() as db:
            renewal = db.scalar(select(SubscriptionRequest).where(
                SubscriptionRequest.store_id == store_id,
                SubscriptionRequest.status == "pending",
            ))
            assert renewal is not None and renewal.plan == "pro" and renewal.kind == "renewal"
            renewal_id = renewal.id

        expired_stores = admin.get("/admin/stores?plan=expired")
        assert expired_stores.status_code == 200 and "Quota Store" in expired_stores.text
        pro_stores = admin.get("/admin/stores?plan=pro")
        assert pro_stores.status_code == 200 and "Quota Store" not in pro_stores.text
        subscriptions_page = admin.get("/admin/subscriptions")
        assert subscriptions_page.status_code == 200
        for text in (
            "Quota Store", "فروشگاه‌های با اشتراک حرفه‌ای منقضی‌شده",
            "در انتظار بررسی",
        ):
            assert text in subscriptions_page.text, text
        detail = admin.get(f"/admin/stores/{store_id}")
        assert detail.status_code == 200 and "حرفه‌ای منقضی‌شده" in detail.text
        request_detail = admin.get(f"/admin/subscriptions/requests/{renewal_id}")
        assert request_detail.status_code == 200 and "تمدید حرفه‌ای" in request_detail.text

        # Wire the new seller and admin subscription rate-limit scopes.
        with SessionLocal() as db:
            seller_buckets = db.scalars(select(RateLimitBucket).where(
                RateLimitBucket.key.like("subscription-request:%")
            )).all()
            assert seller_buckets
            for bucket in seller_buckets:
                bucket.count = 20
            db.commit()
        assert client.post(
            "/seller/subscription/request", data={"csrf": renewal_token}, headers=headers()
        ).status_code == 429
        with SessionLocal() as db:
            admin_buckets = db.scalars(select(RateLimitBucket).where(
                RateLimitBucket.key.like("admin-subscription:%")
            )).all()
            assert admin_buckets
            for bucket in admin_buckets:
                bucket.count = 120
            db.commit()
        assert admin.post(
            f"/admin/subscriptions/requests/{renewal_id}/note",
            data={"admin_note": "x", "csrf": admin_token}, headers=headers(),
        ).status_code == 429
    finally:
        admin.__exit__(None, None, None)


def test_admin_manual_plan_confirmation_extension_limits_and_role_boundaries(client):
    assert signup(client, handle="manualseller", store="Manual Store").status_code == 303
    assert onboard(client, slug="manual-store", name="Manual Store").status_code == 303
    assert create_product(client, title="Keep Me Product", sku="KEEP-1").status_code == 303
    with SessionLocal() as db:
        store = db.scalar(select(Store).where(Store.slug == "manual-store"))
        assert store is not None
        store_id = store.id
        product_id = db.scalar(select(Product.id).where(Product.sku == "KEEP-1"))
        assert product_id is not None
        active = db.scalar(select(Subscription).where(
            Subscription.store_id == store_id, Subscription.status == "active"
        ))
        assert active is not None and active.plan == "free"
        free_id = active.id
    seller_token = csrf_from(client.get("/seller/subscription").text)
    admin_id = make_admin("manualadmin@example.com")
    admin = login_as(client.app, "manualadmin@example.com", "AdminPassword123!")
    try:
        assert client.get("/admin/subscriptions").status_code == 404
        assert admin.get("/seller/subscription").status_code == 404
        admin_token = csrf_from(admin.get("/admin").text)
        assert admin.post(
            "/seller/subscription/request", data={"csrf": admin_token}, headers=headers()
        ).status_code == 404
        for path in (
            f"/admin/stores/{store_id}/plan/confirm",
            f"/admin/stores/{store_id}/plan",
        ):
            assert client.post(
                path, data={"plan": "pro", "duration_days": "30", "csrf": seller_token},
                headers=headers(),
            ).status_code == 404
        for action in ("confirm", "approve", "reject", "note"):
            path = (
                f"/admin/subscriptions/requests/1/{action}"
                if action != "confirm"
                else "/admin/subscriptions/requests/1/confirm"
            )
            assert client.post(
                path, data={"csrf": seller_token, "duration_days": "30", "decision": "approve"},
                headers=headers(),
            ).status_code == 404
        with client.__class__(client.app, base_url=ORIGIN) as anon:
            for path in ("/seller/subscription", "/admin/subscriptions"):
                r = anon.get(path, follow_redirects=False)
                assert r.status_code == 303 and r.headers["location"] == "/login"
        for path in (f"/admin/stores/{store_id}/plan/confirm", f"/admin/stores/{store_id}/plan"):
            assert admin.post(
                path, data={"plan": "pro", "duration_days": "30", "csrf": "bad"},
                headers=headers(),
            ).status_code == 403
            assert admin.post(
                path, data={"plan": "pro", "duration_days": "30", "csrf": admin_token},
                headers=headers("http://evil.example"),
            ).status_code == 403

        confirm = admin.post(
            f"/admin/stores/{store_id}/plan/confirm",
            data={
                "plan": "pro", "duration_days": "60", "csrf": admin_token,
                "next": f"/admin/stores/{store_id}",
            },
            headers=headers(), follow_redirects=False,
        )
        assert confirm.status_code == 200
        for text in (
            "تأیید تغییر پلن فروشگاه", "۶۰ روز",
            "شروع دوره جدید از زمان فعال‌سازی",
            'name="duration_days" value="60"',
            f'action="/admin/stores/{store_id}/plan"',
        ):
            assert text in confirm.text, text
        with SessionLocal() as db:
            current = db.scalar(select(Subscription).where(
                Subscription.store_id == store_id, Subscription.status == "active"
            ))
            assert current is not None and current.plan == "free" and current.id == free_id
        assert admin.post(
            f"/admin/stores/{store_id}/plan/confirm",
            data={"plan": "pro", "ends_at": "", "duration_days": "", "csrf": admin_token},
            headers=headers(),
        ).status_code == 400
        assert admin.post(
            f"/admin/stores/{store_id}/plan/confirm",
            data={"plan": "pro", "duration_days": "3651", "csrf": admin_token},
            headers=headers(),
        ).status_code == 400
        assert admin.post(
            f"/admin/stores/{store_id}/plan/confirm",
            data={"plan": "enterprise", "csrf": admin_token}, headers=headers(),
        ).status_code == 400
        assert admin.post(
            f"/admin/stores/{store_id}/plan",
            data={"plan": "pro", "duration_days": "0", "csrf": admin_token}, headers=headers(),
        ).status_code == 400
        assert admin.post(
            f"/admin/stores/{store_id}/plan",
            data={"plan": "pro", "ends_at": "", "csrf": admin_token}, headers=headers(),
        ).status_code == 400

        before = datetime.now(timezone.utc)
        r = admin.post(
            f"/admin/stores/{store_id}/plan",
            data={
                "plan": "pro", "duration_days": "60", "csrf": admin_token,
                "next": f"/admin/stores/{store_id}",
            },
            headers=headers(), follow_redirects=False,
        )
        assert r.status_code == 303 and r.headers["location"] == f"/admin/stores/{store_id}?ok=plan"
        after_detail = admin.get(r.headers["location"])
        assert after_detail.status_code == 200 and "پلن فروشگاه به‌روزرسانی شد." in after_detail.text
        with SessionLocal() as db:
            old_free = db.get(Subscription, free_id)
            assert old_free is not None and old_free.status == "expired"
            pro = db.scalar(select(Subscription).where(
                Subscription.store_id == store_id, Subscription.status == "active"
            ))
            assert pro is not None and pro.plan == "pro" and pro.product_limit is None
            assert pro.ends_at is not None
            assert abs((pro.ends_at - (before + timedelta(days=60))).total_seconds()) < 15
            pro_id, pro_end = pro.id, pro.ends_at
            log = db.scalar(select(AuditLog).where(
                AuditLog.action == "subscription.changed", AuditLog.entity_id == str(store_id),
                AuditLog.actor_user_id == admin_id,
            ))
            assert log is not None

        r = admin.post(
            f"/admin/stores/{store_id}/plan/confirm",
            data={"plan": "pro", "duration_days": "30", "csrf": admin_token},
            headers=headers(), follow_redirects=False,
        )
        assert r.status_code == 200 and "تمدید از تاریخ پایان اشتراک فعال" in r.text
        r = admin.post(
            f"/admin/stores/{store_id}/plan",
            data={"plan": "pro", "duration_days": "30", "csrf": admin_token},
            headers=headers(), follow_redirects=False,
        )
        assert r.status_code == 303 and r.headers["location"] == "/admin"
        with SessionLocal() as db:
            old_pro = db.get(Subscription, pro_id)
            assert old_pro is not None and old_pro.status == "expired"
            extended = db.scalar(select(Subscription).where(
                Subscription.store_id == store_id, Subscription.status == "active"
            ))
            assert extended is not None and extended.plan == "pro"
            assert extended.ends_at == pro_end + timedelta(days=30)
            ext_id, ext_end = extended.id, extended.ends_at
            assert ext_end is not None
        too_early = ext_end - timedelta(days=1)
        early_raw = too_early.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M")
        assert admin.post(
            f"/admin/stores/{store_id}/plan",
            data={"plan": "pro", "ends_at": early_raw, "csrf": admin_token},
            headers=headers(),
        ).status_code == 400
        assert admin.post(
            f"/admin/stores/{store_id}/plan/confirm",
            data={"plan": "pro", "ends_at": early_raw, "csrf": admin_token},
            headers=headers(),
        ).status_code == 400
        with SessionLocal() as db:
            after_early = db.scalar(select(Subscription).where(
                Subscription.store_id == store_id, Subscription.status == "active"
            ))
            assert after_early is not None and after_early.id == ext_id
            assert after_early.ends_at == ext_end

        manual_end = (datetime.now(timezone.utc) + timedelta(days=200)).replace(second=0, microsecond=0)
        manual_raw = manual_end.strftime("%Y-%m-%dT%H:%M")
        manual_confirm = admin.post(
            f"/admin/stores/{store_id}/plan/confirm",
            data={"plan": "pro", "ends_at": manual_raw, "csrf": admin_token},
            headers=headers(), follow_redirects=False,
        )
        assert manual_confirm.status_code == 200
        assert "تاریخ پایان دستی" in manual_confirm.text
        assert 'name="ends_at"' in manual_confirm.text and 'name="duration_days"' not in manual_confirm.text
        r = admin.post(
            f"/admin/stores/{store_id}/plan",
            data={"plan": "pro", "ends_at": manual_raw, "csrf": admin_token},
            headers=headers(), follow_redirects=False,
        )
        assert r.status_code == 303
        with SessionLocal() as db:
            manual_pro = db.scalar(select(Subscription).where(
                Subscription.store_id == store_id, Subscription.status == "active"
            ))
            assert manual_pro is not None and manual_pro.plan == "pro"
            assert manual_pro.ends_at == manual_end
            manual_id = manual_pro.id

        free_confirm = admin.post(
            f"/admin/stores/{store_id}/plan/confirm",
            data={"plan": "free", "ends_at": "", "csrf": admin_token},
            headers=headers(), follow_redirects=False,
        )
        assert free_confirm.status_code == 200
        for text in (
            "با تغییر به پلن رایگان",
            "پایان اشتراک فعال و فعال‌سازی پلن رایگان",
        ):
            assert text in free_confirm.text
        with SessionLocal() as db:
            still_pro = db.scalar(select(Subscription).where(
                Subscription.store_id == store_id, Subscription.status == "active"
            ))
            assert still_pro is not None and still_pro.plan == "pro"
        r = admin.post(
            f"/admin/stores/{store_id}/plan",
            data={"plan": "free", "ends_at": "", "csrf": admin_token, "next": "/admin/stores"},
            headers=headers(), follow_redirects=False,
        )
        assert r.status_code == 303 and r.headers["location"] == "/admin/stores?ok=plan"
        assert "پلن فروشگاه به‌روزرسانی شد." in admin.get(r.headers["location"]).text
        with SessionLocal() as db:
            ended_pro = db.get(Subscription, manual_id)
            assert ended_pro is not None and ended_pro.status == "expired"
            active_free = db.scalar(select(Subscription).where(
                Subscription.store_id == store_id, Subscription.status == "active"
            ))
            assert active_free is not None and active_free.plan == "free"
            assert active_free.product_limit == 10 and active_free.ends_at is None
            kept = db.get(Product, product_id)
            assert kept is not None and kept.is_active is True and kept.title == "Keep Me Product"
            free_id2 = active_free.id

        with SessionLocal() as db:
            current_free = db.get(Subscription, free_id2)
            assert current_free is not None
            current_free.status = "expired"
            unlimited = Subscription(
                store_id=store_id, plan="pro", status="active",
                starts_at=datetime.now(timezone.utc), ends_at=None, product_limit=None,
            )
            db.add(unlimited)
            db.flush()
            db.commit()
            unlimited_id = unlimited.id
        unlimited_confirm = admin.post(
            f"/admin/stores/{store_id}/plan/confirm",
            data={"plan": "pro", "duration_days": "30", "csrf": admin_token},
            headers=headers(), follow_redirects=False,
        )
        assert unlimited_confirm.status_code == 200 and "نامحدود" in unlimited_confirm.text
        r = admin.post(
            f"/admin/stores/{store_id}/plan",
            data={"plan": "pro", "duration_days": "30", "csrf": admin_token},
            headers=headers(), follow_redirects=False,
        )
        assert r.status_code == 303
        with SessionLocal() as db:
            old_unlimited = db.get(Subscription, unlimited_id)
            assert old_unlimited is not None and old_unlimited.status == "expired"
            final_active = db.scalar(select(Subscription).where(
                Subscription.store_id == store_id, Subscription.status == "active"
            ))
            assert final_active is not None and final_active.plan == "pro"
            assert final_active.ends_at is None and final_active.product_limit is None
            assert (db.scalar(select(func.count(AuditLog.id)).where(
                AuditLog.action == "subscription.changed", AuditLog.entity_id == str(store_id),
                AuditLog.actor_user_id == admin_id,
            )) or 0) >= 4
    finally:
        admin.__exit__(None, None, None)


def test_localization_jalali_digits_tehran_and_parsing():
    assert gregorian_to_jalali(2024, 3, 19) == (1402, 12, 29)
    assert gregorian_to_jalali(2024, 3, 20) == (1403, 1, 1)
    assert gregorian_to_jalali(2025, 3, 20) == (1403, 12, 30)
    assert gregorian_to_jalali(2025, 3, 21) == (1404, 1, 1)
    assert gregorian_to_jalali(2026, 3, 20) == (1404, 12, 29)
    assert gregorian_to_jalali(2026, 3, 21) == (1405, 1, 1)
    assert jalali_to_gregorian(1403, 12, 30) == (2025, 3, 20)
    assert jalali_to_gregorian(1404, 12, 29) == (2026, 3, 20)
    assert jalali_to_gregorian(1405, 1, 1) == (2026, 3, 21)

    day = date(1970, 1, 1)
    last = date(2050, 12, 31)
    while day <= last:
        jalali = gregorian_to_jalali(day.year, day.month, day.day)
        assert jalali_to_gregorian(*jalali) == (day.year, day.month, day.day)
        day += timedelta(days=1)

    assert format_jalali_date(date(2026, 12, 24)) == "۳ دی ۱۴۰۵"
    assert format_jalali_date(datetime(2026, 12, 24)) == "۳ دی ۱۴۰۵"
    assert format_jalali_date(datetime(2026, 12, 24, 20, 30, tzinfo=timezone.utc)) == "۴ دی ۱۴۰۵"
    assert format_jalali_datetime(datetime(2026, 12, 24, 20, 0, tzinfo=timezone.utc)) == "۳ دی ۱۴۰۵، ۲۳:۳۰"
    assert format_jalali_datetime(datetime(2026, 12, 24, 20, 30, tzinfo=timezone.utc)) == "۴ دی ۱۴۰۵، ۰۰:۰۰"
    assert format_jalali_datetime(datetime(2026, 12, 24, 20, 30)) == "۴ دی ۱۴۰۵، ۰۰:۰۰"
    assert format_jalali_datetime(
        datetime(2026, 12, 25, 0, 0, tzinfo=timezone(timedelta(hours=3, minutes=30)))
    ) == "۴ دی ۱۴۰۵، ۰۰:۰۰"
    assert format_jalali_datetime(
        datetime(2026, 12, 24, 20, 30, 5, tzinfo=timezone.utc), seconds=True
    ) == "۴ دی ۱۴۰۵، ۰۰:۰۰:۰۵"
    assert format_jalali_time(time(9, 5)) == "۰۹:۰۵"
    assert format_jalali_date(None) == "—"
    assert format_jalali_date("2026-12-24") == "—"
    assert format_jalali_date(datetime(500, 1, 1)) == "—"
    assert format_jalali_date(datetime(3800, 1, 1)) == "—"
    assert format_jalali_datetime(None) == "—"
    assert format_jalali_datetime("bad") == "—"
    assert format_jalali_time(None) == "—"

    assert format_number(None) == "—"
    assert format_number(0) == "۰"
    assert format_number(1234567) == "۱٬۲۳۴٬۵۶۷"
    assert format_number(1234, separator=False) == "۱۲۳۴"
    assert format_number("1234") == "۱٬۲۳۴"
    assert format_toman(None) == "—"
    assert format_toman(250000) == "۲۵۰٬۰۰۰ تومان"
    assert format_toman(10**15) == "۱٬۰۰۰٬۰۰۰٬۰۰۰٬۰۰۰٬۰۰۰ تومان"

    assert normalize_digits("۱۲۳٬۴۵۶ ١٢٣ 45") == "123٬456 123 45"
    assert normalize_digits(None) == ""
    assert persian_digits("Shelf 2026, #12") == "Shelf ۲۰۲۶, #۱۲"
    assert persian_digits(None) == ""

    assert parse_localized_int("۱۲۳") == 123
    assert parse_localized_int("١٢٣") == 123
    assert parse_localized_int("۱۲٬۳۴۵") == 12345
    assert parse_localized_int("12,345") == 12345
    assert parse_localized_int(" ۴۵ ") == 45
    assert parse_localized_int("۰") == 0
    assert parse_localized_int(123) == 123
    for bad in ("", "  ", "abc", "-۱", "+1", "1.5", "۱۲abc", "１２３", "9" * 65, None):
        with pytest.raises(ValueError):
            parse_localized_int(bad)
    with pytest.raises(ValueError):
        parse_localized_int("۱۲۳", max_digits=2)


def test_onboarding_guard_covers_all_seller_routes_and_blocks_mutations(client):
    assert signup(client, handle="guardseller", store="Guard Store").status_code == 303
    cat = category_id()
    now = datetime.now(timezone.utc)
    with SessionLocal() as db:
        user = db.scalar(select(User).where(User.instagram_handle == "guardseller"))
        assert user is not None
        store = db.scalar(select(Store).where(Store.owner_user_id == user.id))
        assert store is not None and store.slug == "guard-store"
        assert store.onboarding_completed_at is None
        user_id, store_id = user.id, store.id
        product = Product(
            store_id=store_id, category_id=cat, title="Guard Product", description="Guard desc",
            price_toman=77777, sku="GUARD-1", status="draft", is_available=True,
        )
        db.add(product)
        db.flush()
        image = ProductImage(product_id=product.id, storage_key="guard-preview.webp", size_bytes=10, sort_order=0)
        db.add(image)
        sub_request = SubscriptionRequest(
            store_id=store_id, plan="pro", kind="upgrade", status="pending", created_at=now,
        )
        db.add(sub_request)
        inquiry = Inquiry(
            store_id=store_id, product_id=product.id, product_title_snapshot=product.title,
            product_price_snapshot_toman=product.price_toman, customer_name="Guard Customer",
            customer_phone="09120000000", message="Guard inquiry", status="new",
        )
        db.add(inquiry)
        db.commit()
        product_id, image_id = product.id, image.id
        req_id, inquiry_id = sub_request.id, inquiry.id
        store_snapshot = (
            store.name, store.slug, store.description, store.primary_category_id,
            store.is_published, store.is_public, store.onboarding_completed_at, store.contact_phone,
        )
        user_snapshot = (user.full_name, user.instagram_handle, user.email, user.password_hash)

    get_paths = [
        "/seller/dashboard", "/seller/subscription", "/seller/store/settings",
        "/seller/store/preview", f"/seller/store/preview/p/{product_id}", "/seller/account",
        "/seller/products", "/seller/products/new", f"/seller/products/{product_id}/edit",
        "/seller/inquiries",
    ]
    for path in get_paths:
        r = client.get(path, follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"] == "/seller/onboarding", path
    onboarding_page = client.get("/seller/onboarding")
    assert onboarding_page.status_code == 200
    assert "راه‌اندازی فروشگاه" in onboarding_page.text
    assert "تکمیل راه‌اندازی" not in onboarding_page.text
    token = csrf_from(onboarding_page.text)

    with client.__class__(client.app, base_url=ORIGIN) as guest:
        for path in ("/seller/dashboard", "/seller/products", "/seller/onboarding"):
            r = guest.get(path, follow_redirects=False)
            assert r.status_code == 303 and r.headers["location"] == "/login", path

    make_admin("guardadmin@example.com")
    admin = login_as(client.app, "guardadmin@example.com", "AdminPassword123!")
    try:
        for path in get_paths + ["/seller/onboarding"]:
            assert admin.get(path, follow_redirects=False).status_code == 404, path
        admin_token = csrf_from(admin.get("/admin/account").text)
        assert admin.post(
            "/seller/onboarding",
            data={
                "name": "Admin Store", "description": "", "slug": "admin-store",
                "category_id": str(cat), "csrf": admin_token,
            },
            headers=headers(), follow_redirects=False,
        ).status_code == 404
        assert admin.post(
            "/seller/subscription/request", data={"csrf": admin_token},
            headers=headers(), follow_redirects=False,
        ).status_code == 404
    finally:
        admin.__exit__(None, None, None)

    with SessionLocal() as db:
        db.add(User(
            full_name="No Store Seller", email="nostore@example.com",
            instagram_handle="nostoreseller", password_hash=hash_password("Password123!"),
            role="seller", is_active=True,
        ))
        db.commit()
    no_store = login_as(client.app, "nostoreseller", "Password123!")
    try:
        assert no_store.get("/seller/dashboard", follow_redirects=False).status_code == 404
        assert no_store.get("/seller/products", follow_redirects=False).status_code == 404
        assert no_store.get("/seller/onboarding", follow_redirects=False).status_code == 404
    finally:
        no_store.__exit__(None, None, None)

    media_before = set(Path(MEDIA).glob("*"))
    post_cases = [
        ("/seller/subscription/request", {"data": {"csrf": token}}),
        (f"/seller/subscription/requests/{req_id}/cancel", {"data": {"csrf": token}}),
        ("/seller/store/media", {"data": {"csrf": token}}),
        ("/seller/store/settings", {"data": {
            "name": "Hacked Store", "description": "hacked", "category_id": str(cat), "csrf": token,
        }}),
        ("/seller/store/contact", {"data": {
            "phone": "۰۹۱۲۱۱۱۱۱۱۱", "email": "hacked@example.com", "instagram": "hacked",
            "telegram": "hacked", "website": "https://evil.example", "csrf": token,
        }}),
        ("/seller/store/publish", {"data": {"action": "publish", "csrf": token}}),
        ("/seller/account/profile", {"data": {
            "full_name": "Hacked Name", "instagram_handle": "hackedhandle",
            "email": "hacked@example.com", "csrf": token,
        }}),
        ("/seller/account/password", {"data": {
            "current_password": "Password123!", "new_password": "NewPassword123!",
            "confirm_password": "NewPassword123!", "csrf": token,
        }}),
        ("/seller/products/new", {
            "data": {
                "title": "Hacked Product", "description": "hacked", "price_toman": "۱۲۳",
                "category_id": str(cat), "sku": "HACK-1", "is_available": "true",
                "status": "published", "csrf": token,
            },
            "files": [("images", ("hack.png", png_bytes(), "image/png"))],
        }),
        (f"/seller/products/{product_id}/edit", {"data": {
            "title": "Hacked Edit", "description": "hacked", "price_toman": "456",
            "category_id": str(cat), "sku": "HACK-2", "is_available": "true", "csrf": token,
        }}),
        (f"/seller/products/{product_id}/delete", {"data": {"csrf": token}}),
        (f"/seller/products/{product_id}/publish", {"data": {"csrf": token}}),
        (f"/seller/products/{product_id}/unpublish", {"data": {"csrf": token}}),
        (f"/seller/products/{product_id}/archive", {"data": {"csrf": token}}),
        (f"/seller/products/{product_id}/restore", {"data": {"csrf": token}}),
        (f"/seller/products/{product_id}/images/{image_id}/replace", {"data": {"csrf": token}}),
        (f"/seller/products/{product_id}/images/{image_id}/remove", {"data": {"csrf": token}}),
        (f"/seller/products/{product_id}/images/{image_id}/move", {"data": {
            "direction": "down", "csrf": token,
        }}),
        (f"/seller/inquiries/{inquiry_id}", {"data": {
            "status": "resolved", "seller_note": "hacked", "csrf": token,
        }}),
    ]
    for path, kwargs in post_cases:
        r = client.post(path, headers=headers(), follow_redirects=False, **kwargs)
        assert r.status_code == 303 and r.headers["location"] == "/seller/onboarding", (
            path, r.status_code, r.text[:200]
        )

    assert set(Path(MEDIA).glob("*")) == media_before
    with SessionLocal() as db:
        store = db.get(Store, store_id)
        user = db.get(User, user_id)
        product = db.get(Product, product_id)
        image = db.get(ProductImage, image_id)
        sub_request = db.get(SubscriptionRequest, req_id)
        inquiry = db.get(Inquiry, inquiry_id)
        assert store is not None and (
            store.name, store.slug, store.description, store.primary_category_id,
            store.is_published, store.is_public, store.onboarding_completed_at, store.contact_phone,
        ) == store_snapshot
        assert user is not None and (
            user.full_name, user.instagram_handle, user.email, user.password_hash
        ) == user_snapshot
        assert product is not None and product.title == "Guard Product" and product.price_toman == 77777
        assert product.status == "draft" and product.is_active is True and product.sku == "GUARD-1"
        assert image is not None and image.storage_key == "guard-preview.webp" and image.sort_order == 0
        assert sub_request is not None and sub_request.status == "pending" and sub_request.admin_note is None
        assert inquiry is not None and inquiry.status == "new" and inquiry.seller_note is None
        assert db.scalar(select(func.count(Product.id))) == 1
        assert db.scalar(select(func.count(AuditLog.id))) == 0
        assert db.scalar(select(func.count(AuthSession.id)).where(
            AuthSession.user_id == user_id, AuthSession.revoked_at.is_not(None)
        )) == 0

    assert onboard(client, slug="guard-store", name="Guard Store Onboarded").status_code == 303
    for path in get_paths:
        assert client.get(path).status_code == 200, path
    assert client.get("/seller/store/preview/p/" + str(product_id)).status_code == 200
    onboarding_done = client.get("/seller/onboarding")
    assert onboarding_done.status_code == 200
    r = client.post(
        "/seller/onboarding",
        data={
            "name": "Changed Again", "description": "again", "slug": "changed-again",
            "category_id": str(cat), "csrf": csrf_from(onboarding_done.text),
        },
        headers=headers(), follow_redirects=False,
    )
    assert r.status_code == 409
    with SessionLocal() as db:
        store = db.get(Store, store_id)
        assert store is not None and store.name == "Guard Store Onboarded"
        assert store.slug == "guard-store" and store.onboarding_completed_at is not None
        guarded_product = db.get(Product, product_id)
        assert guarded_product is not None and guarded_product.title == "Guard Product"


def test_localized_price_contact_inquiry_and_catalog_flows(client):
    assert signup(client, handle="localizedseller", store="Localized Store").status_code == 303
    assert onboard(client, slug="localized-store", name="Localized Store").status_code == 303
    cat = category_id()

    settings_page = client.get("/seller/store/settings")
    token = csrf_from(settings_page.text)
    r = client.post(
        "/seller/store/contact",
        data={
            "phone": "۰۹۱۲ ۳۴۵ ۶۷۸۹", "email": "local@example.com",
            "instagram": "@Local_Shop", "telegram": "@local_shop",
            "website": "example.com", "csrf": token,
        },
        headers=headers(), follow_redirects=False,
    )
    assert r.status_code == 303 and r.headers["location"] == "/seller/store/settings?ok=contact"
    with SessionLocal() as db:
        store = db.scalar(select(Store).where(Store.slug == "localized-store"))
        assert store is not None
        store_id = store.id
        assert store.contact_phone == "0912 345 6789"
        assert store.contact_email == "local@example.com"
        assert store.contact_instagram == "local_shop"
        assert store.contact_telegram == "local_shop"
        assert store.contact_website == "https://example.com"
    settings_after = client.get("/seller/store/settings").text
    assert 'value="0912 345 6789"' in settings_after
    assert "۰۹۱۲ ۳۴۵ ۶۷۸۹" not in settings_after

    product_page = client.get("/seller/products/new")
    product_token = csrf_from(product_page.text)
    r = client.post(
        "/seller/products/new",
        data={
            "title": "Localized Price Product", "description": "Localized desc",
            "price_toman": "۱۲۵٬۰۰۰", "category_id": str(cat), "sku": "LOC-1",
            "is_available": "true", "status": "published", "csrf": product_token,
        },
        files=[
            ("images", ("one.png", png_bytes(), "image/png")),
            ("images", ("two.png", png_bytes((80, 80)), "image/png")),
        ],
        headers=headers(), follow_redirects=False,
    )
    assert r.status_code == 303 and r.headers["location"] == "/seller/products"
    with SessionLocal() as db:
        product = db.scalar(select(Product).where(Product.title == "Localized Price Product"))
        assert product is not None and product.price_toman == 125000
        product_id = product.id
        assert len(product.images) == 2
    products_html = client.get("/seller/products").text
    assert "۱۲۵٬۰۰۰ تومان" in products_html
    assert "125,000" not in products_html
    edit_page = client.get(f"/seller/products/{product_id}/edit")
    assert edit_page.status_code == 200
    assert 'name="price_toman" type="number" min="1" required value="125000"' in edit_page.text
    edit_token = csrf_from(edit_page.text)
    public_product = client.get(f"/localized-store/p/{product_id}")
    assert public_product.status_code == 200
    assert "۱۲۵٬۰۰۰ تومان" in public_product.text
    assert "125,000" not in public_product.text
    assert 'alt="Localized Price Product - تصویر ۲"' in public_product.text

    r = client.post(
        f"/seller/products/{product_id}/edit",
        data={
            "title": "Localized Price Product", "description": "Updated desc",
            "price_toman": "٩٨٬٧٦٥", "category_id": str(cat), "sku": "LOC-1",
            "is_available": "true", "csrf": edit_token,
        },
        headers=headers(), follow_redirects=False,
    )
    assert r.status_code == 303 and r.headers["location"] == "/seller/products?ok=product_updated"
    with SessionLocal() as db:
        product = db.get(Product, product_id)
        assert product is not None and product.price_toman == 98765 and product.description == "Updated desc"
        assert len(product.images) == 2

    r = client.post(
        "/seller/products/new",
        data={
            "title": "Invalid Localized Price", "description": "x", "price_toman": "۱۲abc",
            "category_id": str(cat), "sku": "BAD-1", "is_available": "true",
            "status": "published", "csrf": product_token,
        },
        files=[("images", ("bad.png", png_bytes(), "image/png"))],
        headers=headers(), follow_redirects=False,
    )
    assert r.status_code == 200
    assert "اطلاعات محصول یا تعداد تصاویر معتبر نیست." in r.text
    r = client.post(
        f"/seller/products/{product_id}/edit",
        data={
            "title": "Localized Price Product", "description": "bad edit",
            "price_toman": "۰", "category_id": str(cat), "sku": "LOC-1",
            "is_available": "true", "csrf": edit_token,
        },
        headers=headers(), follow_redirects=False,
    )
    assert r.status_code == 200
    assert "اطلاعات محصول یا تعداد تصاویر معتبر نیست." in r.text
    r = client.post(
        f"/seller/products/{product_id}/edit",
        data={
            "title": "Localized Price Product", "description": "bad edit",
            "price_toman": "9" * 70, "category_id": str(cat), "sku": "LOC-1",
            "is_available": "true", "csrf": edit_token,
        },
        headers=headers(), follow_redirects=False,
    )
    assert r.status_code == 200
    assert "اطلاعات محصول یا تعداد تصاویر معتبر نیست." in r.text
    with SessionLocal() as db:
        product = db.get(Product, product_id)
        assert product is not None and product.price_toman == 98765 and product.description == "Updated desc"
        assert db.scalar(select(func.count(Product.id))) == 1

    r = client.post(
        "/seller/products/new",
        data={
            "title": "Mid Price Product", "description": "Mid desc", "price_toman": "۲۰۰٬۰۰۰",
            "category_id": str(cat), "sku": "LOC-2", "is_available": "true",
            "status": "published", "csrf": product_token,
        },
        files=[("images", ("mid.png", png_bytes((90, 90)), "image/png"))],
        headers=headers(), follow_redirects=False,
    )
    assert r.status_code == 303
    with SessionLocal() as db:
        mid = db.scalar(select(Product).where(Product.title == "Mid Price Product"))
        assert mid is not None and mid.price_toman == 200000

    filtered = client.get("/catalog?min_price=۱۰۰٬۰۰۰&max_price=٢٠٠٬٠٠٠")
    assert filtered.status_code == 200
    assert "Mid Price Product" in filtered.text
    assert "Localized Price Product" not in filtered.text
    assert "۱ محصول" in filtered.text
    assert "۲۰۰٬۰۰۰ تومان" in filtered.text
    assert 'name="min_price" type="number" min="0" value="100000"' in filtered.text
    assert 'name="max_price" type="number" min="0" value="200000"' in filtered.text
    for bad_query in ("min_price=۱۲abc", "max_price=-۵"):
        bad = client.get("/catalog?" + bad_query)
        assert bad.status_code == 422, bad_query
        assert "درخواست نامعتبر است." in bad.text

    store_public = client.get("/localized-store")
    assert store_public.status_code == 200
    assert "0912 345 6789" in store_public.text
    assert 'href="tel:09123456789"' in store_public.text
    assert "۰۹۱۲ ۳۴۵ ۶۷۸۹" not in store_public.text

    with client.__class__(client.app, base_url=ORIGIN) as guest:
        inquiry_page = guest.get(f"/localized-store/p/{product_id}")
        assert inquiry_page.status_code == 200
        assert "۹۸٬۷۶۵ تومان" in inquiry_page.text
        anon_token = csrf_from(inquiry_page.text)
        r = guest.post(
            f"/localized-store/p/{product_id}/inquire",
            data={
                "name": "Localized Customer", "instagram": "@customer",
                "phone": "۰۹۱۲ ۷۶۵ ۴۳۲۱", "email": "customer@example.com",
                "message": "سلام، برای این محصول سؤال دارم.", "website": "", "csrf": anon_token,
            },
            headers=headers(), follow_redirects=False,
        )
        assert r.status_code == 303 and r.headers["location"] == f"/localized-store/p/{product_id}?sent=1"
    with SessionLocal() as db:
        inquiry = db.scalar(select(Inquiry).where(Inquiry.store_id == store_id))
        assert inquiry is not None and inquiry.customer_phone == "0912 765 4321"
        assert inquiry.product_price_snapshot_toman == 98765
        inquiry_created = inquiry.created_at
    inquiries_page = client.get("/seller/inquiries")
    assert inquiries_page.status_code == 200
    assert "Localized Price Product" in inquiries_page.text
    assert "0912 765 4321" in inquiries_page.text
    assert "۰۹۱۲ ۷۶۵ ۴۳۲۱" not in inquiries_page.text
    assert format_jalali_datetime(inquiry_created) in inquiries_page.text

    home = client.get("/")
    assert "۳۸۰٬۰۰۰ تومان" in home.text and "۵۲۰٬۰۰۰ تومان" in home.text
    privacy = client.get("/privacy")
    assert "۰۱" in privacy.text and "۰۵" in privacy.text
    assert "EST. 2026" in client.get("/login").text

    for path in (
        "/", "/catalog", "/localized-store", f"/localized-store/p/{product_id}",
        "/seller/dashboard", "/seller/products", f"/seller/products/{product_id}/edit",
        "/seller/inquiries", "/seller/subscription",
    ):
        response = client.get(path)
        assert response.status_code == 200, path
        assert '<html lang="fa" dir="rtl">' in response.text, path
        csp = response.headers["content-security-policy"]
        assert "default-src 'self'" in csp and "script-src 'self'" in csp and "object-src 'none'" in csp
        assert "<script" not in response.text.lower(), path


def test_localized_subscription_duration_admin_manual_date_and_audit_display(client):
    assert signup(client, handle="locsubseller", store="Localized Sub Store").status_code == 303
    assert onboard(client, slug="locsub-store", name="Localized Sub Store").status_code == 303
    with SessionLocal() as db:
        store = db.scalar(select(Store).where(Store.slug == "locsub-store"))
        assert store is not None
        store_id = store.id

    token = csrf_from(client.get("/seller/subscription").text)
    r = client.post(
        "/seller/subscription/request", data={"csrf": token},
        headers=headers(), follow_redirects=False,
    )
    assert r.status_code == 303 and r.headers["location"] == "/seller/subscription?ok=subscription_requested"
    with SessionLocal() as db:
        sub_req = db.scalar(select(SubscriptionRequest).where(SubscriptionRequest.store_id == store_id))
        assert sub_req is not None and sub_req.status == "pending"
        req_id = sub_req.id
        req_created = sub_req.created_at
    seller_sub_page = client.get("/seller/subscription")
    assert seller_sub_page.status_code == 200
    assert format_jalali_datetime(req_created) in seller_sub_page.text
    assert req_created.strftime("%Y-%m-%d") not in seller_sub_page.text
    assert "ارتقا به حرفه‌ای" in seller_sub_page.text

    make_admin("locadmin@example.com")
    admin = login_as(client.app, "locadmin@example.com", "AdminPassword123!")
    try:
        detail = admin.get(f"/admin/subscriptions/requests/{req_id}")
        assert detail.status_code == 200
        assert f"#{persian_digits(req_id)}" in detail.text
        assert format_jalali_datetime(req_created) in detail.text
        admin_token = csrf_from(detail.text)
        confirm_url = f"/admin/subscriptions/requests/{req_id}/confirm"
        approve_url = f"/admin/subscriptions/requests/{req_id}/approve"
        next_url = f"/admin/subscriptions/requests/{req_id}"
        for bad_duration in ("۱۲abc", "۰", "۳۶۵۱", "3.5"):
            bad = admin.post(
                confirm_url,
                data={
                    "decision": "approve", "duration_days": bad_duration,
                    "admin_note": "", "csrf": admin_token, "next": next_url,
                },
                headers=headers(),
            )
            assert bad.status_code == 400, bad_duration
        with SessionLocal() as db:
            pending_request = db.get(SubscriptionRequest, req_id)
            assert pending_request is not None and pending_request.status == "pending"

        confirm = admin.post(
            confirm_url,
            data={
                "decision": "approve", "duration_days": "۴۵",
                "admin_note": "یادداشت محرمانه تأیید", "csrf": admin_token, "next": next_url,
            },
            headers=headers(), follow_redirects=False,
        )
        assert confirm.status_code == 200
        assert "۴۵ روز" in confirm.text
        assert 'name="duration_days" value="45"' in confirm.text
        assert f'action="{approve_url}"' in confirm.text
        assert "یادداشت محرمانه تأیید" in confirm.text

        before = datetime.now(timezone.utc)
        approved = admin.post(
            approve_url,
            data={
                "duration_days": "۴۵", "admin_note": "یادداشت محرمانه تأیید",
                "csrf": admin_token, "next": next_url,
            },
            headers=headers(), follow_redirects=False,
        )
        assert approved.status_code == 303
        assert approved.headers["location"] == f"{next_url}?ok=request_approved"
        with SessionLocal() as db:
            sub_req = db.get(SubscriptionRequest, req_id)
            assert sub_req is not None and sub_req.status == "approved"
            assert sub_req.admin_note == "یادداشت محرمانه تأیید"
            pro = db.scalar(select(Subscription).where(
                Subscription.store_id == store_id, Subscription.status == "active"
            ))
            assert pro is not None and pro.plan == "pro" and pro.product_limit is None
            assert pro.ends_at is not None
            assert abs((pro.ends_at - (before + timedelta(days=45))).total_seconds()) < 15
            pro_id, pro_starts, pro_ends = pro.id, pro.starts_at, pro.ends_at

        detail_after = admin.get(f"/admin/subscriptions/requests/{req_id}")
        assert detail_after.status_code == 200
        assert format_jalali_datetime(pro_starts) in detail_after.text
        assert format_jalali_datetime(pro_ends) in detail_after.text
        assert format_jalali_datetime(sub_req.reviewed_at) in detail_after.text
        assert pro_starts.strftime("%Y-%m-%d") not in detail_after.text
        assert pro_ends.strftime("%Y-%m-%d") not in detail_after.text

        store_detail = admin.get(f"/admin/stores/{store_id}")
        assert store_detail.status_code == 200
        assert format_jalali_datetime(pro_ends) in store_detail.text
        assert re.search(
            r'name="ends_at" type="datetime-local" value="\d{4}-\d{2}-\d{2}T\d{2}:\d{2}"',
            store_detail.text,
        )
        for visible, machine in (("۳۰ روز", "30"), ("۶۰ روز", "60"), ("۳۶۵ روز", "365")):
            assert visible in store_detail.text
            assert f'value="{machine}"' in store_detail.text
        assert "شروع:" in store_detail.text and "پایان:" in store_detail.text

        stores_list = admin.get("/admin/stores?plan=pro")
        assert stores_list.status_code == 200
        assert format_jalali_date(pro_ends) in stores_list.text
        assert "Localized Sub Store" in stores_list.text

        seller_after = client.get("/seller/subscription")
        assert seller_after.status_code == 200
        assert format_jalali_date(pro_ends) in seller_after.text
        assert "روز باقی‌مانده" in seller_after.text
        assert "۴۵" in seller_after.text

        audit = admin.get("/admin/audit")
        assert audit.status_code == 200
        assert "زمان (به وقت تهران)" in audit.text
        with SessionLocal() as db:
            approved_log = db.scalar(select(AuditLog).where(
                AuditLog.action == "subscription.request_approved", AuditLog.entity_id == str(req_id)
            ))
            assert approved_log is not None
            reviewed_at = approved_log.created_at
        assert format_jalali_datetime(reviewed_at, seconds=True) in audit.text
        assert reviewed_at.strftime("%Y-%m-%d %H:%M:%S") not in audit.text

        target = (datetime.now(timezone.utc) + timedelta(days=120)).replace(second=0, microsecond=0)
        target_raw = target.strftime("%Y-%m-%dT%H:%M")
        localized_target = persian_digits(target_raw)
        plan_confirm_url = f"/admin/stores/{store_id}/plan/confirm"
        plan_url = f"/admin/stores/{store_id}/plan"
        for bad_end in ("۱۴۰۵-۱۰-۰۳", "not-a-date", "۲۰۲۰-۰۱-۰۱T۰۰:۰۰"):
            bad = admin.post(
                plan_confirm_url,
                data={"plan": "pro", "ends_at": bad_end, "duration_days": "", "csrf": admin_token},
                headers=headers(),
            )
            assert bad.status_code == 400, bad_end
        with SessionLocal() as db:
            still_pro = db.scalar(select(Subscription).where(
                Subscription.store_id == store_id, Subscription.status == "active"
            ))
            assert still_pro is not None and still_pro.id == pro_id

        confirm_manual = admin.post(
            plan_confirm_url,
            data={
                "plan": "pro", "ends_at": localized_target, "duration_days": "",
                "csrf": admin_token,
            },
            headers=headers(), follow_redirects=False,
        )
        assert confirm_manual.status_code == 200
        assert "تاریخ پایان دستی" in confirm_manual.text
        assert f'name="ends_at" value="{target_raw}"' in confirm_manual.text
        assert format_jalali_datetime(target) in confirm_manual.text

        manual = admin.post(
            plan_url,
            data={"plan": "pro", "ends_at": localized_target, "csrf": admin_token},
            headers=headers(), follow_redirects=False,
        )
        assert manual.status_code == 303 and manual.headers["location"] == "/admin"
        with SessionLocal() as db:
            old_pro = db.get(Subscription, pro_id)
            assert old_pro is not None and old_pro.status == "expired"
            new_pro = db.scalar(select(Subscription).where(
                Subscription.store_id == store_id, Subscription.status == "active"
            ))
            assert new_pro is not None and new_pro.plan == "pro"
            assert new_pro.ends_at is not None and new_pro.ends_at == target
        detail_manual = admin.get(f"/admin/stores/{store_id}")
        assert detail_manual.status_code == 200
        assert format_jalali_datetime(target) in detail_manual.text
        assert f'name="ends_at" type="datetime-local" value="{target_raw}"' in detail_manual.text
        assert '<html lang="fa" dir="rtl">' in detail_manual.text
        assert "default-src 'self'" in detail_manual.headers["content-security-policy"]
    finally:
        admin.__exit__(None, None, None)


def test_robots_and_dynamic_sitemap_visibility_and_host_safety(client):
    import xml.etree.ElementTree as ET

    robots = client.get("/robots.txt")
    assert robots.status_code == 200
    assert robots.headers["content-type"].startswith("text/plain")
    assert robots.headers["cache-control"] == "public, max-age=3600"
    for line in (
        "User-agent: *", "Allow: /", "Disallow: /admin", "Disallow: /seller",
        "Disallow: /login", "Disallow: /signup", "Disallow: /logout",
        "Sitemap: http://testserver/sitemap.xml",
    ):
        assert line in robots.text
    with client.__class__(client.app, base_url="http://evil.example") as evil:
        evil_robots = evil.get("/robots.txt")
        assert evil_robots.status_code == 200
        assert "Sitemap: http://testserver/sitemap.xml" in evil_robots.text
        assert "evil.example" not in evil_robots.text

    assert signup(client, handle="seoseller", store="SEO Store").status_code == 303
    assert onboard(client, slug="seo-store", name="SEO Store").status_code == 303
    assert create_product(client, title="SEO Product", sku="SEO-1", status="published").status_code == 303
    assert create_product(client, title="Draft Product", sku="SEO-2", status="draft").status_code == 303
    with SessionLocal() as db:
        store = db.scalar(select(Store).where(Store.slug == "seo-store"))
        public_product = db.scalar(select(Product).where(Product.title == "SEO Product"))
        draft_product = db.scalar(select(Product).where(Product.title == "Draft Product"))
        assert store and public_product and draft_product
        store_id, public_product_id, draft_product_id = store.id, public_product.id, draft_product.id
        archived = Product(
            store_id=store_id, category_id=category_id(), title="Archived Product",
            description="Archived", price_toman=45000, status="archived", is_active=True,
        )
        db.add(archived)
        db.flush()
        archived_id = archived.id
        hidden_user = User(
            full_name="Hidden Owner", email="hidden@example.com", instagram_handle="hiddenowner",
            password_hash=hash_password("Password123!"), role="seller", is_active=True,
        )
        db.add(hidden_user)
        db.flush()
        hidden_store = Store(
            owner_user_id=hidden_user.id, name="Hidden Store", slug="hidden-store",
            is_public=True, is_published=False, onboarding_completed_at=datetime.now(timezone.utc),
        )
        db.add(hidden_store)
        db.flush()
        hidden_product = Product(
            store_id=hidden_store.id, category_id=category_id(), title="Hidden Product",
            description="Hidden", price_toman=55000, status="published", is_active=True,
        )
        db.add(hidden_product)
        db.flush()
        hidden_product_id = hidden_product.id
        db.commit()

    sitemap = client.get("/sitemap.xml")
    assert sitemap.status_code == 200
    assert sitemap.headers["content-type"].startswith("application/xml")
    assert sitemap.headers["cache-control"] == "public, max-age=300"
    assert "evil.example" not in sitemap.text
    root = ET.fromstring(sitemap.text)
    ns = {"sm": "http://www.sitemaps.org/schemas/sitemap/0.9"}
    assert root.tag == "{http://www.sitemaps.org/schemas/sitemap/0.9}urlset"
    url_nodes = root.findall("sm:url", ns)
    locs = []
    for node in url_nodes:
        loc_node = node.find("sm:loc", ns)
        assert loc_node is not None and loc_node.text
        locs.append(loc_node.text)
    assert len(locs) == len(set(locs))
    for expected in (
        "http://testserver/", "http://testserver/catalog",
        "http://testserver/privacy", "http://testserver/terms",
        "http://testserver/seo-store",
        f"http://testserver/seo-store/p/{public_product_id}",
    ):
        assert expected in locs
    for forbidden in (
        f"http://testserver/seo-store/p/{draft_product_id}",
        f"http://testserver/seo-store/p/{archived_id}",
        "http://testserver/hidden-store",
        f"http://testserver/hidden-store/p/{hidden_product_id}",
        "/seller/", "/admin", "/login", "/signup", "/preview",
    ):
        assert all(forbidden not in loc for loc in locs), forbidden
    assert all(loc.startswith("http://testserver/") for loc in locs)
    by_loc = {}
    for node in url_nodes:
        loc_node = node.find("sm:loc", ns)
        assert loc_node is not None and loc_node.text
        by_loc[loc_node.text] = node
    product_node = by_loc[f"http://testserver/seo-store/p/{public_product_id}"]
    lastmod = product_node.find("sm:lastmod", ns)
    assert lastmod is not None and lastmod.text is not None
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", lastmod.text)
    assert by_loc["http://testserver/"].find("sm:lastmod", ns) is not None
    assert by_loc["http://testserver/privacy"].find("sm:lastmod", ns) is None
    assert by_loc["http://testserver/terms"].find("sm:lastmod", ns) is None

    with client.__class__(client.app, base_url="http://evil.example") as evil:
        evil_sitemap = evil.get("/sitemap.xml")
        assert evil_sitemap.status_code == 200
        assert "http://testserver/seo-store" in evil_sitemap.text
        assert "evil.example" not in evil_sitemap.text
        ET.fromstring(evil_sitemap.text)

    # Hidden and non-public products/stores remain 404 and never leak into the sitemap.
    assert client.get("/hidden-store").status_code == 404
    assert client.get(f"/seo-store/p/{draft_product_id}").status_code == 404
    assert client.get(f"/seo-store/p/{archived_id}").status_code == 404
    assert client.get(f"/hidden-store/p/{hidden_product_id}").status_code == 404


def test_dynamic_seo_metadata_canonical_social_previews_and_escaping(client):
    home = client.get("/")
    assert home.status_code == 200
    assert "<title>شلف | ویترین آنلاین محصولات دست‌ساز و کاتالوگ فروشگاهی</title>" in home.text
    assert '<meta name="description" content="شلف ویترین آنلاین' in home.text
    assert '<meta name="robots" content="index, follow">' in home.text
    assert '<link rel="canonical" href="http://testserver/">' in home.text
    assert '<meta property="og:site_name" content="شلف">' in home.text
    assert '<meta property="og:locale" content="fa_IR">' in home.text
    assert '<meta property="og:type" content="website">' in home.text
    assert '<meta property="og:title" content="شلف | ویترین آنلاین محصولات دست‌ساز و کاتالوگ فروشگاهی">' in home.text
    assert '<meta property="og:url" content="http://testserver/">' in home.text
    assert '<meta property="og:image" content="http://testserver/static/og-default.png">' in home.text
    assert '<meta property="og:image:alt" content="شلف | ویترین آنلاین محصولات دست‌ساز و کاتالوگ فروشگاهی">' in home.text
    assert '<meta name="twitter:card" content="summary_large_image">' in home.text
    assert '<meta name="twitter:image" content="http://testserver/static/og-default.png">' in home.text
    assert '<meta name="theme-color" content="#c92a1d">' in home.text
    assert '<meta name="robots" content="noindex' not in home.text

    og_image = client.get("/static/og-default.png")
    assert og_image.status_code == 200
    assert og_image.headers["content-type"] == "image/png"
    with Image.open(io.BytesIO(og_image.content)) as image:
        assert image.format == "PNG" and image.size == (1200, 630)

    privacy = client.get("/privacy")
    assert "<title>حریم خصوصی | شلف</title>" in privacy.text
    assert '<link rel="canonical" href="http://testserver/privacy">' in privacy.text
    assert "شلف اطلاعاتی را که فروشنده هنگام ساخت فروشگاه" in privacy.text
    assert '<meta name="description" content="شلف اطلاعاتی را که فروشنده هنگام ساخت فروشگاه' in privacy.text
    terms = client.get("/terms")
    assert "<title>شرایط استفاده | شلف</title>" in terms.text
    assert '<link rel="canonical" href="http://testserver/terms">' in terms.text
    assert terms.text.count('name="description"') == 1
    assert privacy.text != terms.text

    for path, title in (
        ("/login", "ورود به حساب | شلف"),
        ("/signup", "ساخت فروشگاه | شلف"),
    ):
        auth = client.get(path)
        assert auth.status_code == 200
        assert f"<title>{title}</title>" in auth.text
        assert '<meta name="robots" content="noindex, nofollow">' in auth.text
        assert 'rel="canonical"' not in auth.text
        assert 'property="og:' not in auth.text
        assert 'name="twitter:' not in auth.text
        assert auth.headers["x-robots-tag"] == "noindex, nofollow"
        assert auth.headers["cache-control"] == "no-store"

    # Invalid signup/login error responses preserve noindex metadata.
    token = csrf_from(client.get("/signup").text)
    signup_error = client.post(
        "/signup",
        data={
            "full_name": "x", "instagram_handle": "x", "store_name": "x",
            "password": "short", "password_confirm": "mismatch", "csrf": token, "website": "",
        },
        headers=headers(),
    )
    assert signup_error.status_code == 200
    assert "<title>ساخت فروشگاه | شلف</title>" in signup_error.text
    assert '<meta name="robots" content="noindex, nofollow">' in signup_error.text
    login_token = csrf_from(client.get("/login").text)
    login_error = client.post(
        "/login",
        data={"identifier": "missing", "password": "wrong-password", "csrf": login_token, "website": ""},
        headers=headers(),
    )
    assert login_error.status_code == 200
    assert "<title>ورود به حساب | شلف</title>" in login_error.text
    assert '<meta name="robots" content="noindex, nofollow">' in login_error.text

    assert signup(client, handle="metaseller", store="Meta Store").status_code == 303
    assert onboard(client, slug="meta-store", name="Meta Store").status_code == 303
    assert create_product(client, title="Meta Product", sku="META-1", status="published").status_code == 303
    with SessionLocal() as db:
        store = db.scalar(select(Store).where(Store.slug == "meta-store"))
        product = db.scalar(select(Product).where(Product.title == "Meta Product"))
        assert store is not None and product is not None
        image = db.scalar(select(ProductImage).where(ProductImage.product_id == product.id))
        assert image is not None
        store_id, product_id, image_key = store.id, product.id, image.storage_key
        product_path = f"/meta-store/p/{product_id}"

    catalog = client.get("/catalog")
    assert "<title>کاتالوگ محصولات | شلف</title>" in catalog.text
    assert '<link rel="canonical" href="http://testserver/catalog">' in catalog.text
    assert '<meta name="robots" content="index, follow">' in catalog.text
    assert '<meta property="og:url" content="http://testserver/catalog">' in catalog.text
    assert '<link rel="next"' not in catalog.text and '<link rel="prev"' not in catalog.text

    for i in range(12):
        with SessionLocal() as db:
            db.add(Product(
                store_id=store_id, category_id=category_id(), title=f"Catalog Item {i}",
                description=f"Catalog description {i}", price_toman=10000 + i,
                status="published", is_active=True,
            ))
            db.commit()
    page2 = client.get("/catalog?page_num=2")
    assert page2.status_code == 200
    assert "<title>کاتالوگ محصولات — صفحه ۲ | شلف</title>" in page2.text
    assert '<link rel="canonical" href="http://testserver/catalog?page_num=2">' in page2.text
    assert '<link rel="prev" href="http://testserver/catalog">' in page2.text
    assert '<link rel="next"' not in page2.text
    assert '<meta name="robots" content="index, follow">' in page2.text
    clamped = client.get("/catalog?page_num=999")
    assert clamped.status_code == 200
    assert '<link rel="canonical" href="http://testserver/catalog?page_num=2">' in clamped.text

    filtered = client.get("/catalog?category=jewelry&availability=available&min_price=10000")
    assert filtered.status_code == 200
    assert "<title>زیورآلات | کاتالوگ شلف</title>" in filtered.text
    assert '<meta name="robots" content="noindex, follow">' in filtered.text
    assert '<link rel="canonical" href="http://testserver/catalog">' in filtered.text
    assert '<link rel="prev"' not in filtered.text and '<link rel="next"' not in filtered.text
    searched = client.get("/catalog?q=Meta")
    assert searched.status_code == 200
    assert "<title>جست‌وجو برای «Meta» | کاتالوگ شلف</title>" in searched.text
    assert '<meta name="robots" content="noindex, follow">' in searched.text
    assert '<link rel="canonical" href="http://testserver/catalog">' in searched.text
    malicious_catalog = client.get("/catalog?q=%22%3E%3Cscript%3Ealert(1)%3C/script%3E")
    assert malicious_catalog.status_code == 200
    assert "<script>alert(1)</script>" not in malicious_catalog.text
    assert "&lt;script&gt;" in malicious_catalog.text

    store_page = client.get("/meta-store")
    assert store_page.status_code == 200
    assert "<title>Meta Store | شلف</title>" in store_page.text
    assert '<meta name="description" content="Test store">' in store_page.text
    assert '<link rel="canonical" href="http://testserver/meta-store">' in store_page.text
    assert '<meta property="og:type" content="website">' in store_page.text
    assert '<meta property="og:title" content="Meta Store | شلف">' in store_page.text
    assert '<meta property="og:url" content="http://testserver/meta-store">' in store_page.text
    assert '<meta property="og:image" content="http://testserver/static/og-default.png">' in store_page.text
    assert '<meta property="og:image:alt" content="ویترین فروشگاه Meta Store">' in store_page.text
    assert '<meta name="twitter:image" content="http://testserver/static/og-default.png">' in store_page.text
    assert '<meta name="robots" content="index, follow">' in store_page.text

    product_page = client.get(product_path)
    assert product_page.status_code == 200
    assert "<title>Meta Product | Meta Store | شلف</title>" in product_page.text
    assert '<meta name="description" content="Test description">' in product_page.text
    assert f'<link rel="canonical" href="http://testserver{product_path}">' in product_page.text
    assert '<meta property="og:type" content="product">' in product_page.text
    assert '<meta property="og:title" content="Meta Product | Meta Store | شلف">' in product_page.text
    assert f'<meta property="og:url" content="http://testserver{product_path}">' in product_page.text
    assert f'<meta property="og:image" content="http://testserver/media/{image_key}">' in product_page.text
    assert '<meta property="og:image:alt" content="Meta Product">' in product_page.text
    assert f'<meta name="twitter:image" content="http://testserver/media/{image_key}">' in product_page.text
    assert '<meta name="robots" content="index, follow">' in product_page.text
    assert client.get(f"/media/{image_key}").status_code == 200

    # Store cover image overrides default social image.
    csrf = csrf_from(client.get("/seller/store/settings").text)
    upload = client.post(
        "/seller/store/media",
        data={"csrf": csrf, "remove_logo": "false", "remove_cover": "false"},
        files={"cover": ("cover.png", png_bytes(), "image/png")},
        headers=headers(), follow_redirects=False,
    )
    assert upload.status_code == 303
    with SessionLocal() as db:
        store = db.get(Store, store_id)
        assert store is not None and store.cover_key
        cover_key = store.cover_key
        store.description = 'ویترین <script>alert(1)</script> & "نقل قول"'
        store.name = 'فروشگاه <ویژه> & "تست"'
        db.commit()
    escaped_store = client.get("/meta-store")
    assert escaped_store.status_code == 200
    assert f'<meta property="og:image" content="http://testserver/media/{cover_key}">' in escaped_store.text
    assert '<script>alert(1)</script>' not in escaped_store.text
    assert "&lt;script&gt;alert(1)&lt;/script&gt; &amp; &#34;نقل قول&#34;" in escaped_store.text
    assert "<title>فروشگاه &lt;ویژه&gt; &amp; &#34;تست&#34; | شلف</title>" in escaped_store.text
    assert '<meta property="og:title" content="فروشگاه &lt;ویژه&gt; &amp; &#34;تست&#34; | شلف">' in escaped_store.text

    # Host-header poisoning cannot alter canonical/social URLs.
    with client.__class__(client.app, base_url="http://evil.example") as evil:
        evil_home = evil.get("/")
        assert evil_home.status_code == 200
        assert '<link rel="canonical" href="http://testserver/">' in evil_home.text
        assert "evil.example" not in evil_home.text
        evil_product = evil.get(product_path)
        assert evil_product.status_code == 200
        assert f'<link rel="canonical" href="http://testserver{product_path}">' in evil_product.text
        assert "evil.example" not in evil_product.text

    # Private seller/admin pages and previews are noindex and expose no canonical/social metadata.
    for path in ("/seller/dashboard", "/seller/store/preview", f"/seller/store/preview/p/{product_id}"):
        private = client.get(path)
        assert private.status_code == 200, path
        assert '<meta name="robots" content="noindex, nofollow">' in private.text, path
        assert 'rel="canonical"' not in private.text, path
        assert 'property="og:' not in private.text, path
        assert 'name="twitter:' not in private.text, path
        assert private.headers["x-robots-tag"] == "noindex, nofollow", path

    make_admin("seoadmin@example.com")
    admin = login_as(client.app, "seoadmin@example.com", "AdminPassword123!")
    try:
        admin_page = admin.get("/admin")
        assert admin_page.status_code == 200
        assert '<meta name="robots" content="noindex, nofollow">' in admin_page.text
        assert 'rel="canonical"' not in admin_page.text
        assert 'property="og:' not in admin_page.text
        assert admin_page.headers["x-robots-tag"] == "noindex, nofollow"
    finally:
        admin.__exit__(None, None, None)


def test_storefront_category_contact_display_and_store_browsing(client):
    assert signup(client, handle="browseseller", store="Browse Store").status_code == 303
    assert onboard(client, slug="browse-store", name="Browse Store").status_code == 303
    base_time = datetime.now(timezone.utc) - timedelta(days=1)
    with SessionLocal() as db:
        store = db.scalar(select(Store).where(Store.slug == "browse-store"))
        assert store is not None
        store_id = store.id
        cats = db.scalars(select(Category).order_by(Category.id)).all()
        assert len(cats) >= 3
        c1, c2, c3 = cats[:3]
        store.primary_category_id = c2.id
        store.contact_phone = "0912 111 2233"
        store.contact_email = "hello@example.com"
        store.contact_instagram = "browse_shop"
        store.contact_telegram = "browse_shop"
        store.contact_website = "https://example.com/shop"
        db.commit()
        c1_id, c2_id, c3_id = c1.id, c2.id, c3.id
        c1_slug, c2_slug, c3_slug = c1.slug, c2.slug, c3.slug
        c1_name, c2_name, c3_name = c1.name_fa, c2.name_fa, c3.name_fa

    product_ids = {}
    for i in range(1, 15):
        product_ids[i] = add_product(
            store_id, c1_id if i <= 11 else c2_id, f"Product {i:02d}",
            price=i * 10000, available=(i % 4 != 0),
            description=("Special keyword item" if i in (2, 13) else f"Description {i}"),
            created_at=base_time + timedelta(minutes=i),
        )
    draft_id = add_product(
        store_id, c3_id, "Draft Browse Secret", status="draft",
        created_at=base_time + timedelta(minutes=20),
    )
    add_product(
        store_id, c3_id, "Unpublished Browse Secret", status="unpublished",
        created_at=base_time + timedelta(minutes=21),
    )
    add_product(
        store_id, c3_id, "Archived Browse Secret", status="archived",
        created_at=base_time + timedelta(minutes=22),
    )
    add_product(
        store_id, c3_id, "Inactive Browse Secret", active=False,
        created_at=base_time + timedelta(minutes=23),
    )

    page = client.get("/browse-store")
    assert page.status_code == 200
    assert '<html lang="fa" dir="rtl">' in page.text
    assert c2_name in page.text and f'href="/catalog?category={c2_slug}"' in page.text
    assert "۱۴ محصول" in page.text
    assert 'href="#contact"' in page.text and "store-contact-panel" in page.text
    assert 'href="tel:09121112233"' in page.text
    assert 'href="mailto:hello@example.com"' in page.text
    assert 'href="https://instagram.com/browse_shop"' in page.text
    assert 'href="https://t.me/browse_shop"' in page.text
    assert 'href="https://example.com/shop"' in page.text
    assert '<meta name="robots" content="index, follow">' in page.text
    assert '<link rel="canonical" href="http://testserver/browse-store">' in page.text
    assert page.text.count('class="product-card"') == 12
    for secret in (
        "Draft Browse Secret", "Unpublished Browse Secret",
        "Archived Browse Secret", "Inactive Browse Secret",
    ):
        assert secret not in page.text
    assert c3_name not in page.text
    assert f'<option value="{c1_slug}"' in page.text
    assert f'<option value="{c2_slug}"' in page.text
    assert f'<option value="{c3_slug}"' not in page.text
    assert '<span class="pc-availability">موجود</span>' in page.text
    assert '<span class="pc-availability is-out">ناموجود</span>' in page.text
    assert page.text.index("Product 14") < page.text.index("Product 13")
    assert page.text.index("Product 13") < page.text.index("Product 03")
    assert "Product 02" not in page.text and "Product 01" not in page.text
    assert 'href="?page_num=1"' in page.text and 'href="?page_num=2"' in page.text
    assert 'aria-current="page">۱<' in page.text

    page2 = client.get("/browse-store?page_num=2")
    assert page2.status_code == 200
    assert "<title>Browse Store — صفحه ۲ | شلف</title>" in page2.text
    assert '<link rel="canonical" href="http://testserver/browse-store?page_num=2">' in page2.text
    assert '<link rel="prev" href="http://testserver/browse-store">' in page2.text
    assert '<link rel="next"' not in page2.text
    assert '<meta name="robots" content="index, follow">' in page2.text
    assert page2.text.count('class="product-card"') == 2
    assert page2.text.index("Product 02") < page2.text.index("Product 01")
    assert "Product 14" not in page2.text
    clamped = client.get("/browse-store?page_num=999")
    assert '<link rel="canonical" href="http://testserver/browse-store?page_num=2">' in clamped.text
    assert '<link rel="next"' not in clamped.text

    asc = client.get("/browse-store?sort=price_asc")
    assert asc.status_code == 200
    assert '<meta name="robots" content="noindex, follow">' in asc.text
    assert '<link rel="canonical" href="http://testserver/browse-store">' in asc.text
    assert '<link rel="prev"' not in asc.text and '<link rel="next"' not in asc.text
    assert "پاک کردن فیلترها" in asc.text
    assert asc.text.index("Product 01") < asc.text.index("Product 02")
    assert asc.text.index("Product 02") < asc.text.index("Product 03")
    assert "Product 13" not in asc.text
    assert 'href="?sort=price_asc&amp;page_num=2"' in asc.text
    desc = client.get("/browse-store?sort=price_desc")
    assert desc.text.index("Product 14") < desc.text.index("Product 13")
    assert desc.text.index("Product 13") < desc.text.index("Product 03")
    assert "Product 02" not in desc.text
    assert '<meta name="robots" content="noindex, follow">' in desc.text

    search = client.get("/browse-store", params={"q": "keyword"})
    assert search.status_code == 200
    assert "<title>جست‌وجو برای «keyword» در Browse Store | شلف</title>" in search.text
    assert '<meta name="robots" content="noindex, follow">' in search.text
    assert '<link rel="canonical" href="http://testserver/browse-store">' in search.text
    assert '<link rel="prev"' not in search.text and '<link rel="next"' not in search.text
    assert "۲ محصول" in search.text
    assert search.text.count('class="product-card"') == 2
    assert search.text.index("Product 13") < search.text.index("Product 02")
    assert "Product 14" not in search.text
    empty = client.get("/browse-store", params={"q": "absent-term"})
    assert "محصولی با این فیلترها پیدا نشد." in empty.text
    assert "۰ محصول" in empty.text
    assert 'href="/browse-store#products"' in empty.text
    xss = client.get("/browse-store", params={"q": '"><script>alert(1)</script>'})
    assert xss.status_code == 200
    assert "<script>alert(1)</script>" not in xss.text
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in xss.text

    category_page = client.get("/browse-store", params={"category": c2_slug})
    assert f"<title>{c2_name} در Browse Store | شلف</title>" in category_page.text
    assert '<meta name="robots" content="noindex, follow">' in category_page.text
    assert "۳ محصول" in category_page.text
    assert category_page.text.count('class="product-card"') == 3
    assert all(f"Product {i:02d}" in category_page.text for i in (12, 13, 14))
    assert "Product 11" not in category_page.text
    assert f'<option value="{c2_slug}" selected>' in category_page.text

    unavailable = client.get("/browse-store", params={"availability": "unavailable"})
    assert "۳ محصول" in unavailable.text
    assert unavailable.text.count('class="product-card"') == 3
    assert unavailable.text.count('<span class="pc-availability is-out">ناموجود</span>') == 3
    assert "Product 04" in unavailable.text and "Product 08" in unavailable.text
    assert "Product 12" in unavailable.text and "Product 14" not in unavailable.text
    available_page = client.get("/browse-store", params={"availability": "available"})
    assert "۱۱ محصول" in available_page.text
    assert available_page.text.count('class="product-card"') == 11
    assert "Product 12" not in available_page.text
    assert 'href="?page_num=2"' not in available_page.text

    priced = client.get(
        "/browse-store", params={"min_price": "۱۲۰۰۰۰", "max_price": "۱۳۰۰۰۰"},
    )
    assert "۲ محصول" in priced.text
    assert priced.text.count('class="product-card"') == 2
    assert "Product 13" in priced.text and "Product 12" in priced.text
    assert "Product 14" not in priced.text and "Product 11" not in priced.text
    assert 'name="min_price" type="number" min="0" value="120000"' in priced.text
    assert 'name="max_price" type="number" min="0" value="130000"' in priced.text

    qpage = client.get("/browse-store", params={"q": "Product"})
    assert "۱۴ محصول" in qpage.text
    assert 'href="?q=Product&amp;page_num=2"' in qpage.text
    qpage2 = client.get("/browse-store", params={"q": "Product", "page_num": 2})
    assert "<title>جست‌وجو برای «Product» در Browse Store — صفحه ۲ | شلف</title>" in qpage2.text
    assert '<meta name="robots" content="noindex, follow">' in qpage2.text
    assert qpage2.text.count('class="product-card"') == 2
    assert qpage2.text.index("Product 02") < qpage2.text.index("Product 01")

    detail = client.get(f"/browse-store/p/{product_ids[14]}")
    assert detail.status_code == 200
    assert 'class="breadcrumbs"' in detail.text and 'aria-label="مسیر صفحه"' in detail.text
    assert f'href="/catalog?category={c2_slug}"' in detail.text
    assert 'href="/browse-store"' in detail.text
    assert "product-contact-panel" in detail.text and "store-contact-chips" in detail.text
    assert 'href="tel:09121112233"' in detail.text
    assert "محصولات مرتبط" in detail.text
    assert client.get(f"/browse-store/p/{draft_id}").status_code == 404

    preview = client.get("/seller/store/preview")
    assert preview.status_code == 200
    assert '<meta name="robots" content="noindex, nofollow">' in preview.text
    assert 'rel="canonical"' not in preview.text
    assert f'href="/catalog?category={c2_slug}"' in preview.text
    assert "۱۶ محصول" in preview.text
    assert preview.text.count('class="product-card"') == 16
    assert "Draft Browse Secret" in preview.text and "Unpublished Browse Secret" in preview.text
    assert "Archived Browse Secret" not in preview.text
    assert "Inactive Browse Secret" not in preview.text
    assert 'action="/browse-store"' not in preview.text
    preview_product = client.get(f"/seller/store/preview/p/{draft_id}")
    assert preview_product.status_code == 200
    assert "Draft Browse Secret" in preview_product.text and c3_name in preview_product.text
    assert f'href="/catalog?category={c3_slug}"' in preview_product.text
    assert "محصولات مرتبط" not in preview_product.text

    with SessionLocal() as db:
        cleared = db.get(Store, store_id)
        assert cleared is not None
        for field in (
            "contact_phone", "contact_email", "contact_instagram", "contact_telegram",
            "contact_website",
        ):
            setattr(cleared, field, None)
        db.commit()
    cleared_store = client.get("/browse-store")
    assert "store-contact-panel" not in cleared_store.text
    assert 'href="#contact"' not in cleared_store.text
    cleared_product = client.get(f"/browse-store/p/{product_ids[14]}")
    assert "product-contact-panel" not in cleared_product.text
    assert "store-contact-chips" not in cleared_product.text


def test_catalog_sorting_availability_and_related_products_visibility(client):
    assert signup(client, handle="relatedseller", store="Related Store").status_code == 303
    assert onboard(client, slug="related-store", name="Related Store").status_code == 303
    base_time = datetime.now(timezone.utc) - timedelta(days=1)
    with SessionLocal() as db:
        store_a = db.scalar(select(Store).where(Store.slug == "related-store"))
        assert store_a is not None
        cats = db.scalars(select(Category).order_by(Category.id)).all()
        c1, c2 = cats[0], cats[1]
        user_b = User(
            full_name="Related Seller B", email="related-b@example.com",
            instagram_handle="relatedb", password_hash=hash_password("Password123!"),
            role="seller", is_active=True,
        )
        db.add(user_b)
        db.flush()
        store_b = Store(
            owner_user_id=user_b.id, name="Other Related Store", slug="other-related-store",
            description="Other related store", primary_category_id=c1.id,
            is_public=True, is_published=True,
            onboarding_completed_at=datetime.now(timezone.utc),
        )
        db.add(store_b)
        db.flush()
        user_c = User(
            full_name="Hidden Seller C", email="hidden-c@example.com",
            instagram_handle="hiddenc", password_hash=hash_password("Password123!"),
            role="seller", is_active=True,
        )
        db.add(user_c)
        db.flush()
        store_c = Store(
            owner_user_id=user_c.id, name="Hidden Related Store", slug="hidden-related-store",
            description="Hidden related store", primary_category_id=c1.id,
            is_public=True, is_published=False,
            onboarding_completed_at=datetime.now(timezone.utc),
        )
        db.add(store_c)
        db.commit()
        store_a_id, store_b_id, store_c_id = store_a.id, store_b.id, store_c.id
        cat1_id, cat2_id = c1.id, c2.id
        cat1_name, cat2_name = c1.name_fa, c2.name_fa

    current_id = add_product(
        store_a_id, cat1_id, "Current Related Product", price=50000,
        created_at=base_time + timedelta(minutes=1),
    )
    add_product(
        store_a_id, cat2_id, "Same Store Other Category", price=40000, available=False,
        created_at=base_time + timedelta(minutes=2),
    )
    add_product(
        store_b_id, cat1_id, "Other Store Same Category 1", price=60000,
        created_at=base_time + timedelta(minutes=3),
    )
    add_product(
        store_b_id, cat1_id, "Other Store Same Category 2", price=70000, available=False,
        created_at=base_time + timedelta(minutes=4),
    )
    add_product(
        store_b_id, cat2_id, "Other Store Different Category", price=80000,
        created_at=base_time + timedelta(minutes=5),
    )
    add_product(
        store_b_id, cat1_id, "Related Draft Secret", price=10000,
        status="draft", created_at=base_time,
    )
    add_product(
        store_b_id, cat1_id, "Related Archived Secret", price=10000,
        status="archived", created_at=base_time,
    )
    add_product(
        store_b_id, cat1_id, "Related Inactive Secret", price=10000,
        active=False, created_at=base_time,
    )
    add_product(
        store_c_id, cat1_id, "Hidden Store Secret", price=11000,
        created_at=base_time + timedelta(minutes=6),
    )

    assert client.get("/other-related-store").status_code == 200
    assert client.get("/hidden-related-store").status_code == 404
    assert client.get("/hidden-related-store?q=Hidden").status_code == 404

    detail = client.get(f"/related-store/p/{current_id}")
    assert detail.status_code == 200
    assert 'class="section related-section"' in detail.text
    related_html = detail.text.split('class="section related-section"', 1)[1]
    assert related_html.count('class="product-card"') == 3
    assert "Other Store Same Category 2" in related_html
    assert "Other Store Same Category 1" in related_html
    assert "Same Store Other Category" in related_html
    assert "Current Related Product" not in related_html
    assert "Other Store Different Category" not in detail.text
    assert "Other Related Store" in related_html and "Related Store" in related_html
    assert cat1_name in related_html and cat2_name in related_html
    assert related_html.index("Other Store Same Category 2") < related_html.index(
        "Other Store Same Category 1"
    ) < related_html.index("Same Store Other Category")
    for secret in (
        "Related Draft Secret", "Related Archived Secret",
        "Related Inactive Secret", "Hidden Store Secret",
    ):
        assert secret not in detail.text

    catalog = client.get("/catalog")
    assert catalog.status_code == 200
    assert '<meta name="robots" content="index, follow">' in catalog.text
    assert '<link rel="canonical" href="http://testserver/catalog">' in catalog.text
    assert "پاک کردن فیلترها" not in catalog.text
    assert catalog.text.count('class="product-card"') == 5
    assert catalog.text.count('<span class="pc-availability is-out">ناموجود</span>') == 2
    assert catalog.text.count('<span class="pc-availability">موجود</span>') == 3
    assert cat1_name in catalog.text and cat2_name in catalog.text
    assert "Related Store" in catalog.text and "Other Related Store" in catalog.text
    for forbidden in (
        "Related Draft Secret", "Related Archived Secret",
        "Related Inactive Secret", "Hidden Store Secret",
    ):
        assert forbidden not in catalog.text

    asc = client.get("/catalog?sort=price_asc")
    assert asc.status_code == 200
    assert '<meta name="robots" content="noindex, follow">' in asc.text
    assert '<link rel="canonical" href="http://testserver/catalog">' in asc.text
    assert '<link rel="prev"' not in asc.text and '<link rel="next"' not in asc.text
    assert "پاک کردن فیلترها" in asc.text
    asc_order = [
        "Same Store Other Category", "Current Related Product",
        "Other Store Same Category 1", "Other Store Same Category 2",
        "Other Store Different Category",
    ]
    asc_positions = [asc.text.index(title) for title in asc_order]
    assert asc_positions == sorted(asc_positions)
    desc = client.get("/catalog?sort=price_desc")
    desc_positions = [desc.text.index(title) for title in asc_order]
    assert desc_positions == sorted(desc_positions, reverse=True)
    assert '<meta name="robots" content="noindex, follow">' in desc.text
    invalid_sort = client.get("/catalog?sort=not-a-sort")
    assert '<meta name="robots" content="index, follow">' in invalid_sort.text
    assert "پاک کردن فیلترها" not in invalid_sort.text
    unavailable = client.get("/catalog", params={"availability": "unavailable", "sort": "price_desc"})
    assert '<meta name="robots" content="noindex, follow">' in unavailable.text
    assert unavailable.text.count('class="product-card"') == 2
    assert unavailable.text.index("Other Store Same Category 2") < unavailable.text.index(
        "Same Store Other Category"
    )


def test_pagination_items_stays_compact_at_page_boundaries():
    assert pagination_items(1, 1) == [1]
    assert pagination_items(4, 7) == [1, 2, 3, 4, 5, 6, 7]
    for total in (8, 9, 10, 100, 4000):
        for current in (1, 2, 3, 4, total // 2, total - 2, total - 1, total, total + 5, -3):
            items = pagination_items(current, total)
            numbers = [item for item in items if item is not None]
            expected_current = max(1, min(current, total))
            assert len(items) <= 7, (current, total, items)
            assert numbers == sorted(set(numbers)), (current, total, items)
            assert numbers[0] == 1 and numbers[-1] == total, (current, total, items)
            assert expected_current in numbers, (current, total, items)
            assert items[0] is not None and items[-1] is not None
            assert all(
                left is not None or right is not None
                for left, right in zip(items, items[1:])
            ), (current, total, items)


def test_storefront_pagination_is_bounded_filter_preserving_and_query_bounded(client):
    assert signup(client, handle="pagedseller", store="Paged Store").status_code == 303
    assert onboard(client, slug="paged-store", name="Paged Store").status_code == 303
    base_time = datetime.now(timezone.utc) - timedelta(days=1)
    with SessionLocal() as db:
        store = db.scalar(select(Store).where(Store.slug == "paged-store"))
        assert store is not None
        cats = db.scalars(select(Category).order_by(Category.id)).all()
        assert len(cats) >= 2
        other_user = User(
            full_name="Second Paged Seller", email="paged2@example.com",
            instagram_handle="paged2", password_hash=hash_password("Password123!"),
            role="seller", is_active=True,
        )
        db.add(other_user)
        db.flush()
        other_store = Store(
            owner_user_id=other_user.id, name="Other Paged Store", slug="other-paged-store",
            description="Other paged store", primary_category_id=cats[1].id,
            is_public=True, is_published=True,
            onboarding_completed_at=datetime.now(timezone.utc),
        )
        db.add(other_store)
        db.flush()
        store_id, other_store_id = store.id, other_store.id
        cat1_id, cat2_id = cats[0].id, cats[1].id
        cat1_slug, cat2_slug = cats[0].slug, cats[1].slug
        products = []
        for i in range(1, 121):
            products.append(Product(
                store_id=store_id if i % 2 else other_store_id,
                category_id=cat1_id if ((i - 1) // 2) % 2 == 0 else cat2_id,
                title=f"Paged Product {i:03d}",
                description=f"Paged description {i}",
                price_toman=10000 + i * 1000,
                status="published", is_active=True, is_available=(i % 2 == 1),
                created_at=base_time + timedelta(seconds=i),
            ))
        db.add_all(products)
        db.flush()
        product_ids = [product.id for product in products]
        for i, product in enumerate(products, start=1):
            db.add(ProductImage(
                product_id=product.id, storage_key=f"{i:048x}.webp",
                mime_type="image/webp", size_bytes=1000, sort_order=0,
            ))
        db.commit()

    def page_nav(html):
        assert '<nav class="pagination"' in html
        return html.split('<nav class="pagination"', 1)[1].split("</nav>", 1)[0]

    with client.__class__(client.app, base_url=ORIGIN) as anon:
        # Warm the pooled connection so query counts reflect the request itself.
        assert anon.get("/healthz").status_code == 200

        with captured_sql_queries() as home_queries:
            home = anon.get("/")
        assert home.status_code == 200
        assert home.text.count('class="product-card"') == 8
        assert "Paged Product 120" in home.text and "Paged Product 113" in home.text
        assert len(home_queries) <= 4, home_queries

        with captured_sql_queries() as catalog_queries:
            catalog = anon.get("/catalog")
        assert catalog.status_code == 200
        assert catalog.text.count('class="product-card"') == 12
        assert "Paged Product 120" in catalog.text and "Paged Product 109" in catalog.text
        assert 'href="?page_num=1"' in catalog.text
        assert 'href="?page_num=2" rel="next"' in catalog.text
        assert 'aria-current="page">۱<' in catalog.text
        assert "rel=\"prev\"" not in page_nav(catalog.text)
        assert len(catalog_queries) <= 5, catalog_queries

        nav = page_nav(catalog.text)
        assert len(re.findall(r"<a\b", nav)) <= 8
        assert "page_num=10" in nav and "page_num=5" not in nav
        assert 'class="pagination-gap"' in nav and "…" in nav

        middle = anon.get("/catalog?page_num=5")
        assert middle.status_code == 200
        assert middle.text.count('class="product-card"') == 12
        assert "Paged Product 072" in middle.text and "Paged Product 061" in middle.text
        assert "Paged Product 084" not in middle.text
        middle_nav = page_nav(middle.text)
        assert 'href="?page_num=4" rel="prev"' in middle_nav
        assert 'href="?page_num=6" rel="next"' in middle_nav
        assert 'aria-current="page">۵<' in middle_nav
        assert "page_num=2" not in middle_nav and "page_num=8" not in middle_nav
        assert middle_nav.count('class="pagination-gap"') == 2
        assert len(re.findall(r"<a\b", middle_nav)) <= 9

        last = anon.get("/catalog?page_num=999")
        assert last.status_code == 200
        assert '<link rel="canonical" href="http://testserver/catalog?page_num=10">' in last.text
        assert "Paged Product 012" in last.text and "Paged Product 001" in last.text
        last_nav = page_nav(last.text)
        assert 'href="?page_num=9" rel="prev"' in last_nav
        assert 'rel="next"' not in last_nav
        assert 'aria-current="page">۱۰<' in last_nav
        assert "page_num=5" not in last_nav

        low = anon.get("/catalog?page_num=-3")
        assert low.status_code == 200
        assert '<link rel="canonical" href="http://testserver/catalog">' in low.text
        assert "Paged Product 120" in low.text

        bad_page = anon.get("/catalog?page_num=not-a-number")
        assert bad_page.status_code == 422
        assert "درخواست نامعتبر است." in bad_page.text

        searched = anon.get("/catalog?q=Paged+Product&page_num=3")
        assert searched.status_code == 200
        searched_nav = page_nav(searched.text)
        assert 'href="?q=Paged+Product&amp;page_num=2" rel="prev"' in searched_nav
        assert 'href="?q=Paged+Product&amp;page_num=4" rel="next"' in searched_nav

        with captured_sql_queries() as filtered_catalog_queries:
            filtered_catalog = anon.get(
                f"/catalog?category={cat2_slug}&sort=price_asc&page_num=2"
            )
        assert filtered_catalog.status_code == 200
        assert "۶۰ محصول" in filtered_catalog.text
        assert len(filtered_catalog_queries) <= 5, filtered_catalog_queries
        filtered_nav = page_nav(filtered_catalog.text)
        assert (
            f'href="?category={cat2_slug}&amp;sort=price_asc&amp;page_num=1" rel="prev"'
            in filtered_nav
        )
        assert (
            f'href="?category={cat2_slug}&amp;sort=price_asc&amp;page_num=3" rel="next"'
            in filtered_nav
        )

        asc_page1 = anon.get("/catalog?sort=price_asc")
        asc_page2 = anon.get("/catalog?sort=price_asc&page_num=2")
        assert re.findall(r'<b class="pc-title">([^<]+)</b>', asc_page1.text)[0] == "Paged Product 001"
        assert re.findall(r'<b class="pc-title">([^<]+)</b>', asc_page2.text)[0] == "Paged Product 013"

        with captured_sql_queries() as store_queries:
            store_page = anon.get("/paged-store?page_num=2")
        assert store_page.status_code == 200
        assert "<title>Paged Store — صفحه ۲ | شلف</title>" in store_page.text
        assert store_page.text.count('class="product-card"') == 12
        assert "Paged Product 119" not in store_page.text
        assert len(store_queries) <= 4, store_queries
        store_nav = page_nav(store_page.text)
        assert 'href="?page_num=1" rel="prev"' in store_nav
        assert 'href="?page_num=3" rel="next"' in store_nav

        with captured_sql_queries() as filtered_store_queries:
            filtered_store = anon.get(
                f"/paged-store?category={cat1_slug}&sort=price_asc&page_num=2"
            )
        assert filtered_store.status_code == 200
        assert "۳۰ محصول" in filtered_store.text
        assert len(filtered_store_queries) <= 5, filtered_store_queries
        filtered_store_nav = page_nav(filtered_store.text)
        assert (
            f'href="?category={cat1_slug}&amp;sort=price_asc&amp;page_num=1" rel="prev"'
            in filtered_store_nav
        )
        assert (
            f'href="?category={cat1_slug}&amp;sort=price_asc&amp;page_num=3" rel="next"'
            in filtered_store_nav
        )

        with captured_sql_queries() as product_queries:
            detail = anon.get(f"/paged-store/p/{product_ids[0]}")
        assert detail.status_code == 200
        assert "Paged Product 001" in detail.text
        assert len(product_queries) <= 4, product_queries


def test_inquiry_contact_validation_rejects_invalid_and_preserves_form(client):
    assert signup(client, handle="inquiryseller", store="Inquiry Store").status_code == 303
    assert onboard(client, slug="inquiry-store", name="Inquiry Store").status_code == 303
    assert create_product(client, title="Inquiry Product", sku="INQ-1").status_code == 303
    with SessionLocal() as db:
        product_id = db.scalar(select(Product.id).where(Product.sku == "INQ-1"))
        assert product_id is not None
    path = f"/inquiry-store/p/{product_id}"
    invalid_cases = [
        ({"name": "A"}, "نام شما"),
        ({"name": "   "}, "نام شما"),
        ({"name": "x" * 121}, "نام شما"),
        ({"message": "   "}, "پیام شما"),
        ({"message": "x" * 2001}, "پیام شما"),
        ({"phone": "abc"}, "شماره تماس"),
        ({"phone": "12345"}, "شماره تماس"),
        ({"phone": "1234567890123456"}, "شماره تماس"),
        ({"phone": "0912)3456789"}, "شماره تماس"),
        ({"email": "bad-email"}, "ایمیل"),
        ({"email": "a@b"}, "ایمیل"),
        ({"email": "x" * 250 + "@a.com"}, "ایمیل"),
        ({"instagram": "bad handle!"}, "اینستاگرام"),
        ({"instagram": "@"}, "اینستاگرام"),
        ({"instagram": "a" * 31}, "اینستاگرام"),
        ({"instagram": "bad..handle"}, "اینستاگرام"),
        ({"instagram": "bad."}, "اینستاگرام"),
        ({"instagram": "", "phone": "", "email": ""}, "راه‌های تماس"),
    ]
    with client.__class__(client.app, base_url=ORIGIN) as guest:
        page = guest.get(path)
        assert page.status_code == 200
        token = csrf_from(page.text)
        base = {
            "name": "Customer", "instagram": "", "phone": "09120000000", "email": "",
            "message": "Hello", "website": "", "csrf": token,
        }
        for patch, expected in invalid_cases:
            r = guest.post(
                f"{path}/inquire", data={**base, **patch}, headers=headers(),
                follow_redirects=False,
            )
            assert r.status_code == 400, patch
            assert expected in r.text and 'role="alert"' in r.text, patch
            assert "name=\"name\"" in r.text and "name=\"message\"" in r.text
        xss = guest.post(
            f"{path}/inquire",
            data={
                **base, "name": "Ali <b>X</b>", "email": "bad-email",
                "message": "<script>alert(1)</script>",
            },
            headers=headers(), follow_redirects=False,
        )
        assert xss.status_code == 400
        assert "value=\"Ali &lt;b&gt;X&lt;/b&gt;\"" in xss.text
        assert "&lt;script&gt;alert(1)&lt;/script&gt;" in xss.text
        assert "<script>alert(1)</script>" not in xss.text and "<b>X</b>" not in xss.text
    with SessionLocal() as db:
        assert db.scalar(select(func.count(Inquiry.id))) == 0


def test_inquiry_accepts_contact_methods_and_shows_success_notices(client):
    assert signup(client, handle="inquiryseller2", store="Inquiry Store 2").status_code == 303
    assert onboard(client, slug="inquiry-store-2", name="Inquiry Store 2").status_code == 303
    assert create_product(client, title="Inquiry Product 2", sku="INQ-2").status_code == 303
    with SessionLocal() as db:
        product_id = db.scalar(select(Product.id).where(Product.sku == "INQ-2"))
        assert product_id is not None
    path = f"/inquiry-store-2/p/{product_id}"
    with client.__class__(client.app, base_url=ORIGIN) as guest:
        page = guest.get(path)
        token = csrf_from(page.text)
        r = guest.post(
            f"{path}/inquire",
            data={
                "name": "Email Buyer", "instagram": "", "phone": "",
                "email": "Buyer@Example.COM", "message": "Email contact only",
                "website": "", "csrf": token,
            },
            headers=headers(), follow_redirects=False,
        )
        assert r.status_code == 303
        assert r.headers["location"] == f"{path}?sent=1"
        success_page = guest.get(r.headers["location"])
        assert success_page.status_code == 200
        assert 'class="success"' in success_page.text
        assert "درخواست شما ثبت شد. فروشنده از طریق اطلاعات تماس واردشده با شما ارتباط می‌گیرد." in success_page.text
        for query in ("", "?sent=0", "?sent=true", "?sent=2"):
            assert "درخواست شما ثبت شد" not in guest.get(f"{path}{query}").text

        r = guest.post(
            f"{path}/inquire",
            data={
                "name": "Phone Buyer", "instagram": "@My_Shop.1",
                "phone": "۰۹۱۲ ۷۶۵ ۴۳۲۱", "email": "",
                "message": "Phone contact", "website": "", "csrf": token,
            },
            headers=headers(), follow_redirects=False,
        )
        assert r.status_code == 303
        r = guest.post(
            f"{path}/inquire",
            data={
                "name": "Insta Buyer", "instagram": "OnlyInsta", "phone": "",
                "email": "", "message": "Instagram contact", "website": "", "csrf": token,
            },
            headers=headers(), follow_redirects=False,
        )
        assert r.status_code == 303
        r = guest.post(
            f"{path}/inquire",
            data={
                "name": "<script>alert(1)</script>", "instagram": "xssbuyer", "phone": "",
                "email": "", "message": "<img src=x onerror=alert(1)>", "website": "",
                "csrf": token,
            },
            headers=headers(), follow_redirects=False,
        )
        assert r.status_code == 303
    with SessionLocal() as db:
        inquiries = db.scalars(select(Inquiry).order_by(Inquiry.id)).all()
        assert len(inquiries) == 4
        email_only, phone_one, insta_only, xss_one = inquiries
        assert email_only.customer_email == "buyer@example.com"
        assert email_only.customer_phone is None and email_only.customer_instagram is None
        assert phone_one.customer_phone == "0912 765 4321"
        assert phone_one.customer_instagram == "my_shop.1"
        assert phone_one.customer_email is None
        assert insta_only.customer_instagram == "onlyinsta"
        assert xss_one.customer_name == "<script>alert(1)</script>"
        first_id = email_only.id

    preview = client.get(f"/seller/store/preview/p/{product_id}?sent=1")
    assert preview.status_code == 200 and "preview-banner" in preview.text
    assert "درخواست شما ثبت شد" not in preview.text

    inbox = client.get("/seller/inquiries")
    assert inbox.status_code == 200
    assert "Email Buyer" in inbox.text and "Phone Buyer" in inbox.text
    assert "0912 765 4321" in inbox.text and "۰۹۱۲ ۷۶۵ ۴۳۲۱" not in inbox.text
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in inbox.text
    assert "<script>alert(1)</script>" not in inbox.text
    assert "&lt;img src=x onerror=alert(1)&gt;" in inbox.text
    auth_token = csrf_from(inbox.text)
    r = client.post(
        f"/seller/inquiries/{first_id}",
        data={"status": "answered", "seller_note": "پیگیری شد", "csrf": auth_token},
        headers=headers(), follow_redirects=False,
    )
    assert r.status_code == 303
    assert r.headers["location"] == "/seller/inquiries?ok=inquiry_updated"
    updated = client.get(r.headers["location"])
    assert updated.status_code == 200
    assert "وضعیت درخواست ذخیره شد و یادداشت شما نیز به‌روزرسانی شد." in updated.text
    assert "پاسخ‌داده‌شده" in updated.text
    unknown = client.get("/seller/inquiries?ok=unknown")
    assert "وضعیت درخواست ذخیره شد" not in unknown.text


def test_inquiry_validation_boundaries_missing_fields_and_normalization(client):
    assert signup(client, handle="edgeinquiryseller", store="Edge Inquiry Store").status_code == 303
    assert onboard(client, slug="edge-inquiry-store", name="Edge Inquiry Store").status_code == 303
    assert create_product(client, title="Edge Inquiry Product", sku="EDGE-INQ").status_code == 303
    with SessionLocal() as db:
        product_id = db.scalar(select(Product.id).where(Product.sku == "EDGE-INQ"))
        assert product_id is not None
    path = f"/edge-inquiry-store/p/{product_id}"

    with client.__class__(client.app, base_url=ORIGIN) as guest:
        page = guest.get(path)
        assert page.status_code == 200
        token = csrf_from(page.text)

        # Missing name/message fields render a localized 400 page instead of a 422 JSON body.
        missing = guest.post(
            f"{path}/inquire",
            data={"phone": "09120000000", "csrf": token, "website": ""},
            headers=headers(), follow_redirects=False,
        )
        assert missing.status_code == 400
        assert missing.headers["content-type"].startswith("text/html")
        assert 'role="alert"' in missing.text and 'id="inquiry-error"' in missing.text
        assert 'aria-describedby="inquiry-error"' in missing.text
        assert "نام شما باید بین ۲ تا ۱۲۰ کاراکتر باشد." in missing.text
        assert re.search(r'name="name"[^>]*value=""', missing.text)
        assert 'name="message"' in missing.text

        missing_message = guest.post(
            f"{path}/inquire",
            data={"name": "Ali", "phone": "09120000000", "csrf": token, "website": ""},
            headers=headers(), follow_redirects=False,
        )
        assert missing_message.status_code == 400
        assert missing_message.headers["content-type"].startswith("text/html")
        assert "پیام شما باید بین ۱ تا ۲۰۰۰ کاراکتر باشد." in missing_message.text
        assert re.search(r'name="name"[^>]*value="Ali"', missing_message.text)

        def submit(data):
            return guest.post(
                f"{path}/inquire",
                data={**data, "csrf": token, "website": ""},
                headers=headers(), follow_redirects=False,
            )

        arabic_phone_message = "  ?  "
        r = submit({
            "name": "  سا  ", "instagram": "@١٢٣shop", "phone": "٠٩١٢(٣٤٥)٦٧٨٩",
            "email": "", "message": arabic_phone_message,
        })
        assert r.status_code == 303 and r.headers["location"] == f"{path}?sent=1"

        max_phone = "+98 (912) 765-4321"
        max_email = (
            "a" * 64 + "@" + "b" * 63 + "." + "c" * 63 + "." + "d" * 57 + ".com"
        )
        assert len(max_email) == 254
        max_message = "A" * 10 + "\r\n" + "B" * 10 + "\r\n" + "C" * 1976
        assert len(max_message) == 2000
        r = submit({
            "name": "N" * 120, "instagram": "@My_Shop.1", "phone": max_phone,
            "email": "  Buyer.Name+tag@Sub.Example.COM  ", "message": max_message,
        })
        assert r.status_code == 303 and r.headers["location"] == f"{path}?sent=1"

        for name, contacts, message in (
            ("Seven", {"phone": "12-34-567"}, "Seven digit phone"),
            ("Insta", {"instagram": "@" + "a" * 30}, "Thirty character handle"),
            ("Email", {"email": max_email}, "Maximum length email"),
        ):
            r = submit({
                "name": name, "instagram": contacts.get("instagram", ""),
                "phone": contacts.get("phone", ""), "email": contacts.get("email", ""),
                "message": message,
            })
            assert r.status_code == 303 and r.headers["location"] == f"{path}?sent=1", name

        success_page = guest.get(f"{path}?sent=1")
        assert success_page.status_code == 200 and "درخواست شما ثبت شد" in success_page.text

        base = {
            "name": "Customer", "instagram": "", "phone": "09120000000",
            "email": "", "message": "Hello",
        }
        invalid_cases = [
            ({"name": "A\nB"}, "نام شما"),
            ({"message": "Hello\x0bWorld"}, "پیام شما"),
            ({"phone": "123456"}, "شماره تماس"),
            ({"phone": "98+1234567"}, "شماره تماس"),
            ({"phone": "091234567-"}, "شماره تماس"),
            ({"phone": "(091234567"}, "شماره تماس"),
            ({"email": "a..b@example.com"}, "ایمیل"),
            ({"email": "a@-example.com"}, "ایمیل"),
            ({"email": "a b@example.com"}, "ایمیل"),
            ({"instagram": "@.bad"}, "اینستاگرام"),
        ]
        for patch, expected in invalid_cases:
            r = submit({**base, **patch})
            assert r.status_code == 400, patch
            assert r.headers["content-type"].startswith("text/html"), patch
            assert expected in r.text and 'role="alert"' in r.text, patch

        preserved = submit({
            "name": '  <b>Ali "A"</b>  ',
            "instagram": '@Bad "Handle"!',
            "phone": "0912 (345) 6789",
            "email": 'bad"mail',
            "message": '  <script>alert("x")</script>\nخط دوم  ',
        })
        assert preserved.status_code == 400
        assert "ایمیل واردشده معتبر نیست." in preserved.text
        assert 'value="  &lt;b&gt;Ali &#34;A&#34;&lt;/b&gt;  "' in preserved.text
        assert 'value="@Bad &#34;Handle&#34;!"' in preserved.text
        assert 'value="0912 (345) 6789"' in preserved.text
        assert 'value="bad&#34;mail"' in preserved.text
        assert '&lt;script&gt;alert(&#34;x&#34;)&lt;/script&gt;\nخط دوم' in preserved.text
        assert "<b>Ali" not in preserved.text and '<script>alert("x")' not in preserved.text

    with SessionLocal() as db:
        rows = db.scalars(select(Inquiry).order_by(Inquiry.id)).all()
        assert len(rows) == 5
        arabic, maximum, seven, insta, email = rows
        assert arabic.customer_name == "سا"
        assert arabic.customer_instagram == "123shop"
        assert arabic.customer_phone == "0912(345)6789"
        assert arabic.customer_email is None
        assert arabic.message == "?"
        assert maximum.customer_name == "N" * 120
        assert maximum.customer_instagram == "my_shop.1"
        assert maximum.customer_phone == max_phone
        assert maximum.customer_email == "buyer.name+tag@sub.example.com"
        assert maximum.message == "A" * 10 + "\n" + "B" * 10 + "\n" + "C" * 1976
        assert len(maximum.message) == 1998
        assert seven.customer_phone == "12-34-567"
        assert seven.customer_instagram is None and seven.customer_email is None
        assert insta.customer_instagram == "a" * 30
        assert insta.customer_phone is None and insta.customer_email is None
        assert email.customer_email == max_email
        assert email.customer_phone is None and email.customer_instagram is None
        for row in rows:
            assert row.product_id == product_id
            assert row.product_title_snapshot == "Edge Inquiry Product"
            assert row.product_price_snapshot_toman == 120000
            assert row.status == "new"


def test_inquiry_security_rate_limit_and_seller_update_guards(client):
    assert signup(client, handle="inquiryguard", store="Inquiry Guard Store").status_code == 303
    assert onboard(client, slug="inquiry-guard-store", name="Inquiry Guard Store").status_code == 303
    assert create_product(client, title="Inquiry Guard Product", sku="GUARD-INQ").status_code == 303
    with SessionLocal() as db:
        product_id = db.scalar(select(Product.id).where(Product.sku == "GUARD-INQ"))
        assert product_id is not None
    path = f"/inquiry-guard-store/p/{product_id}"
    payload = {
        "name": "Security Customer", "instagram": "", "phone": "09120000000",
        "email": "", "message": "Security check", "website": "",
    }

    with client.__class__(client.app, base_url=ORIGIN) as guest:
        page = guest.get(path)
        assert page.status_code == 200
        token = csrf_from(page.text)
        assert guest.post(
            f"{path}/inquire", data={**payload, "csrf": "invalid-csrf"},
            headers=headers(), follow_redirects=False,
        ).status_code == 403
        assert guest.post(
            f"{path}/inquire", data={**payload, "csrf": token},
            headers=headers("http://evil.example"), follow_redirects=False,
        ).status_code == 403
        assert guest.post(
            f"{path}/inquire", data={**payload, "csrf": token, "website": "spam"},
            headers=headers(), follow_redirects=False,
        ).status_code == 403
        with SessionLocal() as db:
            assert db.scalar(select(func.count(Inquiry.id))) == 0

        # Validation errors consume the inquiry rate limit before rendering.
        invalid = guest.post(
            f"{path}/inquire", data={**payload, "name": "A", "csrf": token},
            headers=headers(), follow_redirects=False,
        )
        assert invalid.status_code == 400
        with SessionLocal() as db:
            bucket = db.scalar(select(RateLimitBucket).where(RateLimitBucket.key.like("inquiry:%")))
            assert bucket is not None
            bucket.count = 20
            db.commit()
        limited = guest.post(
            f"{path}/inquire", data={**payload, "csrf": token},
            headers=headers(), follow_redirects=False,
        )
        assert limited.status_code == 429
        assert limited.headers["retry-after"] == "900"
        assert "تعداد درخواست‌ها بیش از حد مجاز است" in limited.text
        with SessionLocal() as db:
            assert db.scalar(select(func.count(Inquiry.id))) == 0

    with TestClient(client.app, base_url=ORIGIN, client=("203.0.113.10", 50000)) as other_ip:
        page = other_ip.get(path)
        assert page.status_code == 200
        token = csrf_from(page.text)
        for name, phone, message in (
            ("First Customer", "09120000001", "First inquiry"),
            ("Second Customer", "09120000002", "Second inquiry"),
        ):
            r = other_ip.post(
                f"{path}/inquire",
                data={
                    "name": name, "instagram": "", "phone": phone, "email": "",
                    "message": message, "website": "", "csrf": token,
                },
                headers=headers(), follow_redirects=False,
            )
            assert r.status_code == 303 and r.headers["location"] == f"{path}?sent=1"

    with SessionLocal() as db:
        rows = db.scalars(select(Inquiry).order_by(Inquiry.id)).all()
        assert [row.customer_name for row in rows] == ["First Customer", "Second Customer"]
        first_id, second_id = rows[0].id, rows[1].id
        buckets = {b.key: b.count for b in db.scalars(select(RateLimitBucket)).all()}
        assert buckets["inquiry:203.0.113.10"] == 2
        assert any(key.startswith("inquiry:") and count == 21 for key, count in buckets.items())

    inbox = client.get("/seller/inquiries")
    assert inbox.status_code == 200
    assert "First Customer" in inbox.text and "Second Customer" in inbox.text
    auth_token = csrf_from(inbox.text)

    assert client.post(
        f"/seller/inquiries/{first_id}",
        data={"status": "answered", "seller_note": "x", "csrf": "bad"},
        headers=headers(), follow_redirects=False,
    ).status_code == 403
    assert client.post(
        f"/seller/inquiries/{first_id}",
        data={"status": "answered", "seller_note": "x", "csrf": auth_token},
        headers=headers("http://evil.example"), follow_redirects=False,
    ).status_code == 403
    for data in (
        {"status": "bogus", "seller_note": "Should not save"},
        {"status": "answered", "seller_note": "x" * 2001},
    ):
        r = client.post(
            f"/seller/inquiries/{first_id}",
            data={**data, "csrf": auth_token}, headers=headers(), follow_redirects=False,
        )
        assert r.status_code == 400

    with client.__class__(client.app, base_url=ORIGIN) as other_seller:
        assert signup(other_seller, handle="inquiryother", store="Inquiry Other Store").status_code == 303
        assert onboard(other_seller, slug="inquiry-other-store", name="Inquiry Other Store").status_code == 303
        other_token = csrf_from(other_seller.get("/seller/inquiries").text)
        r = other_seller.post(
            f"/seller/inquiries/{first_id}",
            data={"status": "resolved", "seller_note": "Cross tenant", "csrf": other_token},
            headers=headers(), follow_redirects=False,
        )
        assert r.status_code == 400

    with SessionLocal() as db:
        unchanged = db.get(Inquiry, first_id)
        assert unchanged is not None
        assert unchanged.status == "new" and unchanged.seller_note is None

    r = client.post(
        f"/seller/inquiries/{first_id}",
        data={"status": "answered", "seller_note": "  <b>پیگیری</b>  ", "csrf": auth_token},
        headers=headers(), follow_redirects=False,
    )
    assert r.status_code == 303 and r.headers["location"] == "/seller/inquiries?ok=inquiry_updated"
    with SessionLocal() as db:
        updated_row = db.get(Inquiry, first_id)
        assert updated_row is not None
        assert updated_row.status == "answered"
        assert updated_row.seller_note == "<b>پیگیری</b>"
    updated = client.get(r.headers["location"])
    assert updated.status_code == 200
    assert "وضعیت درخواست ذخیره شد و یادداشت شما نیز به‌روزرسانی شد." in updated.text
    assert "&lt;b&gt;پیگیری&lt;/b&gt;" in updated.text and "<b>پیگیری</b>" not in updated.text

    answered = client.get("/seller/inquiries?status=answered")
    assert answered.status_code == 200
    assert "First Customer" in answered.text and "Second Customer" not in answered.text
    new_only = client.get("/seller/inquiries?status=new")
    assert new_only.status_code == 200
    assert "Second Customer" in new_only.text and "First Customer" not in new_only.text
    assert "درخواستی وجود ندارد." in client.get("/seller/inquiries?status=resolved").text
    invalid_filter = client.get("/seller/inquiries?status=bogus")
    assert invalid_filter.status_code == 200
    assert "First Customer" in invalid_filter.text and "Second Customer" in invalid_filter.text

    r = client.post(
        f"/seller/inquiries/{first_id}",
        data={"status": "resolved", "seller_note": "   \t ", "csrf": auth_token},
        headers=headers(), follow_redirects=False,
    )
    assert r.status_code == 303 and r.headers["location"] == "/seller/inquiries?ok=inquiry_updated"
    with SessionLocal() as db:
        resolved = db.get(Inquiry, first_id)
        assert resolved is not None and resolved.status == "resolved" and resolved.seller_note is None
    assert "Second Customer" in client.get(f"/seller/inquiries?status=new").text
    assert "First Customer" not in client.get(f"/seller/inquiries?status=new").text


def test_design_system_tokens_rtl_logical_css_and_accessibility_structure(client):
    root = Path(__file__).resolve().parents[1]
    css = (root / "app/static/style.css").read_text(encoding="utf-8")
    for token in (
        "--space-1:4px;", "--space-10:56px;", "--font-size-xs:10px;",
        "--font-size-3xl:32px;", "--radius-sm:0;", "--radius-lg:0;",
        "--shadow-1:4px 4px 0 var(--line);", "--shadow-7:10px 10px 0 var(--ink);",
    ):
        assert token in css, token
    for logical_property in (
        "inset-inline-start:", "inset-inline-end:", "padding-inline-start:",
        "padding-inline-end:", "margin-inline-start:", "border-inline-end:",
        "text-align:start",
    ):
        assert logical_property in css, logical_property
    assert not re.search(r"(?:padding|margin|border)-(?:left|right)\s*:", css)
    assert not re.search(r"(?:text-align|float)\s*:\s*(?:left|right)\b", css)
    assert not re.search(
        r"\.(?:ticker|wave|brand-word|mini-inquiries|confirm-section|product-tabs|manage-stock)(?![a-z0-9-])",
        css,
    )
    assert not re.search(r"@keyframes\s+(?:marquee|wave)\b", css)
    assert "@import" not in css and "url(" not in css
    assert "http://" not in css and "https://" not in css

    templates = sorted((root / "app/templates").rglob("*.html"))
    assert templates
    for template in templates:
        markup = template.read_text(encoding="utf-8")
        assert not re.search(r"<(?:script|style)\b", markup, re.I), template
        assert not re.search(r"\sstyle\s*=", markup, re.I), template
        for tag in re.finditer(r"<img\b[^>]*>", markup, re.I | re.S):
            assert re.search(r'\balt="[^"]+"', tag.group(0)), (template, tag.group(0))
        for tag in re.finditer(r"<th\b[^>]*>", markup, re.I | re.S):
            assert re.search(r'\bscope="col"', tag.group(0)), (template, tag.group(0))

    home = client.get("/")
    assert home.status_code == 200
    assert "ticker" not in home.text and "👋" not in home.text
    assert 'class="nav-link" href="/catalog" aria-label="کاتالوگ"' in home.text
    assert 'class="nav-link" href="/login" aria-label="ورود"' in home.text

    assert signup(client, handle="designseller", store="Design Store").status_code == 303
    assert onboard(client, slug="design-store", name="Design Store").status_code == 303
    dashboard = client.get("/seller/dashboard")
    assert dashboard.status_code == 200
    assert "👋" not in dashboard.text and 'class="wave"' not in dashboard.text
    assert 'class="nav-link" href="/seller/dashboard" aria-label="پنل من"' in dashboard.text
    assert 'class="nav-link nav-button" type="submit" aria-label="خروج"' in dashboard.text

    subscription = client.get("/seller/subscription")
    assert subscription.status_code == 200
    meter = re.search(r'<progress class="meter subscription-meter"[^>]*>', subscription.text)
    assert meter is not None
    meter_tag = meter.group(0)
    for attr in (
        'max="10"', 'value="0"', 'aria-valuemin="0"',
        'aria-valuemax="10"', 'aria-valuenow="0"',
    ):
        assert attr in meter_tag, attr

    make_admin("designadmin@example.com")
    admin = login_as(client.app, "designadmin@example.com", "AdminPassword123!")
    try:
        overview = admin.get("/admin")
        assert overview.status_code == 200
        assert 'class="nav-link" href="/admin" aria-label="مدیریت"' in overview.text
        admin_meter = re.search(r'<progress class="meter"[^>]*>', overview.text)
        assert admin_meter is not None
        admin_meter_tag = admin_meter.group(0)
        for attr in (
            'aria-valuemin="0"', 'aria-valuemax="1"', 'aria-valuenow="0"',
        ):
            assert attr in admin_meter_tag, attr
        users = admin.get("/admin/users")
        assert users.status_code == 200
        assert '<th scope="col">کاربر</th>' in users.text
        assert re.search(r'<table class="admin-table">\s*<thead>\s*<tr><th scope="col">', users.text)
    finally:
        admin.__exit__(None, None, None)


def test_seo_social_image_fallbacks_and_long_meta_description(client):
    assert signup(client, handle="seofallback", store="SEO Fallback Store").status_code == 303
    assert onboard(client, slug="seo-fallback-store", name="SEO Fallback Store").status_code == 303
    long_description = "Long description " + "d" * 300
    with SessionLocal() as db:
        store = db.scalar(select(Store).where(Store.slug == "seo-fallback-store"))
        assert store is not None
        store.description = long_description
        db.commit()
        store_id = store.id
    product_id = add_product(
        store_id, category_id(), "SEO Fallback Product", price=88000,
        description="Product fallback description",
    )
    product_path = f"/seo-fallback-store/p/{product_id}"

    store_page = client.get("/seo-fallback-store")
    assert store_page.status_code == 200
    assert '<meta property="og:image" content="http://testserver/static/og-default.png">' in store_page.text
    assert '<meta property="og:image:alt" content="ویترین فروشگاه SEO Fallback Store">' in store_page.text
    assert '<meta name="twitter:image" content="http://testserver/static/og-default.png">' in store_page.text
    description = re.search(r'<meta name="description" content="([^"]*)">', store_page.text)
    assert description is not None
    assert len(description.group(1)) == 160 and description.group(1).endswith("…")
    assert long_description not in store_page.text.split("<head>", 1)[1].split("</head>", 1)[0]

    product_page = client.get(product_path)
    assert product_page.status_code == 200
    assert '<meta property="og:image" content="http://testserver/static/og-default.png">' in product_page.text
    assert '<meta property="og:image:alt" content="SEO Fallback Product">' in product_page.text

    token = csrf_from(client.get("/seller/dashboard").text)
    r = client.post(
        "/seller/store/media",
        data={"csrf": token, "remove_logo": "false", "remove_cover": "false"},
        files={"logo": ("logo.png", png_bytes(), "image/png")},
        headers=headers(), follow_redirects=False,
    )
    assert r.status_code == 303
    with SessionLocal() as db:
        store = db.get(Store, store_id)
        assert store is not None and store.logo_key and not store.cover_key
        logo_key = store.logo_key

    for path in ("/seo-fallback-store", product_path):
        page = client.get(path)
        assert page.status_code == 200, path
        assert f'<meta property="og:image" content="http://testserver/media/{logo_key}">' in page.text
        assert '<meta property="og:image:alt" content="لوگوی فروشگاه SEO Fallback Store">' in page.text
        assert f'<meta name="twitter:image" content="http://testserver/media/{logo_key}">' in page.text

    r = client.post(
        "/seller/store/media",
        data={"csrf": token, "remove_logo": "false", "remove_cover": "false"},
        files={"cover": ("cover.png", png_bytes(), "image/png")},
        headers=headers(), follow_redirects=False,
    )
    assert r.status_code == 303
    with SessionLocal() as db:
        store = db.get(Store, store_id)
        assert store is not None
        assert store.logo_key == logo_key and store.cover_key and store.cover_key != logo_key
        cover_key = store.cover_key

    for path, alt in (
        ("/seo-fallback-store", "تصویر فروشگاه SEO Fallback Store"),
        (product_path, "تصویر فروشگاه SEO Fallback Store"),
    ):
        page = client.get(path)
        assert page.status_code == 200, path
        assert f'<meta property="og:image" content="http://testserver/media/{cover_key}">' in page.text
        assert f'<meta property="og:image:alt" content="{alt}">' in page.text
        assert f'<meta name="twitter:image" content="http://testserver/media/{cover_key}">' in page.text


def assert_persian_error_page(response, status_code, title):
    assert response.status_code == status_code, response.text[:500]
    assert response.headers["content-type"].startswith("text/html")
    assert '<html lang="fa" dir="rtl">' in response.text
    assert response.text.count("<h1>") == 1
    assert f"<h1>{title}</h1>" in response.text
    assert f"خطای {persian_digits(str(status_code))}" in response.text
    assert '<meta name="robots" content="noindex, nofollow">' in response.text
    assert 'rel="canonical"' not in response.text
    assert '{"detail"' not in response.text
    assert "Not Found" not in response.text
    assert "شناسه پیگیری:" in response.text
    assert response.headers["x-request-id"]
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["x-content-type-options"] == "nosniff"


def test_persian_error_pages_and_machine_error_responses(client):
    # Unknown public page: Persian HTML error page with helpful navigation.
    r = client.get("/this-page-does-not-exist")
    assert_persian_error_page(r, 404, "صفحه پیدا نشد")
    assert "این صفحه پیدا نشد" in r.text
    assert 'href="/"' in r.text and "صفحه اصلی شلف" in r.text
    assert 'href="/catalog"' in r.text and "مشاهده کاتالوگ" in r.text
    assert "/this-page-does-not-exist" not in r.text

    # Unpublished storefronts use the same generic 404 without leaking store details.
    assert signup(client, handle="errorstore", store="Error Store").status_code == 303
    assert onboard(client, slug="error-store", name="Error Store").status_code == 303
    with client.__class__(client.app, base_url=ORIGIN) as anon:
        assert anon.get("/error-store").status_code == 200
    token = csrf_from(client.get("/seller/store/settings").text)
    unpublished = client.post(
        "/seller/store/publish",
        data={"action": "unpublish", "csrf": token},
        headers=headers(), follow_redirects=False,
    )
    assert unpublished.status_code == 303
    with client.__class__(client.app, base_url=ORIGIN) as anon:
        hidden = anon.get("/error-store")
    assert_persian_error_page(hidden, 404, "صفحه پیدا نشد")
    assert "Error Store" not in hidden.text and "error-store" not in hidden.text

    # Seller-facing 404 keeps a contextual link back to the seller panel.
    seller_missing = client.get("/seller/products/999999/edit")
    assert_persian_error_page(seller_missing, 404, "صفحه پیدا نشد")
    assert 'href="/seller/dashboard"' in seller_missing.text
    assert "پنل فروشنده" in seller_missing.text

    # Admin users hitting seller-only routes get the same masked page with an admin link.
    make_admin("erroradmin@example.com")
    admin = login_as(client.app, "erroradmin@example.com", "AdminPassword123!")
    try:
        admin_missing = admin.get("/seller/dashboard")
        assert_persian_error_page(admin_missing, 404, "صفحه پیدا نشد")
        assert 'href="/admin"' in admin_missing.text
        assert "مدیریت شلف" in admin_missing.text
    finally:
        admin.__exit__(None, None, None)

    # Unsupported method on a GET-only page keeps the Allow header.
    method_not_allowed = client.post("/catalog", headers=headers())
    assert_persian_error_page(method_not_allowed, 405, "روش درخواست پشتیبانی نمی‌شود")
    assert "GET" in method_not_allowed.headers["allow"]

    # Validation errors from query parsing and oversized path IDs.
    bad_price = client.get("/catalog?min_price=abc")
    assert_persian_error_page(bad_price, 422, "درخواست نامعتبر است")
    assert "درخواست نامعتبر است." in bad_price.text
    oversized_id = client.get("/any-store/p/" + "9" * 30)
    assert_persian_error_page(oversized_id, 422, "درخواست نامعتبر است")

    # CSRF failures render the Persian 403 page instead of JSON/plain text.
    forbidden = client.post(
        "/signup",
        data={
            "full_name": "Nope", "instagram_handle": "nope1", "store_name": "Nope",
            "password": "Password123!", "password_confirm": "Password123!",
            "website": "", "csrf": "bad",
        },
        headers=headers(),
    )
    assert_persian_error_page(forbidden, 403, "دسترسی ممکن نیست")

    # Conflict errors keep their safe Persian detail (already-published product).
    assert create_product(client, title="Error Page Product", sku="ERR-1").status_code == 303
    with SessionLocal() as db:
        product_id = db.scalar(select(Product.id).where(Product.sku == "ERR-1"))
        assert product_id is not None
    token = csrf_from(client.get("/seller/products").text)
    conflict = client.post(
        f"/seller/products/{product_id}/publish",
        data={"csrf": token},
        headers=headers(), follow_redirects=False,
    )
    assert_persian_error_page(conflict, 409, "تداخل در درخواست")
    assert "محصول قبلاً منتشر شده است." in conflict.text

    # Rate limiting preserves Retry-After and explains the wait in Persian.
    login_tokens = re.findall(r'name="csrf" value="([^"]+)"', client.get("/login").text)
    login_token = login_tokens[-1]
    limited = None
    for _ in range(6):
        limited = client.post(
            "/login",
            data={"identifier": "sellerx", "password": "wrong-password", "csrf": login_token, "website": ""},
            headers=headers(), follow_redirects=False,
        )
    assert limited is not None
    assert_persian_error_page(limited, 429, "تعداد درخواست‌ها بیش از حد مجاز است")
    assert limited.headers["retry-after"] == "900"
    assert "تعداد درخواست‌ها بیش از حد مجاز است" in limited.text
    assert "دقیقه دیگر دوباره تلاش کنید" in limited.text

    # Machine callers keep JSON errors.
    as_json = client.get(
        "/this-page-does-not-exist", headers={"Accept": "application/json", **headers()}
    )
    assert as_json.status_code == 404
    assert as_json.headers["content-type"].startswith("application/json")
    assert as_json.json() == {"detail": "Not Found"}
    missing_media = client.get("/media/not-a-valid-key")
    assert missing_media.status_code == 404
    assert missing_media.headers["content-type"].startswith("application/json")

    # Authentication redirects are preserved (not converted to error pages).
    with client.__class__(client.app, base_url=ORIGIN) as anon:
        redirect = anon.get("/seller/dashboard", follow_redirects=False)
    assert redirect.status_code == 303 and redirect.headers["location"] == "/login"

    # Browsers requesting /favicon.ico are redirected to the bundled SVG icon.
    favicon = client.get("/favicon.ico", follow_redirects=False)
    assert favicon.status_code == 308
    assert favicon.headers["location"] == "/static/favicon.svg"
    followed = client.get("/favicon.ico")
    assert followed.status_code == 200
    assert followed.headers["content-type"].startswith("image/svg+xml")
