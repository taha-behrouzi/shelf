import io
import re
from datetime import datetime, timezone

from PIL import Image
from fastapi.testclient import TestClient
from sqlalchemy import func, select

import pytest

from app.config import settings
from app.db import SessionLocal
from app.main import MEDIA, active_subscription
from app.models import (
    AuditLog, AuthSession, Category, Inquiry, Product, ProductImage, Store, Subscription, User
)
from app.security import hash_password, verify_password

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


def create_product(client, title="Test Product", sku="SKU-1", content=None, filename="photo.png"):
    page = client.get("/seller/products/new")
    token = csrf_from(page.text)
    files = [("images", (filename, content if content is not None else png_bytes(), "image/png"))]
    return client.post(
        "/seller/products/new",
        data={
            "title": title, "description": "Test description", "price_toman": "120000",
            "category_id": str(category_id()), "sku": sku, "is_available": "true", "csrf": token,
        },
        files=files,
        headers=headers(),
        follow_redirects=False,
    )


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
        assert db.get(Inquiry, inq_id).status == "answered"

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
        first_id, first_key = first.id, db.scalar(select(ProductImage)).storage_key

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
        new_logo, new_cover = store.logo_key, store.cover_key
    assert new_logo and new_logo != logo_key and (MEDIA / new_logo).is_file()
    assert not (MEDIA / logo_key).exists()
    assert new_cover is None and not (MEDIA / cover_key).exists()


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
            assert db.get(Store, store_one_id).is_public is False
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
            assert target.is_active is False
            assert db.get(Store, store_id).is_public is False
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
            assert db.get(User, seller_id).is_active is True
            assert db.get(Store, store_id).is_public is False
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
