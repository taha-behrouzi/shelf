from datetime import datetime, timedelta, timezone
from pathlib import Path as FilePath
from urllib.parse import urlsplit, urlencode
from xml.sax.saxutils import escape as xml_escape
import re, secrets, hashlib, io, os, logging, time, warnings, ipaddress, math
from fastapi import FastAPI, Request, Depends, Form, UploadFile, File, HTTPException, Path
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, RedirectResponse, FileResponse, JSONResponse, PlainTextResponse, Response
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException as StarletteHTTPException
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy.orm import Session, joinedload, aliased
from sqlalchemy import select, func, or_, and_, delete, update, case, exists
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from PIL import Image, ImageOps, UnidentifiedImageError
from app.db import get_db, engine, SessionLocal
from app.models import (
    User, Store, Product, ProductImage, Category, Inquiry, Subscription, SubscriptionRequest,
    AuthSession, AuditLog, RateLimitBucket
)
from app.security import (
    hash_password, verify_password, token, digest, csrf_hash, csrf_valid,
    session_csrf, session_csrf_valid, new_anon_csrf, valid_signed_csrf,
    constant_time_equals, DUMMY_PASSWORD_HASH,
)
from app.config import settings
from app.logging_config import configure_logging
from app.localization import (
    format_jalali_date, format_jalali_datetime, format_number, format_toman,
    normalize_digits, parse_localized_int, persian_digits,
)

logger = configure_logging()

app = FastAPI(
    title="Shelf",
    docs_url=None if settings.app_env == "production" else "/docs",
    redoc_url=None,
    openapi_url=None if settings.app_env == "production" else "/openapi.json",
)
BASE = FilePath(__file__).parent
MEDIA = FilePath(settings.media_root)
MEDIA.mkdir(parents=True, exist_ok=True)
Image.MAX_IMAGE_PIXELS = 16_000_000
templates = Jinja2Templates(directory=str(BASE / "templates"))
templates.env.filters.update({
    "fa_digits": persian_digits,
    "fa_number": format_number,
    "toman": format_toman,
    "jalali_date": format_jalali_date,
    "jalali_datetime": format_jalali_datetime,
})
templates.env.globals.update({
    "fa_digits": persian_digits,
    "fa_number": format_number,
    "format_toman": format_toman,
    "format_jalali_date": format_jalali_date,
    "format_jalali_datetime": format_jalali_datetime,
})
app.mount("/static", StaticFiles(directory=str(BASE / "static")), name="static")

CATEGORIES = [
    ("jewelry", "زیورآلات"), ("bags", "کیف و کوله"), ("home-decor", "دکوراسیون خانه"),
    ("gift-sets", "ست هدیه"), ("accessories", "اکسسوری"), ("art", "آثار هنری"),
]
RESERVED = {
    "admin", "api", "catalog", "login", "logout", "signup", "seller", "static", "media",
    "healthz", "health", "privacy", "terms", "robots.txt", "sitemap.xml", "docs", "redoc", "openapi.json",
}
MAX_SEARCH_LENGTH = 120
MAX_PRICE_TOMAN = 1_000_000_000_000_000
MAX_PASSWORD_LENGTH = 256
DB_ID_MAX = 9_223_372_036_854_775_807
CATEGORY_ID_MAX = 2_147_483_647
MAX_REQUEST_BYTES = 12 * 1024 * 1024
ALLOWED_IMAGE_FORMATS = {"JPEG", "PNG", "WEBP"}


class ImageValidationError(ValueError):
    pass


class BodySizeLimitMiddleware:
    """Enforce a hard cap on actual request body bytes, even without Content-Length."""

    def __init__(self, app, max_bytes: int):
        self.app = app
        self.max_bytes = max_bytes

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        received = 0

        async def limited_receive():
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > self.max_bytes:
                    raise HTTPException(413, "درخواست بسیار بزرگ است.")
            return message

        await self.app(scope, limited_receive, send)


# Must be registered before @app.middleware so the security middleware wraps it
# and still adds hardened headers / cache rules to every response.
app.add_middleware(BodySizeLimitMiddleware, max_bytes=MAX_REQUEST_BYTES)


def valid_category_id(value: int) -> bool:
    return 1 <= value <= CATEGORY_ID_MAX

FREE_PRODUCT_LIMIT = 10
PRO_DEFAULT_DURATION_DAYS = 30
MAX_SUBSCRIPTION_DURATION_DAYS = 3650
MAX_SUBSCRIPTION_NOTE_LENGTH = 1000
ADMIN_NOTICES = {
    "plan": "پلن فروشگاه به‌روزرسانی شد.",
    "extended": "اشتراک حرفه‌ای فروشگاه تمدید شد.",
    "request_approved": "درخواست اشتراک تأیید شد و پلن حرفه‌ای فعال یا تمدید شد.",
    "request_rejected": "درخواست اشتراک رد شد؛ پلن فعلی فروشگاه تغییری نکرد.",
    "request_noted": "یادداشت درخواست اشتراک ذخیره شد.",
    "visibility": "وضعیت نمایش فروشگاه تغییر کرد.",
    "user_disabled": "حساب فروشنده غیرفعال شد، نشست‌هایش بسته شد و فروشگاهش از دسترس عمومی خارج شد.",
    "user_enabled": "حساب فروشنده فعال شد. برای نمایش دوباره فروشگاه، وضعیت نمایش را تغییر دهید.",
    "password": "رمز عبور مدیر تغییر کرد و سایر نشست‌های فعال بسته شدند.",
}
SELLER_NOTICES = {
    "settings": "اطلاعات فروشگاه ذخیره شد.",
    "contact": "اطلاعات تماس فروشگاه ذخیره شد.",
    "published": "فروشگاه منتشر شد و در ویترین عمومی نمایش داده می‌شود.",
    "published_limited": "تغییر ذخیره شد، اما نمایش عمومی فروشگاه توسط مدیریت محدود شده است.",
    "unpublished": "فروشگاه از نمایش عمومی خارج شد. همچنان می‌توانید پیش‌نمایش خصوصی را ببینید.",
    "profile": "اطلاعات حساب کاربری به‌روزرسانی شد.",
    "password": "رمز عبور تغییر کرد و سایر نشست‌های فعال بسته شدند.",
    "product_updated": "محصول به‌روزرسانی شد.",
    "product_draft": "محصول به‌عنوان پیش‌نویس ذخیره شد و در ویترین عمومی نمایش داده نمی‌شود.",
    "product_published": "محصول منتشر شد و در صورت انتشار فروشگاه در ویترین عمومی نمایش داده می‌شود.",
    "product_unpublished": "انتشار محصول متوقف شد و از ویترین عمومی خارج شد.",
    "product_archived": "محصول آرشیو شد و از فهرست محصولات فعال خارج شد.",
    "product_restored": "محصول از آرشیو بازگردانده شد و در وضعیت پیش‌نویس قرار گرفت.",
    "image_replaced": "تصویر محصول جایگزین شد.",
    "image_removed": "تصویر محصول حذف شد.",
    "image_reordered": "ترتیب تصاویر محصول به‌روزرسانی شد.",
    "subscription_requested": "درخواست اشتراک ثبت شد و در انتظار بررسی مدیریت است.",
    "subscription_cancelled": "درخواست در انتظار اشتراک لغو شد.",
    "inquiry_updated": "وضعیت درخواست ذخیره شد و یادداشت شما نیز به‌روزرسانی شد.",
}
AUDIT_LABELS = {
    "subscription.changed": "تغییر پلن اشتراک",
    "subscription.requested": "ثبت درخواست اشتراک",
    "subscription.request_cancelled": "لغو درخواست اشتراک",
    "subscription.request_approved": "تأیید درخواست اشتراک",
    "subscription.request_rejected": "رد درخواست اشتراک",
    "subscription.request_noted": "یادداشت درخواست اشتراک",
    "subscription.extended": "تمدید دستی اشتراک",
    "store.visibility_changed": "تغییر نمایش فروشگاه",
    "user.deactivated": "غیرفعال‌سازی کاربر",
    "user.activated": "فعال‌سازی کاربر",
    "admin.password_changed": "تغییر رمز مدیر",
    "seller.password_changed": "تغییر رمز فروشنده",
}
SUBSCRIPTION_REQUEST_STATUS_LABELS = {
    "pending": "در انتظار بررسی",
    "approved": "تأییدشده",
    "rejected": "ردشده",
    "cancelled": "لغوشده",
}
SUBSCRIPTION_REQUEST_STATUS_CLASSES = {
    "pending": "badge-warning",
    "approved": "badge-active",
    "rejected": "badge-disabled",
    "cancelled": "badge-hidden",
}
SUBSCRIPTION_REQUEST_KIND_LABELS = {
    "upgrade": "ارتقا به حرفه‌ای",
    "renewal": "تمدید حرفه‌ای",
}
PHONE_RE = re.compile(r"^[0-9+\-\s()]{3,30}$")
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
HANDLE_RE = re.compile(r"^[a-z0-9._]{2,60}$")
TELEGRAM_RE = re.compile(r"^[a-z0-9_]{2,60}$")
INQUIRY_PHONE_RE = re.compile(r"^\+?[0-9()\-\s]{6,29}$")
INQUIRY_HANDLE_RE = re.compile(r"^[a-z0-9._]{2,30}$")
INQUIRY_NAME_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
INQUIRY_MESSAGE_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
PRODUCT_STATUS_LABELS = {
    "draft": "پیش‌نویس",
    "published": "منتشرشده",
    "unpublished": "منتشرنشده",
    "archived": "آرشیوشده",
}
PRODUCT_STATUS_CLASSES = {
    "draft": "badge-hidden",
    "published": "badge-public",
    "unpublished": "badge-warning",
    "archived": "badge-archived",
}
PRODUCT_CREATE_STATUSES = {"draft", "published"}
PRODUCT_SORTS = {"newest", "price_asc", "price_desc"}
PRODUCT_PAGE_SIZE = 12


def product_order_by(sort: str):
    if sort == "price_asc":
        return (Product.price_toman.asc(), Product.id.desc())
    if sort == "price_desc":
        return (Product.price_toman.desc(), Product.id.desc())
    return (Product.created_at.desc(), Product.id.desc())


def pagination_items(current: int, total: int, siblings: int = 1) -> list[int | None]:
    """Return a compact page list with first/last and ``None`` ellipsis gaps."""
    total = max(1, total)
    current = max(1, min(current, total))
    siblings = max(1, siblings)
    if total <= 7:
        return list(range(1, total + 1))
    pages = {1, total}
    pages.update(range(current - siblings, current + siblings + 1))
    if current <= 3:
        pages.update(range(1, 5))
    if current >= total - 2:
        pages.update(range(total - 3, total + 1))
    pages = {n for n in pages if 1 <= n <= total}
    ordered = sorted(pages)
    for left, right in zip(ordered, ordered[1:]):
        if right - left == 2:
            pages.add(left + 1)
    ordered = sorted(pages)
    result: list[int | None] = []
    previous = None
    for n in ordered:
        if previous is not None and n - previous > 1:
            result.append(None)
        result.append(n)
        previous = n
    return result


templates.env.globals["pagination_items"] = pagination_items


def public_store_filters():
    return (
        Store.is_public == True, Store.is_published == True,
        Store.onboarding_completed_at.is_not(None), User.is_active == True,
    )


def public_product_filters():
    return (Product.is_active == True, Product.status == "published")


def normalize_contact(phone: str, email: str, instagram: str, telegram: str, website: str):
    phone_value = normalize_digits(phone).strip()
    if phone_value:
        if not PHONE_RE.fullmatch(phone_value) or sum(ch.isdigit() for ch in phone_value) < 3:
            raise ValueError("شماره تماس واردشده معتبر نیست.")
    email_value = email.strip().lower()
    if email_value and (len(email_value) > 254 or not EMAIL_RE.fullmatch(email_value)):
        raise ValueError("ایمیل واردشده معتبر نیست.")
    instagram_value = instagram.strip().removeprefix("@").lower()
    if instagram_value and not HANDLE_RE.fullmatch(instagram_value):
        raise ValueError("شناسه اینستاگرام معتبر نیست.")
    telegram_value = telegram.strip().removeprefix("@").lower()
    if telegram_value and not TELEGRAM_RE.fullmatch(telegram_value):
        raise ValueError("شناسه تلگرام معتبر نیست.")
    website_value = website.strip()
    if website_value:
        if (
            len(website_value) > 255 or "\\" in website_value
            or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in website_value)
            or any(ch in website_value for ch in "\"'<>")
        ):
            raise ValueError("نشانی وب‌سایت معتبر نیست.")
        if "://" not in website_value:
            website_value = "https://" + website_value
        if len(website_value) > 255:
            raise ValueError("نشانی وب‌سایت معتبر نیست.")
        try:
            parsed = urlsplit(website_value)
            port = parsed.port
        except ValueError:
            raise ValueError("نشانی وب‌سایت معتبر نیست.")
        if (
            parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname
            or parsed.username is not None or parsed.password is not None
            or (port is not None and not 1 <= port <= 65535)
        ):
            raise ValueError("نشانی وب‌سایت معتبر نیست.")
    return (
        phone_value or None,
        email_value or None,
        instagram_value or None,
        telegram_value or None,
        website_value or None,
    )


def normalize_inquiry_phone(raw: str) -> str | None:
    raw_value = normalize_digits(raw).strip()
    if len(raw) > 200 or any(ord(ch) < 32 or ord(ch) == 127 for ch in raw_value):
        raise ValueError("شماره تماس واردشده معتبر نیست.")
    value = re.sub(r"\s+", " ", raw_value)
    if not value:
        return None
    if (
        len(value) > 20 or not INQUIRY_PHONE_RE.fullmatch(value)
        or value.count("+") > 1 or ("+" in value and not value.startswith("+"))
        or not value[-1].isdigit()
        or not (value[0].isdigit() or value[0] == "(" or value.startswith("+"))
    ):
        raise ValueError("شماره تماس واردشده معتبر نیست.")
    depth = 0
    for ch in value:
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth < 0:
                raise ValueError("شماره تماس واردشده معتبر نیست.")
    digits = sum(ch in "0123456789" for ch in value)
    if depth != 0 or not 7 <= digits <= 15:
        raise ValueError("شماره تماس واردشده معتبر نیست.")
    return value


def normalize_inquiry_email(raw: str) -> str | None:
    value = raw.strip().lower()
    if not value:
        return None
    if (
        len(value) > 254 or any(ord(ch) < 33 or ord(ch) == 127 for ch in value)
        or not EMAIL_RE.fullmatch(value)
    ):
        raise ValueError("ایمیل واردشده معتبر نیست.")
    local, _, domain = value.partition("@")
    if (
        local.startswith(".") or local.endswith(".") or ".." in local
        or domain.startswith(".") or domain.endswith(".") or ".." in domain
        or any(label.startswith("-") or label.endswith("-") for label in domain.split("."))
    ):
        raise ValueError("ایمیل واردشده معتبر نیست.")
    return value


def normalize_inquiry_instagram(raw: str) -> str | None:
    value = normalize_digits(raw).strip()
    if not value:
        return None
    if len(value) > 61:
        raise ValueError("شناسه اینستاگرام واردشده معتبر نیست.")
    if value.startswith("@"):
        value = value[1:]
    value = value.lower()
    if (
        not INQUIRY_HANDLE_RE.fullmatch(value)
        or value.startswith(".") or value.endswith(".") or ".." in value
    ):
        raise ValueError("شناسه اینستاگرام واردشده معتبر نیست.")
    return value


def validate_inquiry(
    name: str, instagram: str, phone: str, email: str, message: str,
) -> tuple[str, str | None, str | None, str | None, str]:
    name_value = name.strip()
    if (
        len(name) > 120 or not 2 <= len(name_value) <= 120
        or INQUIRY_NAME_CONTROL_RE.search(name_value)
    ):
        raise ValueError("نام شما باید بین ۲ تا ۱۲۰ کاراکتر باشد.")
    message_value = message.replace("\r\n", "\n").replace("\r", "\n").strip()
    if (
        len(message) > 2000 or not 1 <= len(message_value) <= 2000
        or INQUIRY_MESSAGE_CONTROL_RE.search(message_value)
    ):
        raise ValueError("پیام شما باید بین ۱ تا ۲۰۰۰ کاراکتر باشد.")
    phone_value = normalize_inquiry_phone(phone)
    email_value = normalize_inquiry_email(email)
    instagram_value = normalize_inquiry_instagram(instagram)
    if not (phone_value or email_value or instagram_value):
        raise ValueError(
            "برای دریافت پاسخ، حداقل یکی از راه‌های تماس (اینستاگرام، شماره تماس یا ایمیل) را وارد کنید."
        )
    return name_value, instagram_value, phone_value, email_value, message_value


def admin_next(raw: str, fallback: str = "/admin") -> str:
    path = (raw or "").strip()
    if len(path) > 80:
        return fallback
    allowed = {"/admin", "/admin/stores", "/admin/users", "/admin/audit", "/admin/account", "/admin/subscriptions"}
    if (
        path in allowed
        or re.fullmatch(r"/admin/stores/[1-9]\d{0,18}", path)
        or re.fullmatch(r"/admin/subscriptions/requests/[1-9]\d{0,18}", path)
    ):
        return path
    return fallback


def as_utc(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def subscription_is_pro(sub: Subscription | None, now: datetime | None = None) -> bool:
    if not sub or sub.status != "active" or sub.plan != "pro":
        return False
    if sub.ends_at is None:
        return True
    return as_utc(sub.ends_at) > (now or datetime.now(timezone.utc))


def effective_plan(sub: Subscription | None, now: datetime | None = None) -> str:
    return "pro" if subscription_is_pro(sub, now) else "free"


def active_product_count(db: Session, store_id: int) -> int:
    return db.scalar(
        select(func.count(Product.id)).where(
            Product.store_id == store_id, Product.is_active == True, Product.status != "archived"
        )
    ) or 0


def remaining_subscription_days(sub: Subscription | None, now: datetime | None = None) -> int | None:
    now = now or datetime.now(timezone.utc)
    if sub is None or sub.ends_at is None or not subscription_is_pro(sub, now):
        return None
    seconds = (as_utc(sub.ends_at) - now).total_seconds()
    return max(0, math.ceil(seconds / 86400))


def normalize_subscription_note(value: str) -> str | None:
    note = (value or "").strip()
    if len(note) > MAX_SUBSCRIPTION_NOTE_LENGTH:
        raise ValueError("یادداشت مدیریت حداکثر ۱۰۰۰ کاراکتر است.")
    return note or None


def ends_at_input(sub: Subscription | None, now: datetime) -> str:
    fallback = (now + timedelta(days=30)).strftime("%Y-%m-%dT%H:%M")
    if sub and subscription_is_pro(sub, now) and sub.ends_at:
        return as_utc(sub.ends_at).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M")
    return fallback


@app.on_event("startup")
def seed_categories():
    with Session(engine) as db:
        for slug, name in CATEGORIES:
            if not db.scalar(select(Category).where(Category.slug == slug)):
                db.add(Category(slug=slug, name_fa=name))
        db.commit()


def client_ip(request: Request) -> str:
    raw = (request.client.host if request.client else "").strip()
    # Reject IPv6 scope IDs (which can contain arbitrary attacker-controlled text)
    # and any non-IP peer value before using the address in keys or logs.
    if not raw or len(raw) > 64 or "%" in raw:
        return "unknown"
    try:
        return str(ipaddress.ip_address(raw))
    except ValueError:
        return "unknown"


def canonical_origin(raw: str) -> str | None:
    raw = raw.strip()
    if (
        not raw or len(raw) > 512 or "\\" in raw
        or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in raw)
    ):
        return None
    try:
        parsed = urlsplit(raw)
        scheme = parsed.scheme.lower()
        if (
            scheme not in {"http", "https"} or not parsed.hostname
            or parsed.username is not None or parsed.password is not None
        ):
            return None
        port = parsed.port
    except ValueError:
        return None
    default_port = 443 if scheme == "https" else 80
    host = parsed.hostname.lower()
    if ":" in host:
        host = f"[{host}]"
    netloc = host if port in (None, default_port) else f"{host}:{port}"
    return f"{scheme}://{netloc}"


def allowed_origins() -> set[str]:
    origin = canonical_origin(settings.public_base_url)
    return {origin} if origin else set()


def origin_valid(request: Request) -> bool:
    source = request.headers.get("origin") or request.headers.get("referer")
    if not source:
        return False
    origin = canonical_origin(source)
    return origin is not None and origin in allowed_origins()


def enforce_rate_limit(db: Session, request: Request, scope: str, limit: int, window_seconds: int, identity: str = ""):
    now_dt = datetime.now(timezone.utc)
    window = int(now_dt.timestamp()) // window_seconds
    window_start = datetime.fromtimestamp(window * window_seconds, tz=timezone.utc)
    key = f"{scope}:{client_ip(request)}"
    if identity:
        key += ":" + digest(identity)[:32]
    stmt = pg_insert(RateLimitBucket).values(
        key=key, window_start=window_start, count=1, updated_at=now_dt
    )
    stmt = stmt.on_conflict_do_update(
        index_elements=[RateLimitBucket.key, RateLimitBucket.window_start],
        set_={"count": RateLimitBucket.count + 1, "updated_at": now_dt},
    ).returning(RateLimitBucket.count)
    count = db.execute(stmt).scalar_one()
    if count == 1:
        db.execute(delete(RateLimitBucket).where(RateLimitBucket.window_start < now_dt - timedelta(days=1)))
    db.commit()
    if count > limit:
        raise HTTPException(
            429,
            "تعداد درخواست‌ها بیش از حد مجاز است. لطفاً کمی بعد دوباره تلاش کنید.",
            headers={"Retry-After": str(window_seconds)},
        )


@app.middleware("http")
async def security_and_session(request: Request, call_next):
    start = time.perf_counter()
    request_id = request.headers.get("x-request-id", "")
    if len(request_id) > 64 or not re.fullmatch(r"[A-Za-z0-9._-]{1,64}", request_id):
        request_id = secrets.token_hex(12)
    request.state.request_id = request_id
    request.state.user = None
    request.state.auth_session = None
    request.state.csrf = ""
    request.state.anon_csrf = ""
    request.state.session_rotated = False
    clear_session_cookie = False
    new_anon = False
    raw_anon = ""

    content_length = request.headers.get("content-length", "")
    too_large = False
    if content_length:
        if len(content_length) > 18:
            too_large = True
        else:
            try:
                too_large = int(content_length) > MAX_REQUEST_BYTES
            except ValueError:
                too_large = False

    if too_large:
        response = render_error_page(request, 413)
    else:
        raw = request.cookies.get("shelf_session", "")
        if raw:
            if len(raw) > 128:
                clear_session_cookie = True
            else:
                with Session(engine) as db:
                    s = db.scalar(select(AuthSession).where(AuthSession.token_hash == digest(raw)))
                    now = datetime.now(timezone.utc)
                    if (
                        s is not None
                        and s.revoked_at is None
                        and as_utc(s.expires_at) > now
                        and as_utc(s.last_seen_at) > now - timedelta(minutes=30)
                    ):
                        u = db.get(User, s.user_id)
                        if u and u.is_active:
                            request.state.user = u
                            request.state.auth_session = s
                            request.state.csrf = session_csrf(s.token_hash)
                            if (now - as_utc(s.last_seen_at)).total_seconds() > 60:
                                s.last_seen_at = now
                                db.commit()
                                db.refresh(s)
                                db.refresh(u)
                        else:
                            clear_session_cookie = True
                    else:
                        clear_session_cookie = True

        raw_anon = request.cookies.get("shelf_anon_csrf", "")
        if not valid_signed_csrf(raw_anon):
            raw_anon = new_anon_csrf()
            new_anon = True
        request.state.anon_csrf = raw_anon

        try:
            response = await call_next(request)
        except Exception:
            logger.exception(
                "request_failed",
                extra={"request_id": request_id, "method": request.method, "path": request.url.path, "client_ip": client_ip(request)},
            )
            response = render_error_page(request, 500)

    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
    response.headers["Cross-Origin-Resource-Policy"] = "same-origin"
    response.headers["Cross-Origin-Opener-Policy"] = "same-origin"
    response.headers["X-Permitted-Cross-Domain-Policies"] = "none"
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; "
        "object-src 'none'; base-uri 'self'; form-action 'self'; frame-ancestors 'none'"
    )
    if settings.cookie_secure:
        response.headers["Strict-Transport-Security"] = "max-age=31536000"
    response.headers["X-Request-ID"] = request_id
    path = request.url.path
    private_path = path.startswith(("/admin", "/seller")) or path in {"/login", "/signup", "/logout"}
    if private_path:
        response.headers.setdefault("X-Robots-Tag", "noindex, nofollow")
    content_type = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if "cache-control" not in response.headers and (
        private_path or request.state.user is not None or content_type == "text/html"
    ):
        response.headers["Cache-Control"] = "no-store"
    if clear_session_cookie and not request.state.session_rotated:
        response.delete_cookie(
            "shelf_session", path="/", secure=settings.cookie_secure, httponly=True, samesite="lax"
        )
    if new_anon:
        response.set_cookie(
            "shelf_anon_csrf", raw_anon, httponly=True, secure=settings.cookie_secure,
            samesite="lax", max_age=3600, path="/"
        )
    logger.info(
        "http_request",
        extra={
            "request_id": request_id,
            "method": request.method,
            "path": request.url.path,
            "status": response.status_code,
            "duration_ms": round((time.perf_counter() - start) * 1000, 2),
            "client_ip": client_ip(request),
        },
    )
    return response


DEFAULT_SEO_TITLE = "شلف | کاتالوگ فروشگاهی"
DEFAULT_SEO_DESCRIPTION = "شلف؛ ویترین آنلاین ساده و حرفه‌ای برای نمایش محصولات و دریافت درخواست مشتری."
DEFAULT_OG_IMAGE_PATH = "/static/og-default.png"
DEFAULT_OG_IMAGE_ALT = "شلف؛ ویترین آنلاین محصولات"


def absolute_url(path: str = "/") -> str:
    base = settings.public_base_url.rstrip("/")
    if not path:
        path = "/"
    if not path.startswith("/"):
        path = "/" + path
    return base + path


def clean_meta_text(value: str | None, fallback: str = "", limit: int = 160) -> str:
    text = re.sub(r"[\x00-\x1f\x7f]+", " ", value or "")
    text = re.sub(r"\s+", " ", text).strip()
    if not text:
        text = re.sub(r"[\x00-\x1f\x7f]+", " ", fallback or "")
        text = re.sub(r"\s+", " ", text).strip()
    if len(text) > limit:
        cut = text[: max(1, limit - 1)].rstrip()
        boundary = cut.rfind(" ")
        if boundary >= max(1, limit - 48):
            cut = cut[:boundary]
        text = cut.rstrip(" ،,.;؛:—-") + "…"
    return text


def page_seo(
    *, title: str, description: str, path: str | None = None,
    robots: str = "index, follow", og_type: str = "website",
    image_path: str | None = None, image_alt: str | None = None,
    prev_path: str | None = None, next_path: str | None = None,
) -> dict:
    title = clean_meta_text(title, DEFAULT_SEO_TITLE, 180)
    return {
        "title": title,
        "description": clean_meta_text(description, DEFAULT_SEO_DESCRIPTION),
        "robots": robots,
        "canonical": absolute_url(path) if path is not None else None,
        "og_type": og_type,
        "og_title": title,
        "og_image": absolute_url(image_path or DEFAULT_OG_IMAGE_PATH),
        "og_image_alt": clean_meta_text(image_alt or title, title, 120),
        "prev_url": absolute_url(prev_path) if prev_path else None,
        "next_url": absolute_url(next_path) if next_path else None,
    }


def default_seo(request: Request) -> dict:
    path = request.url.path
    private = path.startswith(("/admin", "/seller")) or path in {"/login", "/signup", "/logout"}
    return page_seo(
        title=DEFAULT_SEO_TITLE,
        description=DEFAULT_SEO_DESCRIPTION,
        path=None,
        robots="noindex, nofollow" if private else "index, follow",
    )


LOGIN_SEO = page_seo(
    title="ورود به حساب | شلف",
    description="ورود فروشندگان و مدیران به شلف برای مدیریت ویترین، محصولات و درخواست‌های مشتری.",
    path=None, robots="noindex, nofollow",
)
SIGNUP_SEO = page_seo(
    title="ساخت فروشگاه | شلف",
    description="ساخت فروشگاه آنلاین رایگان در شلف؛ در چند دقیقه ویترین محصولات خود را بسازید و درخواست مشتری دریافت کنید.",
    path=None, robots="noindex, nofollow",
)


def store_og_image(store: Store) -> tuple[str | None, str | None]:
    if store.cover_key:
        return f"/media/{store.cover_key}", f"تصویر فروشگاه {store.name}"
    if store.logo_key:
        return f"/media/{store.logo_key}", f"لوگوی فروشگاه {store.name}"
    return None, None


def product_og_image(product: Product, store: Store) -> tuple[str | None, str | None]:
    if product.images:
        return f"/media/{product.images[0].storage_key}", product.title
    return store_og_image(store)


def ctx(request, **kw):
    seo = kw.pop("seo", None) or default_seo(request)
    return {
        "request": request,
        "user": getattr(request.state, "user", None),
        "csrf": getattr(request.state, "csrf", ""),
        "anon_csrf": getattr(request.state, "anon_csrf", ""),
        "public_base_url": settings.public_base_url.rstrip("/"),
        "seo": seo,
        "product_status_labels": PRODUCT_STATUS_LABELS,
        "product_status_classes": PRODUCT_STATUS_CLASSES,
        "subscription_request_status_labels": SUBSCRIPTION_REQUEST_STATUS_LABELS,
        "subscription_request_status_classes": SUBSCRIPTION_REQUEST_STATUS_CLASSES,
        "subscription_request_kind_labels": SUBSCRIPTION_REQUEST_KIND_LABELS,
        "free_product_limit": FREE_PRODUCT_LIMIT,
        **kw,
    }


def require_user(request: Request):
    if not request.state.user:
        raise HTTPException(303, headers={"Location": "/login"})
    return request.state.user


def require_admin(request: Request):
    u = require_user(request)
    if u.role != "admin":
        raise HTTPException(404)
    return u


def require_onboarded_seller(
    request: Request, user: User = Depends(require_user), db: Session = Depends(get_db),
):
    if user.role != "seller":
        raise HTTPException(404)
    row = db.execute(
        select(Store.onboarding_completed_at).where(Store.owner_user_id == user.id)
    ).first()
    if row is None:
        raise HTTPException(404)
    if row[0] is None:
        raise HTTPException(303, headers={"Location": "/seller/onboarding"})
    return user


def check_csrf(request: Request, value: str):
    s = request.state.auth_session
    if not s or len(value) != 64 or not session_csrf_valid(value, s.token_hash) or not origin_valid(request):
        raise HTTPException(403, "درخواست نامعتبر است.")


def check_anon_csrf(request: Request, value: str):
    cookie = request.cookies.get("shelf_anon_csrf", "")
    if (
        not value or len(value) > 256
        or not cookie or len(cookie) > 256
        or not constant_time_equals(cookie, value)
        or not valid_signed_csrf(value)
        or not origin_valid(request)
    ):
        raise HTTPException(403, "درخواست نامعتبر است.")


def new_session(db, user):
    raw = token()
    token_hash = digest(raw)
    csrf = session_csrf(token_hash)
    now = datetime.now(timezone.utc)
    db.add(AuthSession(
        user_id=user.id, token_hash=token_hash, csrf_hash=csrf_hash(csrf),
        created_at=now, last_seen_at=now, expires_at=now + timedelta(hours=12),
    ))
    return raw


def slugify(v):
    v = v.strip().lower()
    v = re.sub(r"[^a-z0-9-]+", "-", v)
    return re.sub(r"-+", "-", v).strip("-")


def unique_store_slug(db: Session, store_name: str) -> str:
    base = slugify(store_name)[:63].strip("-")
    if not base:
        base = "store"
    elif len(base) < 3:
        base = f"{base}-store"
    slug = base
    suffix_num = 2
    while slug in RESERVED or db.scalar(select(Store.id).where(Store.slug == slug)):
        suffix = f"-{suffix_num}"
        slug = f"{base[:63 - len(suffix)].rstrip('-')}{suffix}"
        suffix_num += 1
        if suffix_num > 10_000:
            raise HTTPException(409, "امکان ساخت نشانی یکتا برای فروشگاه وجود ندارد.")
    return slug


def lock_active_seller(db: Session, user: User):
    if db.scalar(
        select(User.id).where(User.id == user.id, User.is_active == True).with_for_update()
    ) is None:
        raise HTTPException(404)


def active_subscription(db, store, commit=True):
    db.scalar(select(Store.id).where(Store.id == store.id).with_for_update())
    now = datetime.now(timezone.utc)
    sub = db.scalar(
        select(Subscription).where(Subscription.store_id == store.id, Subscription.status == "active")
        .order_by(Subscription.id.desc()).with_for_update()
    )
    if sub and sub.plan == "pro" and sub.ends_at and as_utc(sub.ends_at) <= now:
        sub.status = "expired"
        db.flush()
        sub = Subscription(
            store_id=store.id, plan="free", status="active", starts_at=now,
            product_limit=FREE_PRODUCT_LIMIT,
        )
        db.add(sub)
        db.flush()
        db.add(AuditLog(
            actor_user_id=None, action="subscription.changed",
            entity_type="store", entity_id=str(store.id),
        ))
    elif not sub:
        sub = Subscription(
            store_id=store.id, plan="free", status="active", starts_at=now,
            product_limit=FREE_PRODUCT_LIMIT,
        )
        db.add(sub)
        db.flush()
    if commit:
        db.commit()
    return sub


def apply_pro_subscription(db, store, *, duration_days=None, ends_at=None, now=None):
    """Activate or extend Pro under the store lock; never shorten an active Pro period."""
    db.scalar(select(Store.id).where(Store.id == store.id).with_for_update())
    now = now or datetime.now(timezone.utc)
    current = db.scalar(
        select(Subscription).where(
            Subscription.store_id == store.id, Subscription.status == "active"
        ).order_by(Subscription.id.desc()).with_for_update()
    )
    expired_active = bool(
        current is not None and current.plan == "pro" and current.ends_at is not None
        and as_utc(current.ends_at) <= now
    )
    effective_current = None if expired_active else current

    if effective_current is not None and subscription_is_pro(effective_current, now):
        old_end = as_utc(effective_current.ends_at) if effective_current.ends_at is not None else None
        if old_end is None:
            new_end = None
        elif duration_days is not None:
            if not 1 <= duration_days <= MAX_SUBSCRIPTION_DURATION_DAYS:
                raise ValueError("مدت اشتراک معتبر نیست.")
            try:
                new_end = old_end + timedelta(days=duration_days)
            except OverflowError:
                raise ValueError("تاریخ پایان اشتراک معتبر نیست.")
        elif ends_at is not None:
            if ends_at < old_end:
                raise ValueError("تاریخ پایان جدید نمی‌تواند زودتر از پایان اشتراک فعال باشد.")
            new_end = ends_at
        else:
            raise ValueError("مدت یا تاریخ پایان اشتراک مشخص نشده است.")
    else:
        if duration_days is not None:
            if not 1 <= duration_days <= MAX_SUBSCRIPTION_DURATION_DAYS:
                raise ValueError("مدت اشتراک معتبر نیست.")
            new_end = now + timedelta(days=duration_days)
        elif ends_at is not None:
            if ends_at <= now:
                raise ValueError("تاریخ پایان اشتراک باید در آینده باشد.")
            new_end = ends_at
        else:
            raise ValueError("مدت یا تاریخ پایان اشتراک مشخص نشده است.")

    if current is not None:
        current.status = "expired"
        db.flush()
    new_sub = Subscription(
        store_id=store.id, plan="pro", status="active", starts_at=now,
        ends_at=new_end, product_limit=None,
    )
    db.add(new_sub)
    db.flush()
    return new_sub


def apply_free_subscription(db, store, now=None):
    """Switch a store back to the Free plan under the store lock."""
    db.scalar(select(Store.id).where(Store.id == store.id).with_for_update())
    now = now or datetime.now(timezone.utc)
    current = db.scalar(
        select(Subscription).where(
            Subscription.store_id == store.id, Subscription.status == "active"
        ).order_by(Subscription.id.desc()).with_for_update()
    )
    if current is not None:
        current.status = "expired"
        db.flush()
    new_sub = Subscription(
        store_id=store.id, plan="free", status="active", starts_at=now,
        ends_at=None, product_limit=FREE_PRODUCT_LIMIT,
    )
    db.add(new_sub)
    db.flush()
    return new_sub


def pro_store_id_subquery(now: datetime):
    return select(Subscription.store_id).where(
        Subscription.status == "active", Subscription.plan == "pro",
        or_(Subscription.ends_at.is_(None), Subscription.ends_at > now),
    )


def expired_pro_store_id_subquery(now: datetime):
    newer = aliased(Subscription)
    return select(Subscription.store_id).where(
        Subscription.plan == "pro",
        Subscription.ends_at.is_not(None),
        Subscription.ends_at <= now,
        ~exists(
            select(newer.id).where(
                newer.store_id == Subscription.store_id,
                newer.plan == "pro",
                newer.id > Subscription.id,
            )
        ),
    )


def count_expired_pro_stores(db: Session, now: datetime) -> int:
    return db.scalar(
        select(func.count(func.distinct(Store.id))).where(
            Store.id.in_(expired_pro_store_id_subquery(now)),
            Store.id.not_in(pro_store_id_subquery(now)),
        )
    ) or 0


def parse_duration_days(raw: str) -> int | None:
    value = (raw or "").strip()
    if not value:
        return None
    if len(value) > 64:
        raise ValueError("مدت اشتراک معتبر نیست.")
    try:
        days = parse_localized_int(value, max_digits=64)
    except ValueError:
        raise ValueError("مدت اشتراک معتبر نیست.")
    if not 1 <= days <= MAX_SUBSCRIPTION_DURATION_DAYS:
        raise ValueError("مدت اشتراک معتبر نیست.")
    return days


def parse_price_toman(raw: object) -> int:
    try:
        price = parse_localized_int(raw, max_digits=64)
    except ValueError:
        raise ValueError("اطلاعات محصول یا تعداد تصاویر معتبر نیست.")
    if price <= 0 or price > MAX_PRICE_TOMAN:
        raise ValueError("اطلاعات محصول یا تعداد تصاویر معتبر نیست.")
    return price


def parse_optional_price(raw: str) -> int | None:
    value = (raw or "").strip()
    if not value:
        return None
    try:
        price = parse_localized_int(value, max_digits=64)
    except ValueError:
        raise HTTPException(422, "درخواست نامعتبر است.")
    return max(0, min(price, MAX_PRICE_TOMAN))


def parse_subscription_end(raw: str, now: datetime) -> datetime:
    value = normalize_digits(raw).strip()
    if not value or len(value) > 64:
        raise ValueError("تاریخ پایان نامعتبر است.")
    try:
        end = datetime.fromisoformat(value)
        end = end.replace(tzinfo=timezone.utc) if end.tzinfo is None else end.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        raise ValueError("تاریخ پایان نامعتبر است.")
    if end <= now:
        raise ValueError("تاریخ پایان اشتراک باید در آینده باشد.")
    return end


def parse_plan_change(plan: str, ends_at: str, duration_days: str, now: datetime) -> dict:
    if plan not in {"free", "pro"}:
        raise ValueError("پلن نامعتبر است.")
    if plan == "free":
        return {"plan": "free", "duration_days": None, "ends_at": None}
    days = parse_duration_days(duration_days)
    if days is not None:
        return {"plan": "pro", "duration_days": days, "ends_at": None}
    return {"plan": "pro", "duration_days": None, "ends_at": parse_subscription_end(ends_at, now)}


def preview_subscription_change(db: Session, store_id: int, change: dict, now: datetime) -> dict:
    current = db.scalar(
        select(Subscription).where(
            Subscription.store_id == store_id, Subscription.status == "active"
        ).order_by(Subscription.id.desc())
    )
    current_is_pro = subscription_is_pro(current, now)
    old_end = None
    if current_is_pro and current is not None and current.ends_at is not None:
        old_end = as_utc(current.ends_at)
    if change["plan"] == "free":
        return {
            "plan": "free", "current_is_pro": current_is_pro,
            "old_end": old_end, "new_end": None, "unlimited": False,
            "duration_days": None,
        }
    if current_is_pro:
        if change["duration_days"] is not None and not 1 <= change["duration_days"] <= MAX_SUBSCRIPTION_DURATION_DAYS:
            raise ValueError("مدت اشتراک معتبر نیست.")
        if old_end is None:
            new_end = None
        elif change["duration_days"] is not None:
            try:
                new_end = old_end + timedelta(days=change["duration_days"])
            except OverflowError:
                raise ValueError("تاریخ پایان اشتراک معتبر نیست.")
        else:
            requested = change["ends_at"]
            if requested is None:
                raise ValueError("تاریخ پایان اشتراک مشخص نشده است.")
            if requested < old_end:
                raise ValueError("تاریخ پایان جدید نمی‌تواند زودتر از پایان اشتراک فعال باشد.")
            new_end = requested
        base_note = "تمدید از تاریخ پایان اشتراک فعال"
    else:
        if change["duration_days"] is not None:
            new_end = now + timedelta(days=change["duration_days"])
        else:
            requested = change["ends_at"]
            if requested is None or requested <= now:
                raise ValueError("تاریخ پایان اشتراک باید در آینده باشد.")
            new_end = requested
        base_note = "شروع دوره جدید از زمان فعال‌سازی"
    return {
        "plan": "pro", "current_is_pro": current_is_pro,
        "old_end": old_end, "new_end": new_end, "unlimited": new_end is None,
        "duration_days": change["duration_days"], "base_note": base_note,
    }


def owner_store(db, user):
    store = db.scalar(select(Store).where(Store.owner_user_id == user.id))
    if not store:
        raise HTTPException(404)
    return store


def lock_owned_store(db, user):
    store = owner_store(db, user)
    db.scalar(select(Store.id).where(Store.id == store.id).with_for_update())
    return store.id


def save_image(upload: UploadFile):
    raw = upload.file.read(2 * 1024 * 1024 + 1)
    if not raw or len(raw) > 2 * 1024 * 1024:
        raise ImageValidationError("تصویر باید حداکثر ۲ مگابایت باشد.")
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(raw)) as probe:
                if (probe.format or "").upper() not in ALLOWED_IMAGE_FORMATS:
                    raise ImageValidationError("نوع فایل تصویر مجاز نیست.")
                probe.verify()
            with Image.open(io.BytesIO(raw)) as source:
                if (source.format or "").upper() not in ALLOWED_IMAGE_FORMATS:
                    raise ImageValidationError("نوع فایل تصویر مجاز نیست.")
                if source.width > 4000 or source.height > 4000 or source.width * source.height > 16_000_000:
                    raise ImageValidationError("ابعاد تصویر بیش از حد مجاز است.")
                transposed = ImageOps.exif_transpose(source)
                if transposed is None:
                    raise ImageValidationError("فایل تصویر معتبر نیست.")
                converted = None
                try:
                    transposed.load()
                    if transposed.width > 4000 or transposed.height > 4000 or transposed.width * transposed.height > 16_000_000:
                        raise ImageValidationError("ابعاد تصویر بیش از حد مجاز است.")
                    converted = transposed.convert("RGB")
                    converted.thumbnail((1800, 1800))
                    out = io.BytesIO()
                    converted.save(out, format="WEBP", quality=84, method=5)
                    data = out.getvalue()
                finally:
                    if converted is not None:
                        converted.close()
                    if transposed is not source:
                        transposed.close()
        if len(data) > 2 * 1024 * 1024:
            raise ImageValidationError("حجم تصویر پردازش‌شده بیش از حد مجاز است.")
    except ImageValidationError:
        raise
    except Exception:
        raise ImageValidationError("فایل تصویر معتبر نیست.")
    for _ in range(3):
        key = secrets.token_hex(24) + ".webp"
        path = MEDIA / key
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            continue
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
        except Exception:
            path.unlink(missing_ok=True)
            raise
        return key, len(data)
    raise OSError("امکان ذخیره فایل تصویر وجود ندارد.")


def page(request, name, *, status_code: int = 200, **kw):
    return templates.TemplateResponse(request, name, ctx(request, **kw), status_code=status_code)


ERROR_PAGE_CONTENT = {
    400: (
        "درخواست نامعتبر است",
        "اطلاعات ارسال‌شده کامل یا درست نیست. لطفاً آن‌ها را بررسی کنید و دوباره تلاش کنید.",
    ),
    401: (
        "ورود لازم است",
        "برای مشاهده این صفحه ابتدا وارد حساب خود شوید.",
    ),
    403: (
        "دسترسی ممکن نیست",
        "شما اجازه دسترسی به این صفحه را ندارید یا درخواست شما نامعتبر است. "
        "اگر از یک لینک قدیمی استفاده می‌کنید، از منوی بالا به صفحه اصلی برگردید.",
    ),
    404: (
        "صفحه پیدا نشد",
        "این صفحه پیدا نشد. ممکن است نشانی آن تغییر کرده باشد، صفحه حذف شده "
        "باشد یا در دسترس عمومی نباشد.",
    ),
    405: (
        "روش درخواست پشتیبانی نمی‌شود",
        "این عمل با این نشانی امکان‌پذیر نیست. لطفاً از لینک‌های همین صفحه استفاده کنید.",
    ),
    409: (
        "تداخل در درخواست",
        "این عمل در وضعیت فعلی امکان‌پذیر نیست. لطفاً صفحه را تازه کنید و دوباره تلاش کنید.",
    ),
    413: (
        "درخواست بسیار بزرگ است",
        "درخواست بسیار بزرگ است و حجم اطلاعات ارسالی از حد مجاز بیشتر است. "
        "لطفاً فایل کوچک‌تری انتخاب کنید یا متن کوتاه‌تری ارسال کنید.",
    ),
    422: (
        "درخواست نامعتبر است",
        "درخواست نامعتبر است. لطفاً نشانی یا اطلاعات واردشده را بررسی کنید و دوباره تلاش کنید.",
    ),
    429: (
        "تعداد درخواست‌ها بیش از حد مجاز است",
        "تعداد درخواست‌ها بیش از حد مجاز است. لطفاً کمی بعد دوباره تلاش کنید.",
    ),
    500: (
        "مشکلی در سرور پیش آمد",
        "خطای داخلی سرور رخ داد. لطفاً کمی بعد دوباره تلاش کنید؛ "
        "اگر مشکل ادامه داشت، با پشتیبانی تماس بگیرید.",
    ),
    503: (
        "سرویس در دسترس نیست",
        "سرویس در حال حاضر در دسترس نیست. لطفاً کمی بعد دوباره تلاش کنید.",
    ),
}
ERROR_PAGE_DEFAULT = (
    "مشکلی پیش آمد",
    "مشکلی پیش آمد. لطفاً کمی بعد دوباره تلاش کنید.",
)
ERROR_DETAIL_STATUSES = {400, 409, 429}
ERROR_JSON_PATHS = {"/openapi.json", "/robots.txt", "/sitemap.xml", "/favicon.ico", "/health", "/healthz", "/docs", "/redoc"}
ERROR_JSON_PREFIXES = ("/static/", "/media/")
ERROR_FILE_SUFFIXES = (".json", ".xml", ".txt", ".css", ".js", ".png", ".jpg", ".jpeg", ".svg", ".ico", ".webp")


def _safe_error_detail(detail) -> str | None:
    if not isinstance(detail, str):
        return None
    text = re.sub(r"[\x00-\x1f\x7f]+", " ", detail).strip()
    if not text or len(text) > 300:
        return None
    if not re.search(r"[\u0600-\u06FF]", text):
        return None
    return text


def _error_wants_html(request: Request) -> bool:
    path = request.url.path
    if path in ERROR_JSON_PATHS or path.startswith(ERROR_JSON_PREFIXES):
        return False
    accept = (request.headers.get("accept") or "").lower()
    if "application/json" in accept and "text/html" not in accept:
        return False
    if "text/html" in accept:
        return True
    last_segment = path.rsplit("/", 1)[-1].lower()
    if last_segment.endswith(ERROR_FILE_SUFFIXES):
        return False
    return True


def _error_retry_hint(headers) -> str | None:
    retry_after = None
    for key, value in (headers or {}).items():
        if key.lower() == "retry-after":
            retry_after = value
            break
    try:
        seconds = int(str(retry_after).strip())
    except (TypeError, ValueError):
        return None
    if seconds <= 0:
        return None
    if seconds < 60:
        return f"حدود {format_number(seconds)} ثانیه دیگر دوباره تلاش کنید."
    return f"حدود {format_number(math.ceil(seconds / 60))} دقیقه دیگر دوباره تلاش کنید."


def render_error_page(request: Request, status_code: int, detail=None, headers=None):
    title, message = ERROR_PAGE_CONTENT.get(status_code, ERROR_PAGE_DEFAULT)
    if status_code in ERROR_DETAIL_STATUSES:
        safe_detail = _safe_error_detail(detail)
        if safe_detail:
            message = safe_detail
    raw_request_id = getattr(request.state, "request_id", "") or ""
    request_id = raw_request_id if re.fullmatch(r"[A-Za-z0-9._-]{1,64}", raw_request_id) else ""
    retry_path = request.url.path if request.url.path.startswith("/") else "/"
    show_retry = (
        status_code in {429, 500, 503}
        and request.method in {"GET", "HEAD"}
    )
    try:
        return page(
            request, "public/error.html", status_code=status_code,
            error_status=status_code, error_title=title, error_message=message,
            retry_hint=_error_retry_hint(headers), show_retry=show_retry,
            retry_path=retry_path, request_id=request_id,
            seo=page_seo(
                title=f"{title} | شلف", description=message, path=None,
                robots="noindex, nofollow",
            ),
        )
    except Exception:
        logger.exception(
            "error_page_render_failed",
            extra={"request_id": request_id, "method": request.method, "path": request.url.path},
        )
        return PlainTextResponse(f"{title}. {message}", status_code=status_code)


@app.exception_handler(StarletteHTTPException)
async def http_error_handler(request: Request, exc: StarletteHTTPException):
    status_code = exc.status_code
    headers = dict(exc.headers or {})
    if status_code in {301, 302, 303, 307, 308} and any(
        key.lower() == "location" for key in headers
    ):
        return Response(status_code=status_code, headers=headers)
    if not _error_wants_html(request):
        detail = exc.detail if isinstance(exc.detail, str) and exc.detail else "درخواست نامعتبر است."
        return JSONResponse({"detail": detail}, status_code=status_code, headers=headers)
    response = render_error_page(request, status_code, detail=exc.detail, headers=headers)
    for key, value in headers.items():
        response.headers[key] = value
    return response


@app.exception_handler(RequestValidationError)
async def validation_error_handler(request: Request, exc: RequestValidationError):
    if _error_wants_html(request):
        return render_error_page(request, 422)
    return JSONResponse({"detail": "درخواست نامعتبر است."}, status_code=422)


@app.get("/healthz")
def health(db: Session = Depends(get_db)):
    try:
        db.execute(select(1))
        return {"status": "ok", "database": "ok"}
    except Exception:
        raise HTTPException(503, "unavailable")


@app.get("/health")
def health_alias(db: Session = Depends(get_db)):
    return health(db)


@app.get("/favicon.ico", include_in_schema=False)
def favicon():
    return RedirectResponse("/static/favicon.svg", status_code=308)


@app.get("/robots.txt")
def robots_txt():
    base = settings.public_base_url.rstrip("/")
    body = "\n".join([
        "User-agent: *",
        "Allow: /",
        "Disallow: /admin",
        "Disallow: /seller",
        "Disallow: /login",
        "Disallow: /signup",
        "Disallow: /logout",
        "",
        f"Sitemap: {base}/sitemap.xml",
        "",
    ])
    return Response(
        body, media_type="text/plain; charset=utf-8",
        headers={"Cache-Control": "public, max-age=3600"},
    )


@app.get("/sitemap.xml")
def sitemap_xml(db: Session = Depends(get_db)):
    base = settings.public_base_url.rstrip("/")
    store_rows = db.execute(
        select(Store.slug, Store.created_at)
        .join(User, User.id == Store.owner_user_id)
        .where(*public_store_filters())
        .order_by(Store.id)
    ).all()
    product_rows = db.execute(
        select(Store.slug, Product.id, Product.updated_at, Product.created_at)
        .select_from(Product)
        .join(Store, Store.id == Product.store_id)
        .join(User, User.id == Store.owner_user_id)
        .where(*public_product_filters(), *public_store_filters())
        .order_by(Product.id)
    ).all()

    def stamp(value):
        return as_utc(value) if value is not None else None

    product_entries = []
    store_latest = {}
    for slug, product_id, updated_at, created_at in product_rows:
        latest = stamp(updated_at or created_at)
        product_entries.append((slug, product_id, latest))
        if latest is not None and (slug not in store_latest or latest > store_latest[slug]):
            store_latest[slug] = latest
    latest_public = max((latest for _, _, latest in product_entries if latest is not None), default=None)

    def lastmod(value):
        return value.strftime("%Y-%m-%dT%H:%M:%SZ") if value is not None else None

    entries = [
        (absolute_url("/"), lastmod(latest_public)),
        (absolute_url("/catalog"), lastmod(latest_public)),
        (absolute_url("/privacy"), None),
        (absolute_url("/terms"), None),
    ]
    for slug, created_at in store_rows:
        latest = stamp(created_at)
        if slug in store_latest and (latest is None or store_latest[slug] > latest):
            latest = store_latest[slug]
        entries.append((absolute_url(f"/{slug}"), lastmod(latest)))
    for slug, product_id, latest in product_entries:
        entries.append((absolute_url(f"/{slug}/p/{product_id}"), lastmod(latest)))

    chunks = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">',
    ]
    for loc, mod in entries:
        chunks.append("  <url>")
        chunks.append(f"    <loc>{xml_escape(loc)}</loc>")
        if mod:
            chunks.append(f"    <lastmod>{mod}</lastmod>")
        chunks.append("  </url>")
    chunks.append("</urlset>")
    return Response(
        "\n".join(chunks) + "\n", media_type="application/xml; charset=utf-8",
        headers={"Cache-Control": "public, max-age=300"},
    )


@app.get("/", response_class=HTMLResponse)
def home(request: Request, db: Session = Depends(get_db)):
    products = db.scalars(
        select(Product).join(Store).join(User, User.id == Store.owner_user_id)
        .options(
            joinedload(Product.images), joinedload(Product.store),
            joinedload(Product.category),
        )
        .where(*public_product_filters(), *public_store_filters())
        .order_by(Product.created_at.desc(), Product.id.desc())
        .limit(8)
    ).unique().all()
    return page(request, "public/home.html", products=products, seo=page_seo(
        title="شلف | ویترین آنلاین محصولات دست‌ساز و کاتالوگ فروشگاهی",
        description="شلف ویترین آنلاین ساده و حرفه‌ای برای فروشندگان است؛ محصولات، قیمت‌ها و راه‌های تماس را در یک لینک نمایش دهید و درخواست مشتری دریافت کنید.",
        path="/",
    ))


PRIVACY_PARAGRAPHS = [
    "شلف اطلاعاتی را که فروشنده هنگام ساخت فروشگاه (نام، شناسه اینستاگرام، نام فروشگاه و رمز عبور هش‌شده) و اطلاعاتی را که مشتری در فرم درخواست محصول وارد می‌کند (نام، پیام و اطلاعات تماس اختیاری) ذخیره می‌کند.",
    "این اطلاعات تنها برای نمایش ویترین، دریافت و پاسخ‌گویی به درخواست‌های مشتری و مدیریت حساب فروشنده استفاده می‌شود و در اختیار فروشگاه مربوط به همان درخواست قرار می‌گیرد.",
    "رمزهای عبور با الگوریتم Argon2id هش می‌شوند و نشست‌ها با توکن تصادفی و محدودیت زمانی نگهداری می‌شوند. کوکی‌های ضروری برای ورود و محافظت در برابر جعل درخواست استفاده می‌شوند.",
    "اطلاعات درخواست‌ها تا زمانی که فروشنده یا مالک سرویس آن را حذف کند یا برای پشتیبان‌گیری/قانونی لازم باشد نگهداری می‌شود. کاربران می‌توانند برای مشاهده، اصلاح یا حذف اطلاعات خود از طریق فروشنده مربوطه یا مالک سرویس درخواست دهند.",
    "برنامه MVP شامل درگاه پرداخت یا تراکنش مالی نیست و اطلاعات کارت بانکی جمع‌آوری نمی‌شود. پیش از راه‌اندازی عمومی، این متن باید توسط مشاور حقوقی بررسی و با اطلاعات تماس و رویه‌های واقعی سرویس تکمیل شود.",
]
TERMS_PARAGRAPHS = [
    "استفاده از شلف به معنی پذیرش این شرایط است. فروشنده مسئول صحت اطلاعات فروشگاه، محصولات، قیمت‌ها و محتوای منتشرشده خود است و باید مالک یا دارای مجوز انتشار تصاویر و متون باشد.",
    "شلف یک ویترین کاتالوگ و ابزار دریافت درخواست است؛ سفارش قطعی، پرداخت، ارسال کالا و مسئولیت کیفیت محصول بر عهده فروشنده و مشتری است. هیچ پرداخت آنلاینی در این نسخه انجام نمی‌شود.",
    "انتشار محتوای غیرقانونی، گمراه‌کننده، توهین‌آمیز، نقض حق مالکیت معنوی یا اطلاعات شخصی دیگران ممنوع است. سرویس می‌تواند حساب‌های متخلف را محدود یا غیرفعال کند.",
    "سرویس به صورت MVP و بدون تضمین دسترس‌پذیری مطلق ارائه می‌شود. فروشندگان باید از اطلاعات تماس و پشتیبان‌های لازم نگهداری کنند و مالک سرویس می‌تواند شرایط را با اطلاع‌رسانی در همین صفحه به‌روزرسانی کند.",
    "پیش از راه‌اندازی عمومی، این شرایط باید توسط مشاور حقوقی با قوانین مربوطه تطبیق داده شود.",
]


@app.get("/privacy")
def privacy(request: Request):
    return page(request, "public/legal.html", title="حریم خصوصی", paragraphs=PRIVACY_PARAGRAPHS, seo=page_seo(
        title="حریم خصوصی | شلف", description=PRIVACY_PARAGRAPHS[0], path="/privacy",
    ))


@app.get("/terms")
def terms(request: Request):
    return page(request, "public/legal.html", title="شرایط استفاده", paragraphs=TERMS_PARAGRAPHS, seo=page_seo(
        title="شرایط استفاده | شلف", description=TERMS_PARAGRAPHS[0], path="/terms",
    ))


@app.get("/signup")
def signup_page(request: Request):
    return page(request, "auth/signup.html", seo=SIGNUP_SEO)


@app.post("/signup")
def signup(
    request: Request, full_name: str = Form(...), instagram_handle: str = Form(...),
    store_name: str = Form(...), password: str = Form(...), password_confirm: str = Form(...),
    csrf: str = Form(""), website: str = Form(""), db: Session = Depends(get_db),
):
    check_anon_csrf(request, csrf)
    if website.strip():
        raise HTTPException(403, "درخواست نامعتبر است.")
    enforce_rate_limit(db, request, "signup", 5, 3600)
    handle = instagram_handle.strip().removeprefix("@").lower()
    name = full_name.strip()
    store_name = store_name.strip()
    if (
        len(name) < 2 or len(name) > 120 or len(handle) < 2 or len(handle) > 60
        or not re.fullmatch(r"[a-z0-9._]+", handle) or len(store_name) < 2 or len(store_name) > 120
        or len(password) < 8 or len(password) > MAX_PASSWORD_LENGTH
        or len(password_confirm) > MAX_PASSWORD_LENGTH or password != password_confirm
    ):
        return page(request, "auth/signup.html", error="اطلاعات واردشده معتبر نیست یا رمزها یکسان نیستند.", seo=SIGNUP_SEO)
    if db.scalar(select(User).where(func.lower(User.instagram_handle) == handle)):
        return page(request, "auth/signup.html", error="این شناسه اینستاگرام قبلاً ثبت شده است.", seo=SIGNUP_SEO)
    try:
        user = User(full_name=name, instagram_handle=handle, password_hash=hash_password(password), role="seller")
        db.add(user)
        db.flush()
        slug = unique_store_slug(db, store_name)
        store = Store(owner_user_id=user.id, name=store_name, slug=slug, is_public=False, is_published=False)
        db.add(store)
        db.flush()
        db.add(Subscription(store_id=store.id, plan="free", status="active", product_limit=10))
        raw = new_session(db, user)
        db.commit()
    except IntegrityError:
        db.rollback()
        return page(request, "auth/signup.html", error="این شناسه اینستاگرام قبلاً ثبت شده است.", seo=SIGNUP_SEO)
    resp = RedirectResponse("/seller/onboarding", 303)
    request.state.session_rotated = True
    resp.set_cookie(
        "shelf_session", raw, httponly=True, secure=settings.cookie_secure,
        samesite="lax", max_age=43200, path="/"
    )
    return resp


@app.get("/login")
def login_page(request: Request):
    return page(request, "auth/login.html", seo=LOGIN_SEO)


@app.post("/login")
def login(
    request: Request, identifier: str = Form(...), password: str = Form(...),
    csrf: str = Form(""), website: str = Form(""), db: Session = Depends(get_db),
):
    check_anon_csrf(request, csrf)
    if website.strip():
        raise HTTPException(403, "درخواست نامعتبر است.")
    ident = identifier.strip().lower().removeprefix("@")
    enforce_rate_limit(db, request, "login", 10, 900)
    enforce_rate_limit(db, request, "login-id", 5, 900, identity=ident[:254])
    if not ident or len(ident) > 254 or len(password) > MAX_PASSWORD_LENGTH:
        verify_password(DUMMY_PASSWORD_HASH, password[:MAX_PASSWORD_LENGTH])
        return page(request, "auth/login.html", error="شناسه یا رمز عبور اشتباه است.", seo=LOGIN_SEO)
    user = db.scalar(select(User).where(
        or_(func.lower(User.instagram_handle) == ident, func.lower(User.email) == ident),
        User.is_active == True,
    ))
    password_ok = verify_password(user.password_hash if user else DUMMY_PASSWORD_HASH, password)
    if not user or not password_ok:
        return page(request, "auth/login.html", error="شناسه یا رمز عبور اشتباه است.", seo=LOGIN_SEO)
    # Serialize session issuance with password changes and account deactivation.
    locked = db.scalar(
        select(User).where(User.id == user.id, User.is_active == True)
        .with_for_update().execution_options(populate_existing=True)
    )
    if locked is None or not constant_time_equals(locked.password_hash, user.password_hash):
        return page(request, "auth/login.html", error="شناسه یا رمز عبور اشتباه است.", seo=LOGIN_SEO)
    user = locked
    if request.state.auth_session:
        old = db.get(AuthSession, request.state.auth_session.id)
        if old and old.revoked_at is None:
            old.revoked_at = datetime.now(timezone.utc)
    raw = new_session(db, user)
    user.last_login_at = datetime.now(timezone.utc)
    db.commit()
    dest = "/admin" if user.role == "admin" else "/seller/dashboard"
    store = user.store
    if user.role == "seller" and store is not None and not store.onboarding_completed_at:
        dest = "/seller/onboarding"
    resp = RedirectResponse(dest, 303)
    request.state.session_rotated = True
    resp.set_cookie(
        "shelf_session", raw, httponly=True, secure=settings.cookie_secure,
        samesite="lax", max_age=43200, path="/"
    )
    return resp


@app.post("/logout")
def logout(request: Request, csrf: str = Form(...), db: Session = Depends(get_db)):
    check_csrf(request, csrf)
    session_state = request.state.auth_session
    if not session_state:
        raise HTTPException(403, "درخواست نامعتبر است.")
    s = db.get(AuthSession, session_state.id)
    if s is not None and s.revoked_at is None:
        s.revoked_at = datetime.now(timezone.utc)
        db.commit()
    resp = RedirectResponse("/", 303)
    resp.delete_cookie(
        "shelf_session", path="/", secure=settings.cookie_secure, httponly=True, samesite="lax"
    )
    return resp


@app.get("/seller/onboarding")
def onboarding_page(request: Request, user: User = Depends(require_user), db: Session = Depends(get_db)):
    if user.role != "seller":
        raise HTTPException(404)
    store = owner_store(db, user)
    cats = db.scalars(select(Category).order_by(Category.id)).all()
    return page(request, "seller/onboarding.html", store=store, categories=cats)


@app.post("/seller/onboarding")
def onboarding(
    request: Request, name: str = Form(...), description: str = Form(""), slug: str = Form(...),
    category_id: int = Form(...), csrf: str = Form(...), user: User = Depends(require_user),
    db: Session = Depends(get_db),
):
    check_csrf(request, csrf)
    if user.role != "seller":
        raise HTTPException(404)
    lock_active_seller(db, user)
    store = db.scalar(
        select(Store).where(Store.owner_user_id == user.id).with_for_update()
    )
    if not store:
        raise HTTPException(404)
    if store.onboarding_completed_at:
        raise HTTPException(409)
    if len(slug) > 256:
        slug = ""
    else:
        slug = slugify(slug)
    if (
        len(name.strip()) < 2 or len(name) > 120 or len(description) > 2000 or len(slug) < 3
        or len(slug) > 63 or slug in RESERVED or not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", slug)
        or db.scalar(select(Store.id).where(Store.slug == slug, Store.id != store.id))
    ):
        return page(
            request, "seller/onboarding.html", store=store,
            categories=db.scalars(select(Category)).all(),
            error="اطلاعات فروشگاه یا نشانی آن معتبر نیست.",
        )
    if not valid_category_id(category_id) or not db.get(Category, category_id):
        raise HTTPException(400)
    store.name = name.strip()
    store.description = description.strip()
    store.slug = slug
    store.primary_category_id = category_id
    store.onboarding_completed_at = datetime.now(timezone.utc)
    store.is_public = True
    store.is_published = True
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        db.refresh(store)
        return page(
            request, "seller/onboarding.html", store=store,
            categories=db.scalars(select(Category)).all(),
            error="اطلاعات فروشگاه یا نشانی آن معتبر نیست.",
        )
    return RedirectResponse("/seller/dashboard", 303)


def seller_dashboard_page(
    request: Request, user: User, db: Session, *, error: str | None = None,
):
    store = owner_store(db, user)
    sub = active_subscription(db, store)
    now = datetime.now(timezone.utc)
    is_pro = subscription_is_pro(sub, now)
    products = db.scalars(
        select(Product).where(
            Product.store_id == store.id, Product.is_active == True, Product.status != "archived"
        ).order_by(Product.created_at.desc())
    ).all()
    inquiries = db.scalars(
        select(Inquiry).where(Inquiry.store_id == store.id).order_by(Inquiry.created_at.desc()).limit(5)
    ).all()
    public_visible = bool(
        store.is_public and store.is_published and store.onboarding_completed_at and user.is_active
    )
    return page(
        request, "seller/dashboard.html", store=store, products=products, inquiries=inquiries,
        sub=sub, is_pro=is_pro, error=error, public_visible=public_visible,
    )


@app.get("/seller/dashboard")
def dashboard(request: Request, user: User = Depends(require_onboarded_seller), db: Session = Depends(get_db), error: str | None = None):
    if user.role != "seller":
        raise HTTPException(404)
    return seller_dashboard_page(request, user, db, error=error)


@app.get("/seller/subscription")
def seller_subscription(
    request: Request, ok: str = "", user: User = Depends(require_onboarded_seller), db: Session = Depends(get_db),
):
    if user.role != "seller":
        raise HTTPException(404)
    store = owner_store(db, user)
    sub = active_subscription(db, store)
    now = datetime.now(timezone.utc)
    is_pro = subscription_is_pro(sub, now)
    usage = active_product_count(db, store.id)
    remaining_days = remaining_subscription_days(sub, now)
    requests = db.scalars(
        select(SubscriptionRequest).where(SubscriptionRequest.store_id == store.id)
        .order_by(SubscriptionRequest.created_at.desc(), SubscriptionRequest.id.desc()).limit(100)
    ).all()
    pending_request = next((r for r in requests if r.status == "pending"), None)
    last_pro_sub = db.scalar(
        select(Subscription).where(
            Subscription.store_id == store.id, Subscription.plan == "pro"
        ).order_by(Subscription.id.desc()).limit(1)
    )
    expired_pro = bool(
        not is_pro and last_pro_sub is not None and last_pro_sub.ends_at is not None
        and as_utc(last_pro_sub.ends_at) <= now
    )
    return page(
        request, "seller/subscription.html", store=store, sub=sub, is_pro=is_pro,
        usage=usage, remaining_days=remaining_days, requests=requests,
        pending_request=pending_request, expired_pro=expired_pro,
        last_pro_sub=last_pro_sub if expired_pro else None, now=now,
        notice=SELLER_NOTICES.get(ok),
    )


@app.post("/seller/subscription/request")
def seller_subscription_request(
    request: Request, csrf: str = Form(...), user: User = Depends(require_onboarded_seller),
    db: Session = Depends(get_db),
):
    check_csrf(request, csrf)
    if user.role != "seller":
        raise HTTPException(404)
    enforce_rate_limit(db, request, "subscription-request", 20, 3600, identity=str(user.id))
    lock_active_seller(db, user)
    store = db.scalar(
        select(Store).where(Store.owner_user_id == user.id).with_for_update()
    )
    if not store:
        raise HTTPException(404)
    existing = db.scalar(
        select(SubscriptionRequest.id).where(
            SubscriptionRequest.store_id == store.id, SubscriptionRequest.status == "pending"
        )
    )
    if existing is not None:
        raise HTTPException(409, "برای این فروشگاه یک درخواست در انتظار بررسی وجود دارد.")
    now = datetime.now(timezone.utc)
    sub = active_subscription(db, store, commit=False)
    had_pro = db.scalar(
        select(Subscription.id).where(
            Subscription.store_id == store.id, Subscription.plan == "pro"
        ).limit(1)
    ) is not None
    kind = "renewal" if subscription_is_pro(sub, now) or had_pro else "upgrade"
    sub_request = SubscriptionRequest(
        store_id=store.id, plan="pro", kind=kind, status="pending", created_at=now,
    )
    db.add(sub_request)
    try:
        db.flush()
        db.add(AuditLog(
            actor_user_id=user.id, action="subscription.requested",
            entity_type="subscription_request", entity_id=str(sub_request.id),
        ))
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, "برای این فروشگاه یک درخواست در انتظار بررسی وجود دارد.")
    return RedirectResponse("/seller/subscription?ok=subscription_requested", 303)


@app.post("/seller/subscription/requests/{request_id}/cancel")
def seller_subscription_request_cancel(
    request: Request, request_id: int = Path(ge=1, le=DB_ID_MAX), csrf: str = Form(...),
    user: User = Depends(require_onboarded_seller), db: Session = Depends(get_db),
):
    check_csrf(request, csrf)
    if user.role != "seller":
        raise HTTPException(404)
    enforce_rate_limit(db, request, "subscription-cancel", 60, 3600, identity=str(user.id))
    lock_active_seller(db, user)
    store_id = lock_owned_store(db, user)
    sub_request = db.scalar(
        select(SubscriptionRequest).where(
            SubscriptionRequest.id == request_id, SubscriptionRequest.store_id == store_id
        ).with_for_update()
    )
    if not sub_request:
        raise HTTPException(404)
    if sub_request.status != "pending":
        raise HTTPException(409, "فقط درخواست در انتظار بررسی قابل لغو است.")
    sub_request.status = "cancelled"
    sub_request.reviewed_at = datetime.now(timezone.utc)
    sub_request.reviewed_by_user_id = None
    db.add(AuditLog(
        actor_user_id=user.id, action="subscription.request_cancelled",
        entity_type="subscription_request", entity_id=str(sub_request.id),
    ))
    db.commit()
    return RedirectResponse("/seller/subscription?ok=subscription_cancelled", 303)


@app.post("/seller/store/media")
async def store_media(
    request: Request, csrf: str = Form(...), logo: UploadFile | None = File(None),
    cover: UploadFile | None = File(None), remove_logo: str = Form(""), remove_cover: str = Form(""),
    user: User = Depends(require_onboarded_seller), db: Session = Depends(get_db),
):
    check_csrf(request, csrf)
    if user.role != "seller":
        raise HTTPException(404)
    enforce_rate_limit(db, request, "upload", 30, 3600, identity=str(user.id))
    lock_active_seller(db, user)
    store = db.scalar(select(Store).where(Store.owner_user_id == user.id).with_for_update())
    if not store:
        raise HTTPException(404)
    new_keys = []
    old_keys = []
    try:
        for field, upload, remove_flag in (
            ("logo", logo, remove_logo), ("cover", cover, remove_cover),
        ):
            current = getattr(store, f"{field}_key")
            if upload is not None and upload.filename:
                key, size = await run_in_threadpool(save_image, upload)
                new_keys.append(key)
                if current:
                    old_keys.append(current)
                setattr(store, f"{field}_key", key)
            elif remove_flag.strip().lower() in {"true", "on", "1", "yes"} and current:
                old_keys.append(current)
                setattr(store, f"{field}_key", None)
        db.commit()
    except ValueError as exc:
        db.rollback()
        for key in new_keys:
            (MEDIA / key).unlink(missing_ok=True)
        return seller_dashboard_page(request, user, db, error=str(exc))
    except Exception:
        db.rollback()
        for key in new_keys:
            (MEDIA / key).unlink(missing_ok=True)
        raise
    for key in set(old_keys) - set(new_keys):
        (MEDIA / key).unlink(missing_ok=True)
    return RedirectResponse("/seller/dashboard", 303)


def store_settings_page(request, user_id: int, db: Session, error: str | None = None, notice: str | None = None, form: dict | None = None):
    store = db.scalar(select(Store).where(Store.owner_user_id == user_id))
    if not store:
        raise HTTPException(404)
    categories = db.scalars(select(Category).order_by(Category.id)).all()
    values = {
        "name": store.name,
        "description": store.description or "",
        "category_id": store.primary_category_id or 0,
        "phone": store.contact_phone or "",
        "email": store.contact_email or "",
        "instagram": store.contact_instagram or "",
        "telegram": store.contact_telegram or "",
        "website": store.contact_website or "",
    }
    if form:
        values.update(form)
    public_visible = bool(
        store.is_public and store.is_published and store.onboarding_completed_at
    )
    return page(
        request, "seller/store_settings.html", store=store, categories=categories,
        form=values, error=error, notice=notice, public_visible=public_visible,
    )


@app.get("/seller/store/settings")
def store_settings(
    request: Request, ok: str = "", user: User = Depends(require_onboarded_seller), db: Session = Depends(get_db),
):
    if user.role != "seller":
        raise HTTPException(404)
    return store_settings_page(request, user.id, db, notice=SELLER_NOTICES.get(ok))


@app.post("/seller/store/settings")
def store_settings_update(
    request: Request, name: str = Form(...), description: str = Form(""),
    category_id: int = Form(...), csrf: str = Form(...), user: User = Depends(require_onboarded_seller),
    db: Session = Depends(get_db),
):
    check_csrf(request, csrf)
    if user.role != "seller":
        raise HTTPException(404)
    enforce_rate_limit(db, request, "store-settings", 60, 3600, identity=str(user.id))
    lock_active_seller(db, user)
    store = db.scalar(select(Store).where(Store.owner_user_id == user.id).with_for_update())
    if not store:
        raise HTTPException(404)
    form = {"name": name, "description": description, "category_id": category_id}
    if (
        len(name.strip()) < 2 or len(name) > 120 or len(description) > 2000
        or not valid_category_id(category_id) or db.get(Category, category_id) is None
    ):
        return store_settings_page(
            request, user.id, db, error="اطلاعات فروشگاه یا دسته‌بندی معتبر نیست.", form=form,
        )
    store.name = name.strip()
    store.description = description.strip()
    store.primary_category_id = category_id
    db.commit()
    return RedirectResponse("/seller/store/settings?ok=settings", 303)


@app.post("/seller/store/contact")
def store_contact_update(
    request: Request, phone: str = Form(""), email: str = Form(""), instagram: str = Form(""),
    telegram: str = Form(""), website: str = Form(""), csrf: str = Form(...),
    user: User = Depends(require_onboarded_seller), db: Session = Depends(get_db),
):
    check_csrf(request, csrf)
    if user.role != "seller":
        raise HTTPException(404)
    enforce_rate_limit(db, request, "store-settings", 60, 3600, identity=str(user.id))
    lock_active_seller(db, user)
    store = db.scalar(select(Store).where(Store.owner_user_id == user.id).with_for_update())
    if not store:
        raise HTTPException(404)
    form = {
        "phone": phone, "email": email, "instagram": instagram,
        "telegram": telegram, "website": website,
    }
    try:
        phone_value, email_value, instagram_value, telegram_value, website_value = normalize_contact(
            phone, email, instagram, telegram, website
        )
    except ValueError as exc:
        return store_settings_page(request, user.id, db, error=str(exc), form=form)
    store.contact_phone = phone_value
    store.contact_email = email_value
    store.contact_instagram = instagram_value
    store.contact_telegram = telegram_value
    store.contact_website = website_value
    db.commit()
    return RedirectResponse("/seller/store/settings?ok=contact", 303)


@app.post("/seller/store/publish")
def store_publish(
    request: Request, action: str = Form(...), csrf: str = Form(...),
    user: User = Depends(require_onboarded_seller), db: Session = Depends(get_db),
):
    check_csrf(request, csrf)
    if user.role != "seller":
        raise HTTPException(404)
    if action not in {"publish", "unpublish"}:
        raise HTTPException(400)
    enforce_rate_limit(db, request, "store-settings", 60, 3600, identity=str(user.id))
    lock_active_seller(db, user)
    store = db.scalar(select(Store).where(Store.owner_user_id == user.id).with_for_update())
    if not store:
        raise HTTPException(404)
    if action == "publish":
        if not store.onboarding_completed_at:
            return store_settings_page(
                request, user.id, db, error="برای انتشار فروشگاه ابتدا مرحله راه‌اندازی را کامل کنید.",
            )
        store.is_published = True
        code = "published" if store.is_public else "published_limited"
    else:
        store.is_published = False
        code = "unpublished"
    db.commit()
    return RedirectResponse(f"/seller/store/settings?ok={code}", 303)


@app.get("/seller/store/preview")
def store_preview(request: Request, user: User = Depends(require_onboarded_seller), db: Session = Depends(get_db)):
    if user.role != "seller":
        raise HTTPException(404)
    store = db.scalar(
        select(Store).options(joinedload(Store.primary_category))
        .where(Store.owner_user_id == user.id)
    )
    if not store:
        raise HTTPException(404)
    products = db.scalars(
        select(Product).options(joinedload(Product.images), joinedload(Product.category)).where(
            Product.store_id == store.id, Product.is_active == True, Product.status != "archived"
        ).order_by(Product.created_at.desc(), Product.id.desc())
    ).unique().all()
    return page(
        request, "public/store.html", store=store, products=products, preview=True,
        store_categories=[], store_total=len(products), q="", category="", availability="",
        min_price=None, max_price=None, sort="newest", total=len(products),
        page_num=1, pages=1, pagination_query="", active_filters=False,
        seo=page_seo(
            title=f"{store.name} | شلف",
            description=store.description or f"پیش‌نمایش خصوصی فروشگاه {store.name} در شلف.",
            path=None, robots="noindex, nofollow",
        ),
    )


@app.get("/seller/store/preview/p/{product_id}")
def store_preview_product(
    request: Request, product_id: int = Path(ge=1, le=DB_ID_MAX),
    user: User = Depends(require_onboarded_seller), db: Session = Depends(get_db),
):
    if user.role != "seller":
        raise HTTPException(404)
    store = owner_store(db, user)
    product = db.scalar(
        select(Product).options(joinedload(Product.images), joinedload(Product.category)).where(
            Product.id == product_id, Product.store_id == store.id,
            Product.is_active == True, Product.status != "archived",
        )
    )
    if not product:
        raise HTTPException(404)
    return page(
        request, "public/product.html", store=store, product=product, preview=True,
        related_products=[],
        seo=page_seo(
            title=f"{product.title} | {store.name} | شلف",
            description=product.description.strip() or f"پیش‌نمایش خصوصی محصول {product.title} در فروشگاه {store.name}.",
            path=None, robots="noindex, nofollow",
        ),
    )


def seller_account_page(request, user_id: int, db: Session, error: str | None = None, notice: str | None = None):
    account = db.get(User, user_id)
    if not account or account.role != "seller":
        raise HTTPException(404)
    now = datetime.now(timezone.utc)
    active_sessions = db.scalar(select(func.count(AuthSession.id)).where(
        AuthSession.user_id == user_id, AuthSession.revoked_at.is_(None),
        AuthSession.expires_at > now, AuthSession.last_seen_at > now - timedelta(minutes=30),
    )) or 0
    return page(
        request, "seller/account.html", account=account, active_sessions=active_sessions,
        error=error, notice=notice,
    )


@app.get("/seller/account")
def seller_account(
    request: Request, ok: str = "", user: User = Depends(require_onboarded_seller), db: Session = Depends(get_db),
):
    if user.role != "seller":
        raise HTTPException(404)
    return seller_account_page(request, user.id, db, notice=SELLER_NOTICES.get(ok))


@app.post("/seller/account/profile")
def seller_profile_update(
    request: Request, full_name: str = Form(...), instagram_handle: str = Form(...),
    email: str = Form(""), csrf: str = Form(...), user: User = Depends(require_onboarded_seller),
    db: Session = Depends(get_db),
):
    check_csrf(request, csrf)
    if user.role != "seller":
        raise HTTPException(404)
    enforce_rate_limit(db, request, "account-settings", 30, 3600, identity=str(user.id))
    lock_active_seller(db, user)
    target = db.scalar(select(User).where(
        User.id == user.id, User.is_active == True
    ).with_for_update())
    if not target:
        raise HTTPException(404)
    target_id = target.id
    name = full_name.strip()
    handle = instagram_handle.strip().removeprefix("@").lower()
    email_value = email.strip().lower()
    if len(name) < 2 or len(name) > 120 or not HANDLE_RE.fullmatch(handle):
        return seller_account_page(
            request, target_id, db, error="نام یا شناسه اینستاگرام واردشده معتبر نیست.",
        )
    if email_value and (len(email_value) > 254 or not EMAIL_RE.fullmatch(email_value)):
        return seller_account_page(request, target_id, db, error="ایمیل واردشده معتبر نیست.")
    duplicate_conditions = [func.lower(User.instagram_handle) == handle]
    if email_value:
        duplicate_conditions.append(func.lower(User.email) == email_value)
    duplicate = db.scalar(select(User.id).where(
        User.id != target_id, or_(*duplicate_conditions)
    ))
    if duplicate is not None:
        return seller_account_page(
            request, target_id, db, error="این شناسه اینستاگرام یا ایمیل قبلاً ثبت شده است.",
        )
    target.full_name = name
    target.instagram_handle = handle
    target.email = email_value or None
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        return seller_account_page(
            request, target_id, db, error="این شناسه اینستاگرام یا ایمیل قبلاً ثبت شده است.",
        )
    return RedirectResponse("/seller/account?ok=profile", 303)


@app.post("/seller/account/password")
def seller_password(
    request: Request, current_password: str = Form(...), new_password: str = Form(...),
    confirm_password: str = Form(...), csrf: str = Form(...),
    user: User = Depends(require_onboarded_seller), db: Session = Depends(get_db),
):
    check_csrf(request, csrf)
    if user.role != "seller":
        raise HTTPException(404)
    enforce_rate_limit(db, request, "seller-password", 10, 3600, identity=str(user.id))
    target = db.scalar(select(User).where(
        User.id == user.id, User.is_active == True
    ).with_for_update())
    if not target:
        raise HTTPException(404)
    target_id = target.id
    if len(current_password) > MAX_PASSWORD_LENGTH or not verify_password(target.password_hash, current_password):
        return seller_account_page(request, target_id, db, error="رمز عبور فعلی اشتباه است.")
    if len(new_password) < 8 or len(new_password) > MAX_PASSWORD_LENGTH:
        return seller_account_page(
            request, target_id, db, error="رمز عبور جدید باید حداقل ۸ کاراکتر باشد.",
        )
    if len(confirm_password) > MAX_PASSWORD_LENGTH or new_password != confirm_password:
        return seller_account_page(request, target_id, db, error="تکرار رمز عبور جدید مطابقت ندارد.")
    if new_password == current_password:
        return seller_account_page(request, target_id, db, error="رمز عبور جدید باید با رمز فعلی متفاوت باشد.")
    target.password_hash = hash_password(new_password)
    now = datetime.now(timezone.utc)
    conditions = [AuthSession.user_id == target_id, AuthSession.revoked_at.is_(None)]
    current_session = request.state.auth_session
    if current_session is not None:
        conditions.append(AuthSession.id != current_session.id)
    db.execute(update(AuthSession).where(*conditions).values(revoked_at=now))
    db.add(AuditLog(
        actor_user_id=target_id, action="seller.password_changed",
        entity_type="user", entity_id=str(target_id),
    ))
    db.commit()
    return RedirectResponse("/seller/account?ok=password", 303)


@app.get("/seller/products")
def products_page(
    request: Request, view: str = "", ok: str = "",
    user: User = Depends(require_onboarded_seller), db: Session = Depends(get_db),
):
    if user.role != "seller":
        raise HTTPException(404)
    store = owner_store(db, user)
    archived_view = view == "archived"
    base = (Product.store_id == store.id, Product.is_active == True)
    if archived_view:
        product_filter = (Product.status == "archived",)
    else:
        product_filter = (Product.status != "archived",)
    products = db.scalars(
        select(Product).options(joinedload(Product.images)).where(*base, *product_filter)
        .order_by(Product.created_at.desc())
    ).unique().all()
    active_count = db.scalar(
        select(func.count(Product.id)).where(*base, Product.status != "archived")
    ) or 0
    archived_count = db.scalar(
        select(func.count(Product.id)).where(*base, Product.status == "archived")
    ) or 0
    return page(
        request, "seller/products.html", store=store, products=products,
        archived_view=archived_view, active_count=active_count, archived_count=archived_count,
        notice=SELLER_NOTICES.get(ok),
    )


def product_form_page(
    request, categories, product=None, error: str | None = None, notice: str | None = None,
):
    return page(
        request, "seller/product_form.html", categories=categories, product=product,
        error=error, notice=notice,
    )


def load_editable_product(db: Session, store_id: int, product_id: int):
    return db.scalar(
        select(Product).options(joinedload(Product.images), joinedload(Product.category)).where(
            Product.id == product_id, Product.store_id == store_id,
            Product.is_active == True, Product.status != "archived",
        )
    )


def product_error_page(request, db: Session, store_id: int, product_id: int, error: str, product=None):
    if product is None:
        product = load_editable_product(db, store_id, product_id)
    categories = db.scalars(select(Category).order_by(Category.id)).all()
    return product_form_page(request, categories, product=product, error=error)


@app.get("/seller/products/new")
def product_new(request: Request, user: User = Depends(require_onboarded_seller), db: Session = Depends(get_db)):
    if user.role != "seller":
        raise HTTPException(404)
    return product_form_page(request, db.scalars(select(Category).order_by(Category.id)).all())


@app.get("/seller/products/{product_id}/edit")
def product_edit_page(
    request: Request, product_id: int = Path(ge=1, le=DB_ID_MAX), ok: str = "",
    user: User = Depends(require_onboarded_seller), db: Session = Depends(get_db),
):
    if user.role != "seller":
        raise HTTPException(404)
    store = owner_store(db, user)
    product = db.scalar(
        select(Product).options(joinedload(Product.images), joinedload(Product.category)).where(
            Product.id == product_id, Product.store_id == store.id,
            Product.is_active == True, Product.status != "archived",
        )
    )
    if not product:
        raise HTTPException(404)
    return product_form_page(
        request, db.scalars(select(Category).order_by(Category.id)).all(), product=product,
        notice=SELLER_NOTICES.get(ok),
    )


@app.post("/seller/products/new")
async def product_create(
    request: Request, title: str = Form(...), description: str = Form(""), price_toman: str = Form(...),
    category_id: int = Form(...), sku: str = Form(""), is_available: bool = Form(False),
    status: str = Form("published"), csrf: str = Form(...), images: list[UploadFile] = File(...),
    user: User = Depends(require_onboarded_seller), db: Session = Depends(get_db),
):
    check_csrf(request, csrf)
    if user.role != "seller":
        raise HTTPException(404)
    enforce_rate_limit(db, request, "upload", 30, 3600, identity=str(user.id))
    lock_active_seller(db, user)
    store = owner_store(db, user)
    cats = db.scalars(select(Category)).all()
    if status not in PRODUCT_CREATE_STATUSES:
        return product_form_page(request, cats, error="وضعیت محصول معتبر نیست.")
    try:
        price_value = parse_price_toman(price_toman)
    except ValueError:
        return product_form_page(request, cats, error="اطلاعات محصول یا تعداد تصاویر معتبر نیست.")
    if (
        len(title.strip()) < 1 or len(title) > 160 or len(description) > 5000
        or not valid_category_id(category_id) or not db.get(Category, category_id)
        or not 1 <= len(images) <= 5
    ):
        return product_form_page(request, cats, error="اطلاعات محصول یا تعداد تصاویر معتبر نیست.")
    sku_value = sku.strip() or None
    if len(sku_value or "") > 64:
        return product_form_page(request, cats, error="کد محصول بیش از حد طولانی است.")
    if sku_value and db.scalar(select(Product.id).where(
        Product.store_id == store.id, func.lower(Product.sku) == sku_value.lower()
    )):
        return product_form_page(request, cats, error="این کد محصول قبلاً در فروشگاه استفاده شده است.")
    sub = active_subscription(db, store, commit=False)
    count = active_product_count(db, store.id)
    if effective_plan(sub) == "free" and count >= FREE_PRODUCT_LIMIT:
        db.commit()
        return product_form_page(request, cats, error="در پلن رایگان حداکثر ۱۰ محصول فعال دارید.")
    keys = []
    try:
        for up in images:
            key, size = await run_in_threadpool(save_image, up)
            keys.append((key, size))
        p = Product(
            store_id=store.id, category_id=category_id, title=title.strip(),
            description=description.strip(), price_toman=price_value, sku=sku_value,
            is_available=is_available, status=status,
        )
        db.add(p)
        db.flush()
        for idx, (key, size) in enumerate(keys):
            db.add(ProductImage(product_id=p.id, storage_key=key, size_bytes=size, sort_order=idx))
        db.commit()
    except ValueError as exc:
        db.rollback()
        for key, _ in keys:
            (MEDIA / key).unlink(missing_ok=True)
        return product_form_page(request, cats, error=str(exc))
    except IntegrityError:
        db.rollback()
        for key, _ in keys:
            (MEDIA / key).unlink(missing_ok=True)
        return product_form_page(request, cats, error="اطلاعات محصول تکراری یا نامعتبر است.")
    except Exception:
        db.rollback()
        for key, _ in keys:
            (MEDIA / key).unlink(missing_ok=True)
        raise
    if status == "draft":
        return RedirectResponse("/seller/products?ok=product_draft", 303)
    return RedirectResponse("/seller/products", 303)


@app.post("/seller/products/{product_id}/edit")
async def product_update(
    request: Request, product_id: int = Path(ge=1, le=DB_ID_MAX),
    title: str = Form(...), description: str = Form(""), price_toman: str = Form(...),
    category_id: int = Form(...), sku: str = Form(""), is_available: bool = Form(False),
    csrf: str = Form(...), remove_image_ids: list[int] | None = Form(None),
    images: list[UploadFile] | None = File(None), user: User = Depends(require_onboarded_seller),
    db: Session = Depends(get_db),
):
    check_csrf(request, csrf)
    if user.role != "seller":
        raise HTTPException(404)
    new_uploads = [upload for upload in (images or []) if upload.filename]
    if new_uploads:
        enforce_rate_limit(db, request, "upload", 30, 3600, identity=str(user.id))
    lock_active_seller(db, user)
    store = owner_store(db, user)
    store_id = store.id
    db.scalar(select(Store.id).where(Store.id == store_id).with_for_update())
    product = db.scalar(
        select(Product).options(joinedload(Product.images), joinedload(Product.category)).where(
            Product.id == product_id, Product.store_id == store_id,
            Product.is_active == True, Product.status != "archived",
        )
    )
    if not product:
        raise HTTPException(404)
    cats = db.scalars(select(Category).order_by(Category.id)).all()
    existing = list(product.images)
    remove_ids = set(remove_image_ids or [])
    if not remove_ids.issubset({img.id for img in existing}):
        return product_form_page(request, cats, product=product, error="تصویر انتخاب‌شده برای حذف معتبر نیست.")
    removed_images = [img for img in existing if img.id in remove_ids]
    remaining = [img for img in existing if img.id not in remove_ids]
    try:
        price_value = parse_price_toman(price_toman)
    except ValueError:
        return product_form_page(request, cats, product=product, error="اطلاعات محصول یا تعداد تصاویر معتبر نیست.")
    if (
        len(title.strip()) < 1 or len(title) > 160 or len(description) > 5000
        or not valid_category_id(category_id) or db.get(Category, category_id) is None
        or not 1 <= len(remaining) + len(new_uploads) <= 5
    ):
        return product_form_page(request, cats, product=product, error="اطلاعات محصول یا تعداد تصاویر معتبر نیست.")
    sku_value = sku.strip() or None
    if len(sku_value or "") > 64:
        return product_form_page(request, cats, product=product, error="کد محصول بیش از حد طولانی است.")
    if sku_value and db.scalar(select(Product.id).where(
        Product.store_id == store_id, Product.id != product_id,
        func.lower(Product.sku) == sku_value.lower()
    )):
        return product_form_page(request, cats, product=product, error="این کد محصول قبلاً در فروشگاه استفاده شده است.")
    keys = []
    old_keys = [img.storage_key for img in removed_images]
    try:
        for upload in new_uploads:
            key, size = await run_in_threadpool(save_image, upload)
            keys.append((key, size))
        product.title = title.strip()
        product.description = description.strip()
        product.price_toman = price_value
        product.category_id = category_id
        product.sku = sku_value
        product.is_available = is_available
        product.updated_at = datetime.now(timezone.utc)
        for img in removed_images:
            product.images.remove(img)
        for idx, img in enumerate(product.images):
            img.sort_order = idx
        base_order = len(product.images)
        for idx, (key, size) in enumerate(keys):
            product.images.append(ProductImage(
                storage_key=key, size_bytes=size, sort_order=base_order + idx,
            ))
        db.commit()
    except ValueError as exc:
        db.rollback()
        for key, _ in keys:
            (MEDIA / key).unlink(missing_ok=True)
        current = db.scalar(
            select(Product).options(joinedload(Product.images)).where(
                Product.id == product_id, Product.store_id == store_id,
                Product.is_active == True, Product.status != "archived",
            )
        )
        return product_form_page(request, cats, product=current, error=str(exc))
    except IntegrityError:
        db.rollback()
        for key, _ in keys:
            (MEDIA / key).unlink(missing_ok=True)
        current = db.scalar(
            select(Product).options(joinedload(Product.images)).where(
                Product.id == product_id, Product.store_id == store_id,
                Product.is_active == True, Product.status != "archived",
            )
        )
        return product_form_page(request, cats, product=current, error="اطلاعات محصول تکراری یا نامعتبر است.")
    except Exception:
        db.rollback()
        for key, _ in keys:
            (MEDIA / key).unlink(missing_ok=True)
        raise
    for key in old_keys:
        (MEDIA / key).unlink(missing_ok=True)
    return RedirectResponse("/seller/products?ok=product_updated", 303)


@app.post("/seller/products/{product_id}/delete")
def product_delete(
    request: Request, product_id: int = Path(ge=1, le=DB_ID_MAX), csrf: str = Form(...),
    user: User = Depends(require_onboarded_seller), db: Session = Depends(get_db),
):
    check_csrf(request, csrf)
    if user.role != "seller":
        raise HTTPException(404)
    lock_active_seller(db, user)
    store = owner_store(db, user)
    db.scalar(select(Store.id).where(Store.id == store.id).with_for_update())
    p = db.scalar(
        select(Product).options(joinedload(Product.images)).where(
            Product.id == product_id, Product.store_id == store.id,
            Product.is_active == True, Product.status != "archived",
        )
    )
    if not p:
        raise HTTPException(404)
    keys = [img.storage_key for img in p.images]
    for img in list(p.images):
        db.delete(img)
    p.is_active = False
    p.is_available = False
    p.status = "archived"
    db.commit()
    for key in keys:
        (MEDIA / key).unlink(missing_ok=True)
    return RedirectResponse("/seller/products", 303)


@app.post("/seller/products/{product_id}/publish")
def product_publish(
    request: Request, product_id: int = Path(ge=1, le=DB_ID_MAX), csrf: str = Form(...),
    user: User = Depends(require_onboarded_seller), db: Session = Depends(get_db),
):
    check_csrf(request, csrf)
    if user.role != "seller":
        raise HTTPException(404)
    enforce_rate_limit(db, request, "product-lifecycle", 120, 3600, identity=str(user.id))
    lock_active_seller(db, user)
    store_id = lock_owned_store(db, user)
    product = db.scalar(select(Product).where(
        Product.id == product_id, Product.store_id == store_id, Product.is_active == True
    ))
    if not product:
        raise HTTPException(404)
    if product.status == "archived":
        raise HTTPException(409, "محصول آرشیوشده را ابتدا بازگردانی کنید.")
    if product.status == "published":
        raise HTTPException(409, "محصول قبلاً منتشر شده است.")
    image_count = db.scalar(
        select(func.count(ProductImage.id)).where(ProductImage.product_id == product.id)
    ) or 0
    if image_count < 1:
        raise HTTPException(409, "محصول بدون تصویر قابل انتشار نیست.")
    product.status = "published"
    product.updated_at = datetime.now(timezone.utc)
    db.commit()
    return RedirectResponse("/seller/products?ok=product_published", 303)


@app.post("/seller/products/{product_id}/unpublish")
def product_unpublish(
    request: Request, product_id: int = Path(ge=1, le=DB_ID_MAX), csrf: str = Form(...),
    user: User = Depends(require_onboarded_seller), db: Session = Depends(get_db),
):
    check_csrf(request, csrf)
    if user.role != "seller":
        raise HTTPException(404)
    enforce_rate_limit(db, request, "product-lifecycle", 120, 3600, identity=str(user.id))
    lock_active_seller(db, user)
    store_id = lock_owned_store(db, user)
    product = db.scalar(select(Product).where(
        Product.id == product_id, Product.store_id == store_id, Product.is_active == True
    ))
    if not product:
        raise HTTPException(404)
    if product.status == "archived":
        raise HTTPException(409, "محصول آرشیوشده قابل لغو انتشار نیست.")
    if product.status != "published":
        raise HTTPException(409, "فقط محصول منتشرشده را می‌توان لغو انتشار کرد.")
    product.status = "unpublished"
    product.updated_at = datetime.now(timezone.utc)
    db.commit()
    return RedirectResponse("/seller/products?ok=product_unpublished", 303)


@app.post("/seller/products/{product_id}/archive")
def product_archive(
    request: Request, product_id: int = Path(ge=1, le=DB_ID_MAX), csrf: str = Form(...),
    user: User = Depends(require_onboarded_seller), db: Session = Depends(get_db),
):
    check_csrf(request, csrf)
    if user.role != "seller":
        raise HTTPException(404)
    enforce_rate_limit(db, request, "product-lifecycle", 120, 3600, identity=str(user.id))
    lock_active_seller(db, user)
    store_id = lock_owned_store(db, user)
    product = db.scalar(select(Product).where(
        Product.id == product_id, Product.store_id == store_id, Product.is_active == True
    ))
    if not product:
        raise HTTPException(404)
    if product.status == "archived":
        raise HTTPException(409, "محصول قبلاً آرشیو شده است.")
    product.status = "archived"
    product.updated_at = datetime.now(timezone.utc)
    db.commit()
    return RedirectResponse("/seller/products?ok=product_archived", 303)


@app.post("/seller/products/{product_id}/restore")
def product_restore(
    request: Request, product_id: int = Path(ge=1, le=DB_ID_MAX), csrf: str = Form(...),
    user: User = Depends(require_onboarded_seller), db: Session = Depends(get_db),
):
    check_csrf(request, csrf)
    if user.role != "seller":
        raise HTTPException(404)
    enforce_rate_limit(db, request, "product-lifecycle", 120, 3600, identity=str(user.id))
    lock_active_seller(db, user)
    store_id = lock_owned_store(db, user)
    product = db.scalar(
        select(Product).options(joinedload(Product.images)).where(
            Product.id == product_id, Product.store_id == store_id, Product.is_active == True
        )
    )
    if not product:
        raise HTTPException(404)
    if product.status != "archived":
        raise HTTPException(409, "فقط محصول آرشیوشده قابل بازگردانی است.")
    if not product.images:
        raise HTTPException(409, "محصول بدون تصویر قابل بازگردانی نیست.")
    store = db.get(Store, store_id)
    if not store:
        raise HTTPException(404)
    sub = active_subscription(db, store, commit=False)
    active_count = active_product_count(db, store_id)
    if effective_plan(sub) == "free" and active_count >= FREE_PRODUCT_LIMIT:
        db.commit()
        raise HTTPException(
            409,
            "در پلن رایگان حداکثر ۱۰ محصول فعال دارید؛ برای بازگردانی ابتدا یک محصول را آرشیو یا حذف کنید.",
        )
    product.status = "draft"
    product.updated_at = datetime.now(timezone.utc)
    db.commit()
    return RedirectResponse("/seller/products?ok=product_restored", 303)


@app.post("/seller/products/{product_id}/images/{image_id}/replace")
async def product_image_replace(
    request: Request, product_id: int = Path(ge=1, le=DB_ID_MAX),
    image_id: int = Path(ge=1, le=DB_ID_MAX), image: UploadFile | None = File(None),
    csrf: str = Form(...), user: User = Depends(require_onboarded_seller), db: Session = Depends(get_db),
):
    check_csrf(request, csrf)
    if user.role != "seller":
        raise HTTPException(404)
    enforce_rate_limit(db, request, "product-images", 120, 3600, identity=str(user.id))
    enforce_rate_limit(db, request, "upload", 30, 3600, identity=str(user.id))
    lock_active_seller(db, user)
    store_id = lock_owned_store(db, user)
    product = load_editable_product(db, store_id, product_id)
    if not product:
        raise HTTPException(404)
    target = next((img for img in product.images if img.id == image_id), None)
    if target is None:
        raise HTTPException(404)
    if image is None or not (image.filename or "").strip():
        return product_error_page(
            request, db, store_id, product_id, "فایل تصویر معتبر نیست.", product=product,
        )
    old_key = target.storage_key
    new_key = None
    try:
        new_key, size = await run_in_threadpool(save_image, image)
        target.storage_key = new_key
        target.size_bytes = size
        target.mime_type = "image/webp"
        product.updated_at = datetime.now(timezone.utc)
        db.commit()
    except ValueError as exc:
        db.rollback()
        if new_key:
            (MEDIA / new_key).unlink(missing_ok=True)
        current = load_editable_product(db, store_id, product_id)
        return product_error_page(request, db, store_id, product_id, str(exc), product=current)
    except IntegrityError:
        db.rollback()
        if new_key:
            (MEDIA / new_key).unlink(missing_ok=True)
        current = load_editable_product(db, store_id, product_id)
        return product_error_page(
            request, db, store_id, product_id, "ذخیره تصویر ناموفق بود.", product=current,
        )
    except Exception:
        db.rollback()
        if new_key:
            (MEDIA / new_key).unlink(missing_ok=True)
        raise
    (MEDIA / old_key).unlink(missing_ok=True)
    return RedirectResponse(f"/seller/products/{product_id}/edit?ok=image_replaced", 303)


@app.post("/seller/products/{product_id}/images/{image_id}/remove")
def product_image_remove(
    request: Request, product_id: int = Path(ge=1, le=DB_ID_MAX),
    image_id: int = Path(ge=1, le=DB_ID_MAX), csrf: str = Form(...),
    user: User = Depends(require_onboarded_seller), db: Session = Depends(get_db),
):
    check_csrf(request, csrf)
    if user.role != "seller":
        raise HTTPException(404)
    enforce_rate_limit(db, request, "product-images", 120, 3600, identity=str(user.id))
    lock_active_seller(db, user)
    store_id = lock_owned_store(db, user)
    product = load_editable_product(db, store_id, product_id)
    if not product:
        raise HTTPException(404)
    target = next((img for img in product.images if img.id == image_id), None)
    if target is None:
        raise HTTPException(404)
    if len(product.images) <= 1:
        return product_error_page(
            request, db, store_id, product_id, "حداقل یک تصویر برای محصول لازم است.", product=product,
        )
    old_key = target.storage_key
    remaining = sorted(
        (img for img in product.images if img.id != target.id),
        key=lambda img: (img.sort_order, img.id),
    )
    product.images.remove(target)
    for idx, img in enumerate(remaining):
        img.sort_order = idx
    product.updated_at = datetime.now(timezone.utc)
    try:
        db.commit()
    except Exception:
        db.rollback()
        raise
    (MEDIA / old_key).unlink(missing_ok=True)
    return RedirectResponse(f"/seller/products/{product_id}/edit?ok=image_removed", 303)


@app.post("/seller/products/{product_id}/images/{image_id}/move")
def product_image_move(
    request: Request, product_id: int = Path(ge=1, le=DB_ID_MAX),
    image_id: int = Path(ge=1, le=DB_ID_MAX), direction: str = Form(...),
    csrf: str = Form(...), user: User = Depends(require_onboarded_seller), db: Session = Depends(get_db),
):
    check_csrf(request, csrf)
    if user.role != "seller":
        raise HTTPException(404)
    enforce_rate_limit(db, request, "product-images", 120, 3600, identity=str(user.id))
    if direction not in {"up", "down"}:
        raise HTTPException(400, "جهت جابه‌جایی تصویر معتبر نیست.")
    lock_active_seller(db, user)
    store_id = lock_owned_store(db, user)
    product = load_editable_product(db, store_id, product_id)
    if not product:
        raise HTTPException(404)
    images = sorted(product.images, key=lambda img: (img.sort_order, img.id))
    index = next((i for i, img in enumerate(images) if img.id == image_id), None)
    if index is None:
        raise HTTPException(404)
    new_index = index - 1 if direction == "up" else index + 1
    if not 0 <= new_index < len(images):
        return product_error_page(
            request, db, store_id, product_id,
            "جابه‌جایی تصویر در این موقعیت امکان‌پذیر نیست.", product=product,
        )
    images[index], images[new_index] = images[new_index], images[index]
    for order, img in enumerate(images):
        img.sort_order = order
    product.updated_at = datetime.now(timezone.utc)
    try:
        db.commit()
    except Exception:
        db.rollback()
        raise
    return RedirectResponse(f"/seller/products/{product_id}/edit?ok=image_reordered", 303)


@app.get("/seller/inquiries")
def inbox(
    request: Request, status: str = "", ok: str = "",
    user: User = Depends(require_onboarded_seller), db: Session = Depends(get_db),
):
    if user.role != "seller":
        raise HTTPException(404)
    store = owner_store(db, user)
    q = select(Inquiry).where(Inquiry.store_id == store.id)
    if status in {"new", "answered", "resolved"}:
        q = q.where(Inquiry.status == status)
    items = db.scalars(q.order_by(Inquiry.created_at.desc())).all()
    return page(
        request, "seller/inquiries.html", items=items, status=status,
        notice=SELLER_NOTICES.get(ok),
    )


@app.post("/seller/inquiries/{inquiry_id}")
def inquiry_update(
    request: Request, inquiry_id: int = Path(ge=1, le=DB_ID_MAX), status: str = Form(...),
    seller_note: str = Form(""), csrf: str = Form(...), user: User = Depends(require_onboarded_seller),
    db: Session = Depends(get_db),
):
    check_csrf(request, csrf)
    if user.role != "seller":
        raise HTTPException(404)
    lock_active_seller(db, user)
    store = owner_store(db, user)
    item = db.scalar(select(Inquiry).where(Inquiry.id == inquiry_id, Inquiry.store_id == store.id))
    if not item or status not in {"new", "answered", "resolved"} or len(seller_note) > 2000:
        raise HTTPException(400)
    item.status = status
    item.seller_note = seller_note.strip() or None
    db.commit()
    return RedirectResponse("/seller/inquiries?ok=inquiry_updated", 303)


@app.get("/catalog")
def catalog(
    request: Request, q: str = "", category: str = "", availability: str = "",
    min_price: str = "", max_price: str = "", sort: str = "newest", page_num: int = 1,
    db: Session = Depends(get_db),
):
    q = q.strip()[:MAX_SEARCH_LENGTH]
    category = category.strip()[:40]
    availability = availability if availability in {"available", "unavailable"} else ""
    sort = sort if sort in PRODUCT_SORTS else "newest"
    min_price_filter = parse_optional_price(min_price)
    max_price_filter = parse_optional_price(max_price)
    query = select(Product).join(Store).join(User, User.id == Store.owner_user_id).options(
        joinedload(Product.images), joinedload(Product.store), joinedload(Product.category)
    ).where(
        *public_product_filters(), *public_store_filters(),
    )
    if q:
        query = query.where(or_(
            Product.title.ilike(f"%{q}%"), Product.description.ilike(f"%{q}%")
        ))
    if category:
        query = query.join(Category, Product.category_id == Category.id).where(Category.slug == category)
    if availability == "available":
        query = query.where(Product.is_available == True)
    if availability == "unavailable":
        query = query.where(Product.is_available == False)
    if min_price_filter is not None:
        query = query.where(Product.price_toman >= min_price_filter)
    if max_price_filter is not None:
        query = query.where(Product.price_toman <= max_price_filter)
    total = db.scalar(
        query.order_by(None).with_only_columns(
            func.count(Product.id), maintain_column_froms=True
        )
    ) or 0
    pages = max(1, (total + PRODUCT_PAGE_SIZE - 1) // PRODUCT_PAGE_SIZE)
    page_num = max(1, min(page_num, pages))
    items = db.scalars(
        query.order_by(*product_order_by(sort))
        .offset((page_num - 1) * PRODUCT_PAGE_SIZE).limit(PRODUCT_PAGE_SIZE)
    ).unique().all()
    cats = db.scalars(select(Category).order_by(Category.id)).all()
    pagination_query = urlencode({
        key: value for key, value in {
            "q": q, "category": category, "availability": availability,
            "min_price": "" if min_price_filter is None else min_price_filter,
            "max_price": "" if max_price_filter is None else max_price_filter,
            "sort": "" if sort == "newest" else sort,
        }.items() if value not in ("", None)
    })
    active_filters = bool(
        q or category or availability or min_price_filter is not None
        or max_price_filter is not None or sort != "newest"
    )
    category_name = next((c.name_fa for c in cats if c.slug == category), None)
    page_suffix = f" — صفحه {format_number(page_num)}" if page_num > 1 else ""
    if q:
        title = f"جست‌وجو برای «{clean_meta_text(q, limit=60)}»{page_suffix} | کاتالوگ شلف"
        description = f"نتایج جست‌وجو برای «{q}» در کاتالوگ شلف؛ {format_number(total)} محصول یافت شد."
    elif category_name:
        title = f"{category_name}{page_suffix} | کاتالوگ شلف"
        description = f"محصولات دسته‌بندی {category_name} در فروشگاه‌های فعال شلف؛ قیمت‌ها، موجودی و راه‌های تماس."
    else:
        title = f"کاتالوگ محصولات{page_suffix} | شلف"
        description = "محصولات فروشگاه‌های فعال در شلف را بر اساس دسته‌بندی، موجودی و قیمت مرور کنید."
    if active_filters:
        canonical_path = "/catalog"
        robots = "noindex, follow"
        prev_path = next_path = None
    else:
        canonical_path = "/catalog" if page_num == 1 else f"/catalog?page_num={page_num}"
        robots = "index, follow"
        prev_path = None if page_num == 1 else (
            "/catalog" if page_num == 2 else f"/catalog?page_num={page_num - 1}"
        )
        next_path = f"/catalog?page_num={page_num + 1}" if page_num < pages else None
    return page(
        request, "public/catalog.html", products=items, q=q, categories=cats, category=category,
        availability=availability, min_price=min_price_filter, max_price=max_price_filter,
        sort=sort, active_filters=active_filters, total=total,
        page_num=page_num, pages=pages, pagination_query=pagination_query,
        seo=page_seo(
            title=title, description=description, path=canonical_path, robots=robots,
            prev_path=prev_path, next_path=next_path,
        ),
    )


@app.get("/media/{key}")
def media(request: Request, key: str, db: Session = Depends(get_db)):
    if not re.fullmatch(r"[a-f0-9]{48}\.webp", key):
        raise HTTPException(404)
    path = MEDIA / key
    if not path.is_file():
        raise HTTPException(404)
    requester = getattr(request.state, "user", None)
    if requester is not None and requester.role == "admin":
        return FileResponse(path, media_type="image/webp", headers={"Cache-Control": "no-store"})
    allowed = False
    public_asset = False
    product_image = db.execute(
        select(
            Store.owner_user_id, Product.is_active, Product.status, Store.is_public, Store.is_published,
            Store.onboarding_completed_at, User.is_active,
        ).select_from(ProductImage)
        .join(Product, Product.id == ProductImage.product_id)
        .join(Store, Store.id == Product.store_id)
        .join(User, User.id == Store.owner_user_id)
        .where(ProductImage.storage_key == key)
    ).first()
    if product_image is not None:
        (
            owner_id, product_active, product_status, store_public, store_published,
            onboarded, owner_active,
        ) = product_image
        if requester is not None and requester.role == "seller" and requester.id == owner_id:
            allowed = True
        elif (
            product_active and product_status == "published" and store_public
            and store_published and onboarded is not None and owner_active
        ):
            allowed = True
            public_asset = True
    else:
        store_asset = db.execute(
            select(
                Store.owner_user_id, Store.is_public, Store.is_published,
                Store.onboarding_completed_at, User.is_active,
            ).select_from(Store).join(User, User.id == Store.owner_user_id)
            .where(or_(Store.logo_key == key, Store.cover_key == key))
        ).first()
        if store_asset is not None:
            owner_id, store_public, store_published, onboarded, owner_active = store_asset
            if requester is not None and requester.role == "seller" and requester.id == owner_id:
                allowed = True
            elif store_public and store_published and onboarded is not None and owner_active:
                allowed = True
                public_asset = True
    if not allowed:
        raise HTTPException(404)
    cache = "private, max-age=3600" if public_asset and (requester is None or requester.role != "seller") else "no-store"
    return FileResponse(path, media_type="image/webp", headers={"Cache-Control": cache})


@app.get("/admin")
def admin_home(request: Request, ok: str = "", user: User = Depends(require_admin), db: Session = Depends(get_db)):
    now = datetime.now(timezone.utc)
    pro_filter = (
        Subscription.status == "active", Subscription.plan == "pro",
        or_(Subscription.ends_at.is_(None), Subscription.ends_at > now),
    )
    total_stores = db.scalar(select(func.count(Store.id))) or 0
    public_stores = db.scalar(
        select(func.count(Store.id)).join(User, User.id == Store.owner_user_id).where(*public_store_filters())
    ) or 0
    pending_stores = db.scalar(
        select(func.count(Store.id)).where(Store.onboarding_completed_at.is_(None))
    ) or 0
    total_sellers = db.scalar(select(func.count(User.id)).where(User.role == "seller")) or 0
    active_sellers = db.scalar(
        select(func.count(User.id)).where(User.role == "seller", User.is_active == True)
    ) or 0
    active_pro = db.scalar(select(func.count(Subscription.id)).where(*pro_filter)) or 0
    expired_pro = count_expired_pro_stores(db, now)
    pending_subscription_requests = db.scalar(
        select(func.count(SubscriptionRequest.id)).where(SubscriptionRequest.status == "pending")
    ) or 0
    active_products = db.scalar(
        select(func.count(Product.id)).where(Product.is_active == True, Product.status != "archived")
    ) or 0
    total_inquiries = db.scalar(select(func.count(Inquiry.id))) or 0
    new_inquiries = db.scalar(
        select(func.count(Inquiry.id)).where(Inquiry.status == "new")
    ) or 0
    recent_stores = db.scalars(
        select(Store).options(joinedload(Store.owner)).order_by(Store.created_at.desc()).limit(5)
    ).all()
    recent_ids = [s.id for s in recent_stores]
    subs = {}
    if recent_ids:
        for sub in db.scalars(select(Subscription).where(
            Subscription.store_id.in_(recent_ids), Subscription.status == "active"
        )).all():
            subs[sub.store_id] = sub
    recent_cards = [{
        "store": s,
        "pro": subscription_is_pro(subs.get(s.id), now),
        "public": bool(s.is_public and s.is_published and s.onboarding_completed_at and s.owner.is_active),
    } for s in recent_stores]
    log_rows = db.execute(
        select(AuditLog, User).outerjoin(User, User.id == AuditLog.actor_user_id)
        .order_by(AuditLog.created_at.desc(), AuditLog.id.desc()).limit(8)
    ).all()
    recent_logs = [{"log": log, "actor": actor} for log, actor in log_rows]
    stats = {
        "total_stores": total_stores, "public_stores": public_stores, "pending_stores": pending_stores,
        "total_sellers": total_sellers, "active_sellers": active_sellers, "active_pro": active_pro,
        "expired_pro": expired_pro, "pending_subscription_requests": pending_subscription_requests,
        "free_stores": max(total_stores - active_pro, 0), "active_products": active_products,
        "total_inquiries": total_inquiries, "new_inquiries": new_inquiries,
    }
    return page(
        request, "admin/index.html", stats=stats, recent_cards=recent_cards,
        recent_logs=recent_logs, action_labels=AUDIT_LABELS, notice=ADMIN_NOTICES.get(ok),
    )


@app.get("/admin/stores")
def admin_stores(
    request: Request, q: str = "", plan: str = "", visibility: str = "", onboarding: str = "",
    page_num: int = 1, ok: str = "", user: User = Depends(require_admin), db: Session = Depends(get_db),
):
    now = datetime.now(timezone.utc)
    q = q.strip()[:MAX_SEARCH_LENGTH]
    plan = plan if plan in {"free", "pro", "expired"} else ""
    visibility = visibility if visibility in {"public", "hidden"} else ""
    onboarding = onboarding if onboarding in {"done", "pending"} else ""
    conditions = []
    if q:
        like = f"%{q}%"
        conditions.append(or_(
            Store.name.ilike(like), Store.slug.ilike(like), User.full_name.ilike(like),
            User.instagram_handle.ilike(like), User.email.ilike(like),
        ))
    pro_store_ids = pro_store_id_subquery(now)
    if plan == "pro":
        conditions.append(Store.id.in_(pro_store_ids))
    elif plan == "free":
        conditions.append(Store.id.not_in(pro_store_ids))
    elif plan == "expired":
        conditions.append(and_(
            Store.id.in_(expired_pro_store_id_subquery(now)),
            Store.id.not_in(pro_store_ids),
        ))
    if visibility == "public":
        conditions.append(and_(
            Store.is_public == True, Store.is_published == True,
            Store.onboarding_completed_at.is_not(None), User.is_active == True,
        ))
    elif visibility == "hidden":
        conditions.append(or_(
            Store.is_public == False, Store.is_published == False,
            Store.onboarding_completed_at.is_(None), User.is_active == False,
        ))
    if onboarding == "done":
        conditions.append(Store.onboarding_completed_at.is_not(None))
    elif onboarding == "pending":
        conditions.append(Store.onboarding_completed_at.is_(None))

    total = db.scalar(
        select(func.count(Store.id)).select_from(Store).join(User, User.id == Store.owner_user_id)
        .where(*conditions)
    ) or 0
    page_size = 12
    pages = max(1, (total + page_size - 1) // page_size)
    page_num = max(1, min(page_num, pages))
    stores = db.scalars(
        select(Store).join(User, User.id == Store.owner_user_id)
        .options(joinedload(Store.owner)).where(*conditions)
        .order_by(Store.created_at.desc()).offset((page_num - 1) * page_size).limit(page_size)
    ).all()
    ids = [s.id for s in stores]
    subs = {}
    prod_counts = {}
    inq_counts = {}
    expired_pro_ids: set[int] = set()
    if ids:
        for sub in db.scalars(select(Subscription).where(
            Subscription.store_id.in_(ids), Subscription.status == "active"
        )).all():
            subs[sub.store_id] = sub
        expired_pro_ids = set(db.scalars(
            select(Store.id).where(
                Store.id.in_(ids),
                Store.id.in_(expired_pro_store_id_subquery(now)),
                Store.id.not_in(pro_store_id_subquery(now)),
            )
        ).all())
        prod_counts = {
            store_id: count for store_id, count in db.execute(
                select(Product.store_id, func.count(Product.id)).where(
                    Product.store_id.in_(ids), Product.is_active == True, Product.status != "archived"
                ).group_by(Product.store_id)
            ).all()
        }
        for store_id, total_count, new_count in db.execute(
            select(Inquiry.store_id, func.count(Inquiry.id), func.count(Inquiry.id).filter(Inquiry.status == "new"))
            .where(Inquiry.store_id.in_(ids)).group_by(Inquiry.store_id)
        ).all():
            inq_counts[store_id] = (total_count, new_count)

    cards = []
    for store in stores:
        sub = subs.get(store.id)
        is_pro = subscription_is_pro(sub, now)
        inq_total, inq_new = inq_counts.get(store.id, (0, 0))
        ends_label = None
        if is_pro and sub is not None:
            ends_label = format_jalali_date(sub.ends_at) if sub.ends_at else "نامحدود"
        cards.append({
            "store": store, "sub": sub, "pro": is_pro, "expired_pro": store.id in expired_pro_ids,
            "ends_label": ends_label,
            "ends_input": ends_at_input(sub, now), "products": prod_counts.get(store.id, 0),
            "inquiries": inq_total, "new_inquiries": inq_new,
            "owner_active": store.owner.is_active,
            "onboarded": store.onboarding_completed_at is not None,
            "published": bool(store.is_published),
            "public": bool(
                store.is_public and store.is_published and store.onboarding_completed_at and store.owner.is_active
            ),
        })
    pagination_query = urlencode({
        "q": q, "plan": plan, "visibility": visibility, "onboarding": onboarding,
    })
    return page(
        request, "admin/stores.html", cards=cards, q=q, plan=plan, visibility=visibility,
        onboarding=onboarding, page_num=page_num, pages=pages, total=total,
        pagination_query=pagination_query, notice=ADMIN_NOTICES.get(ok),
    )


@app.get("/admin/stores/{store_id}")
def admin_store_detail(
    request: Request, store_id: int = Path(ge=1, le=DB_ID_MAX), ok: str = "",
    user: User = Depends(require_admin), db: Session = Depends(get_db),
):
    store = db.scalar(select(Store).options(joinedload(Store.owner)).where(Store.id == store_id))
    if not store:
        raise HTTPException(404)
    now = datetime.now(timezone.utc)
    subscriptions = db.scalars(
        select(Subscription).where(Subscription.store_id == store.id).order_by(Subscription.id.desc())
    ).all()
    current_sub = next((sub for sub in subscriptions if sub.status == "active"), None)
    is_pro = subscription_is_pro(current_sub, now)
    last_pro_sub = next((sub for sub in subscriptions if sub.plan == "pro"), None)
    expired_pro = bool(
        not is_pro and last_pro_sub is not None and last_pro_sub.ends_at is not None
        and as_utc(last_pro_sub.ends_at) <= now
    )
    requests = db.scalars(
        select(SubscriptionRequest).where(SubscriptionRequest.store_id == store.id)
        .order_by(SubscriptionRequest.created_at.desc(), SubscriptionRequest.id.desc()).limit(50)
    ).all()
    products = db.scalars(
        select(Product).options(joinedload(Product.images), joinedload(Product.category))
        .where(Product.store_id == store.id).order_by(Product.created_at.desc())
    ).unique().all()
    active_products = sum(
        1 for p in products if p.is_active and p.status != "archived"
    )
    inquiry_counts = {"new": 0, "answered": 0, "resolved": 0}
    for status_value, count_value in db.execute(
        select(Inquiry.status, func.count(Inquiry.id)).where(Inquiry.store_id == store.id).group_by(Inquiry.status)
    ).all():
        if status_value in inquiry_counts:
            inquiry_counts[status_value] = count_value
    log_conditions = [
        and_(AuditLog.entity_type == "store", AuditLog.entity_id == str(store.id)),
        and_(AuditLog.entity_type == "user", AuditLog.entity_id == str(store.owner_user_id)),
    ]
    if requests:
        log_conditions.append(and_(
            AuditLog.entity_type == "subscription_request",
            AuditLog.entity_id.in_([str(r.id) for r in requests]),
        ))
    log_rows = db.execute(
        select(AuditLog, User).outerjoin(User, User.id == AuditLog.actor_user_id).where(or_(*log_conditions))
        .order_by(AuditLog.created_at.desc(), AuditLog.id.desc()).limit(12)
    ).all()
    logs = [{"log": log, "actor": actor} for log, actor in log_rows]
    ends_label = None
    if is_pro:
        if current_sub is not None and current_sub.ends_at is not None:
            ends_label = format_jalali_datetime(current_sub.ends_at)
        else:
            ends_label = "نامحدود"
    expired_end_label = None
    if expired_pro and last_pro_sub is not None and last_pro_sub.ends_at is not None:
        expired_end_label = format_jalali_datetime(last_pro_sub.ends_at)
    return page(
        request, "admin/store_detail.html", store=store, owner_active=store.owner.is_active,
        onboarded=store.onboarding_completed_at is not None,
        published=bool(store.is_published),
        public=bool(
            store.is_public and store.is_published and store.onboarding_completed_at and store.owner.is_active
        ),
        current_sub=current_sub, is_pro=is_pro, expired_pro=expired_pro,
        last_pro_sub=last_pro_sub, subscriptions=subscriptions, requests=requests,
        ends_label=ends_label, expired_end_label=expired_end_label,
        remaining_days=remaining_subscription_days(current_sub, now),
        ends_input=ends_at_input(current_sub, now), products=products,
        active_products=active_products, inquiry_counts=inquiry_counts,
        inquiry_total=sum(inquiry_counts.values()), logs=logs, action_labels=AUDIT_LABELS,
        notice=ADMIN_NOTICES.get(ok),
    )


@app.post("/admin/stores/{store_id}/plan/confirm")
def admin_plan_confirm(
    request: Request, store_id: int = Path(ge=1, le=DB_ID_MAX), plan: str = Form(...),
    ends_at: str = Form(""), duration_days: str = Form(""), csrf: str = Form(...),
    next_url: str = Form("", alias="next"), user: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    check_csrf(request, csrf)
    enforce_rate_limit(db, request, "admin-subscription", 120, 3600, identity=str(user.id))
    store = db.scalar(select(Store).options(joinedload(Store.owner)).where(Store.id == store_id))
    if not store:
        raise HTTPException(404)
    now = datetime.now(timezone.utc)
    try:
        change = parse_plan_change(plan, ends_at, duration_days, now)
        preview = preview_subscription_change(db, store.id, change, now)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    return page(
        request, "admin/confirm_plan.html", store=store, change=change, preview=preview,
        next_path=admin_next(next_url, f"/admin/stores/{store_id}"),
        ends_at_value=(change["ends_at"].strftime("%Y-%m-%dT%H:%M") if change["ends_at"] else ""),
    )


@app.post("/admin/stores/{store_id}/plan")
def admin_plan(
    request: Request, store_id: int = Path(ge=1, le=DB_ID_MAX), plan: str = Form(...),
    ends_at: str = Form(""), duration_days: str = Form(""), csrf: str = Form(...),
    next_url: str = Form("", alias="next"), user: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    check_csrf(request, csrf)
    enforce_rate_limit(db, request, "admin-subscription", 120, 3600, identity=str(user.id))
    now = datetime.now(timezone.utc)
    try:
        change = parse_plan_change(plan, ends_at, duration_days, now)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    store = db.scalar(select(Store).where(Store.id == store_id).with_for_update())
    if not store:
        raise HTTPException(404)
    try:
        if change["plan"] == "free":
            apply_free_subscription(db, store, now=now)
        else:
            apply_pro_subscription(
                db, store, duration_days=change["duration_days"],
                ends_at=change["ends_at"], now=now,
            )
    except ValueError as exc:
        db.rollback()
        raise HTTPException(400, str(exc))
    db.add(AuditLog(
        actor_user_id=user.id, action="subscription.changed",
        entity_type="store", entity_id=str(store.id),
    ))
    db.commit()
    target = admin_next(next_url, "")
    if target:
        return RedirectResponse(f"{target}?ok=plan", 303)
    return RedirectResponse("/admin", 303)


@app.post("/admin/stores/{store_id}/visibility")
def admin_store_visibility(
    request: Request, store_id: int = Path(ge=1, le=DB_ID_MAX), action: str = Form(...),
    csrf: str = Form(...), next_url: str = Form("", alias="next"),
    user: User = Depends(require_admin), db: Session = Depends(get_db),
):
    check_csrf(request, csrf)
    if action not in {"show", "hide"}:
        raise HTTPException(400)
    owner_id = db.scalar(select(Store.owner_user_id).where(Store.id == store_id))
    if owner_id is None:
        raise HTTPException(404)
    owner = db.scalar(select(User).where(User.id == owner_id).with_for_update())
    store = db.scalar(select(Store).where(Store.id == store_id).with_for_update())
    if not store:
        raise HTTPException(404)
    desired = action == "show"
    if desired:
        if not store.onboarding_completed_at:
            raise HTTPException(409, "فروشگاه هنوز مرحله راه‌اندازی را کامل نکرده است.")
        if not owner or not owner.is_active:
            raise HTTPException(409, "حساب مالک غیرفعال است؛ ابتدا حساب را فعال کنید.")
    if store.is_public != desired:
        store.is_public = desired
        db.add(AuditLog(
            actor_user_id=user.id, action="store.visibility_changed",
            entity_type="store", entity_id=str(store.id),
        ))
    db.commit()
    target = admin_next(next_url, "/admin/stores")
    return RedirectResponse(f"{target}?ok=visibility", 303)


@app.get("/admin/subscriptions")
def admin_subscriptions(
    request: Request, status: str = "", kind: str = "", q: str = "", page_num: int = 1,
    ok: str = "", user: User = Depends(require_admin), db: Session = Depends(get_db),
):
    now = datetime.now(timezone.utc)
    q = q.strip()[:MAX_SEARCH_LENGTH]
    status = status if status in {"pending", "approved", "rejected", "cancelled"} else ""
    kind = kind if kind in {"upgrade", "renewal"} else ""
    conditions = []
    if q:
        like = f"%{q}%"
        conditions.append(or_(
            Store.name.ilike(like), Store.slug.ilike(like), User.full_name.ilike(like),
            User.instagram_handle.ilike(like), User.email.ilike(like),
        ))
    if status:
        conditions.append(SubscriptionRequest.status == status)
    if kind:
        conditions.append(SubscriptionRequest.kind == kind)
    total = db.scalar(
        select(func.count(SubscriptionRequest.id))
        .select_from(SubscriptionRequest)
        .join(Store, Store.id == SubscriptionRequest.store_id)
        .join(User, User.id == Store.owner_user_id)
        .where(*conditions)
    ) or 0
    page_size = 20
    pages = max(1, (total + page_size - 1) // page_size)
    page_num = max(1, min(page_num, pages))
    rows = db.execute(
        select(SubscriptionRequest, Store, User)
        .join(Store, Store.id == SubscriptionRequest.store_id)
        .join(User, User.id == Store.owner_user_id)
        .where(*conditions)
        .order_by(SubscriptionRequest.created_at.desc(), SubscriptionRequest.id.desc())
        .offset((page_num - 1) * page_size).limit(page_size)
    ).all()
    items = [{"req": sub_req, "store": store, "owner": owner} for sub_req, store, owner in rows]
    status_counts = {
        value: count for value, count in db.execute(
            select(SubscriptionRequest.status, func.count(SubscriptionRequest.id))
            .group_by(SubscriptionRequest.status)
        ).all()
    }
    expired_count = count_expired_pro_stores(db, now)
    expired_rows = db.execute(
        select(Store, User, func.max(Subscription.ends_at))
        .join(User, User.id == Store.owner_user_id)
        .join(Subscription, Subscription.store_id == Store.id)
        .where(
            Store.id.in_(expired_pro_store_id_subquery(now)),
            Store.id.not_in(pro_store_id_subquery(now)),
            Subscription.plan == "pro",
            Subscription.ends_at.is_not(None),
            Subscription.ends_at <= now,
        )
        .group_by(Store.id, User.id)
        .order_by(func.max(Subscription.ends_at).desc())
        .limit(12)
    ).all()
    expired_stores = [
        {"store": store, "owner": owner, "ended_at": ended_at}
        for store, owner, ended_at in expired_rows
    ]
    pagination_query = urlencode({"status": status, "kind": kind, "q": q})
    return page(
        request, "admin/subscriptions.html", items=items, status=status, kind=kind, q=q,
        status_counts=status_counts, total=total, page_num=page_num, pages=pages,
        pagination_query=pagination_query, expired_count=expired_count,
        expired_stores=expired_stores, now=now, notice=ADMIN_NOTICES.get(ok),
    )


@app.get("/admin/subscriptions/requests/{request_id}")
def admin_subscription_request_detail(
    request: Request, request_id: int = Path(ge=1, le=DB_ID_MAX), ok: str = "",
    user: User = Depends(require_admin), db: Session = Depends(get_db),
):
    sub_req = db.scalar(
        select(SubscriptionRequest)
        .options(
            joinedload(SubscriptionRequest.store).joinedload(Store.owner),
            joinedload(SubscriptionRequest.reviewed_by),
        )
        .where(SubscriptionRequest.id == request_id)
    )
    if not sub_req or not sub_req.store:
        raise HTTPException(404)
    now = datetime.now(timezone.utc)
    store = sub_req.store
    subscriptions = db.scalars(
        select(Subscription).where(Subscription.store_id == store.id)
        .order_by(Subscription.id.desc()).limit(20)
    ).all()
    current_sub = next((sub for sub in subscriptions if sub.status == "active"), None)
    is_pro = subscription_is_pro(current_sub, now)
    last_pro_sub = next((sub for sub in subscriptions if sub.plan == "pro"), None)
    expired_pro = bool(
        not is_pro and last_pro_sub is not None and last_pro_sub.ends_at is not None
        and as_utc(last_pro_sub.ends_at) <= now
    )
    log_rows = db.execute(
        select(AuditLog, User).outerjoin(User, User.id == AuditLog.actor_user_id)
        .where(
            AuditLog.entity_type == "subscription_request",
            AuditLog.entity_id == str(sub_req.id),
        )
        .order_by(AuditLog.created_at.desc(), AuditLog.id.desc()).limit(20)
    ).all()
    logs = [{"log": log, "actor": actor} for log, actor in log_rows]
    return page(
        request, "admin/subscription_request.html", sub_req=sub_req, store=store,
        owner=store.owner, subscriptions=subscriptions, current_sub=current_sub,
        is_pro=is_pro, expired_pro=expired_pro, last_pro_sub=last_pro_sub,
        usage=active_product_count(db, store.id), logs=logs, action_labels=AUDIT_LABELS,
        now=now, notice=ADMIN_NOTICES.get(ok),
    )


@app.post("/admin/subscriptions/requests/{request_id}/confirm")
def admin_subscription_request_confirm(
    request: Request, request_id: int = Path(ge=1, le=DB_ID_MAX), decision: str = Form(...),
    duration_days: str = Form("30"), admin_note: str = Form(""), csrf: str = Form(...),
    next_url: str = Form("", alias="next"), user: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    check_csrf(request, csrf)
    enforce_rate_limit(db, request, "admin-subscription", 120, 3600, identity=str(user.id))
    if decision not in {"approve", "reject"}:
        raise HTTPException(400)
    try:
        note = normalize_subscription_note(admin_note)
        days = parse_duration_days(duration_days) if decision == "approve" else None
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    if decision == "approve" and days is None:
        days = PRO_DEFAULT_DURATION_DAYS
    sub_req = db.scalar(
        select(SubscriptionRequest)
        .options(joinedload(SubscriptionRequest.store).joinedload(Store.owner))
        .where(SubscriptionRequest.id == request_id)
    )
    if not sub_req or not sub_req.store:
        raise HTTPException(404)
    if sub_req.status != "pending":
        raise HTTPException(409, "فقط درخواست در انتظار بررسی قابل بازبینی است.")
    now = datetime.now(timezone.utc)
    preview = None
    if decision == "approve":
        preview = preview_subscription_change(
            db, sub_req.store_id, {"plan": "pro", "duration_days": days, "ends_at": None}, now,
        )
    return page(
        request, "admin/confirm_request.html", sub_req=sub_req, store=sub_req.store,
        owner=sub_req.store.owner, decision=decision, duration_days=days,
        admin_note=note or "", preview=preview,
        next_path=admin_next(next_url, f"/admin/subscriptions/requests/{request_id}"),
    )


@app.post("/admin/subscriptions/requests/{request_id}/approve")
def admin_subscription_request_approve(
    request: Request, request_id: int = Path(ge=1, le=DB_ID_MAX),
    duration_days: str = Form("30"), admin_note: str = Form(""), csrf: str = Form(...),
    next_url: str = Form("", alias="next"), user: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    check_csrf(request, csrf)
    enforce_rate_limit(db, request, "admin-subscription", 120, 3600, identity=str(user.id))
    try:
        note = normalize_subscription_note(admin_note)
        days = parse_duration_days(duration_days)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    if days is None:
        days = PRO_DEFAULT_DURATION_DAYS
    store_id = db.scalar(
        select(SubscriptionRequest.store_id).where(SubscriptionRequest.id == request_id)
    )
    if store_id is None:
        raise HTTPException(404)
    store = db.scalar(select(Store).where(Store.id == store_id).with_for_update())
    if not store:
        raise HTTPException(404)
    sub_req = db.scalar(
        select(SubscriptionRequest).where(
            SubscriptionRequest.id == request_id, SubscriptionRequest.store_id == store.id
        ).with_for_update()
    )
    if not sub_req:
        raise HTTPException(404)
    if sub_req.status != "pending":
        raise HTTPException(409, "فقط درخواست در انتظار بررسی قابل تأیید است.")
    now = datetime.now(timezone.utc)
    try:
        apply_pro_subscription(db, store, duration_days=days, now=now)
    except ValueError as exc:
        db.rollback()
        raise HTTPException(400, str(exc))
    sub_req.status = "approved"
    sub_req.admin_note = note
    sub_req.reviewed_by_user_id = user.id
    sub_req.reviewed_at = now
    db.add(AuditLog(
        actor_user_id=user.id, action="subscription.request_approved",
        entity_type="subscription_request", entity_id=str(sub_req.id),
    ))
    db.add(AuditLog(
        actor_user_id=user.id, action="subscription.changed",
        entity_type="store", entity_id=str(store.id),
    ))
    db.commit()
    target = admin_next(next_url, f"/admin/subscriptions/requests/{request_id}")
    return RedirectResponse(f"{target}?ok=request_approved", 303)


@app.post("/admin/subscriptions/requests/{request_id}/reject")
def admin_subscription_request_reject(
    request: Request, request_id: int = Path(ge=1, le=DB_ID_MAX),
    admin_note: str = Form(""), csrf: str = Form(...),
    next_url: str = Form("", alias="next"), user: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    check_csrf(request, csrf)
    enforce_rate_limit(db, request, "admin-subscription", 120, 3600, identity=str(user.id))
    try:
        note = normalize_subscription_note(admin_note)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    store_id = db.scalar(
        select(SubscriptionRequest.store_id).where(SubscriptionRequest.id == request_id)
    )
    if store_id is None:
        raise HTTPException(404)
    store = db.scalar(select(Store).where(Store.id == store_id).with_for_update())
    if not store:
        raise HTTPException(404)
    sub_req = db.scalar(
        select(SubscriptionRequest).where(
            SubscriptionRequest.id == request_id, SubscriptionRequest.store_id == store.id
        ).with_for_update()
    )
    if not sub_req:
        raise HTTPException(404)
    if sub_req.status != "pending":
        raise HTTPException(409, "فقط درخواست در انتظار بررسی قابل رد است.")
    now = datetime.now(timezone.utc)
    sub_req.status = "rejected"
    sub_req.admin_note = note
    sub_req.reviewed_by_user_id = user.id
    sub_req.reviewed_at = now
    db.add(AuditLog(
        actor_user_id=user.id, action="subscription.request_rejected",
        entity_type="subscription_request", entity_id=str(sub_req.id),
    ))
    db.commit()
    target = admin_next(next_url, f"/admin/subscriptions/requests/{request_id}")
    return RedirectResponse(f"{target}?ok=request_rejected", 303)


@app.post("/admin/subscriptions/requests/{request_id}/note")
def admin_subscription_request_note(
    request: Request, request_id: int = Path(ge=1, le=DB_ID_MAX),
    admin_note: str = Form(""), csrf: str = Form(...),
    next_url: str = Form("", alias="next"), user: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    check_csrf(request, csrf)
    enforce_rate_limit(db, request, "admin-subscription", 120, 3600, identity=str(user.id))
    try:
        note = normalize_subscription_note(admin_note)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    store_id = db.scalar(
        select(SubscriptionRequest.store_id).where(SubscriptionRequest.id == request_id)
    )
    if store_id is None:
        raise HTTPException(404)
    store = db.scalar(select(Store).where(Store.id == store_id).with_for_update())
    if not store:
        raise HTTPException(404)
    sub_req = db.scalar(
        select(SubscriptionRequest).where(
            SubscriptionRequest.id == request_id, SubscriptionRequest.store_id == store.id
        ).with_for_update()
    )
    if not sub_req:
        raise HTTPException(404)
    sub_req.admin_note = note
    db.add(AuditLog(
        actor_user_id=user.id, action="subscription.request_noted",
        entity_type="subscription_request", entity_id=str(sub_req.id),
    ))
    db.commit()
    target = admin_next(next_url, f"/admin/subscriptions/requests/{request_id}")
    return RedirectResponse(f"{target}?ok=request_noted", 303)


@app.get("/admin/users")
def admin_users(
    request: Request, q: str = "", role: str = "", status: str = "", page_num: int = 1,
    ok: str = "", user: User = Depends(require_admin), db: Session = Depends(get_db),
):
    q = q.strip()[:MAX_SEARCH_LENGTH]
    role = role if role in {"seller", "admin"} else ""
    status = status if status in {"active", "disabled"} else ""
    conditions = []
    if q:
        like = f"%{q}%"
        conditions.append(or_(
            User.full_name.ilike(like), User.instagram_handle.ilike(like), User.email.ilike(like),
        ))
    if role:
        conditions.append(User.role == role)
    if status == "active":
        conditions.append(User.is_active == True)
    elif status == "disabled":
        conditions.append(User.is_active == False)
    total = db.scalar(select(func.count(User.id)).where(*conditions)) or 0
    page_size = 20
    pages = max(1, (total + page_size - 1) // page_size)
    page_num = max(1, min(page_num, pages))
    users = db.scalars(
        select(User).options(joinedload(User.store)).where(*conditions)
        .order_by(User.created_at.desc(), User.id.desc())
        .offset((page_num - 1) * page_size).limit(page_size)
    ).all()
    pagination_query = urlencode({"q": q, "role": role, "status": status})
    return page(
        request, "admin/users.html", users=users, q=q, role=role, status=status,
        page_num=page_num, pages=pages, total=total, pagination_query=pagination_query,
        notice=ADMIN_NOTICES.get(ok),
    )


@app.post("/admin/users/{user_id}/active")
def admin_user_active(
    request: Request, user_id: int = Path(ge=1, le=DB_ID_MAX), action: str = Form(...),
    csrf: str = Form(...), next_url: str = Form("", alias="next"),
    user: User = Depends(require_admin), db: Session = Depends(get_db),
):
    check_csrf(request, csrf)
    if action not in {"activate", "deactivate"}:
        raise HTTPException(400)
    target = db.scalar(select(User).where(User.id == user_id).with_for_update())
    if not target:
        raise HTTPException(404)
    if target.role == "admin" or target.id == user.id:
        raise HTTPException(400, "حساب مدیر قابل تغییر نیست.")
    desired = action == "activate"
    if target.is_active != desired:
        target.is_active = desired
        now = datetime.now(timezone.utc)
        if not desired:
            db.execute(update(AuthSession).where(
                AuthSession.user_id == target.id, AuthSession.revoked_at.is_(None)
            ).values(revoked_at=now))
            store = db.scalar(select(Store).where(Store.owner_user_id == target.id).with_for_update())
            if store:
                store.is_public = False
        db.add(AuditLog(
            actor_user_id=user.id,
            action="user.activated" if desired else "user.deactivated",
            entity_type="user", entity_id=str(target.id),
        ))
    db.commit()
    target_path = admin_next(next_url, "/admin/users")
    code = "user_enabled" if desired else "user_disabled"
    return RedirectResponse(f"{target_path}?ok={code}", 303)


@app.get("/admin/audit")
def admin_audit(
    request: Request, action: str = "", page_num: int = 1,
    user: User = Depends(require_admin), db: Session = Depends(get_db),
):
    actions = db.scalars(select(AuditLog.action).distinct().order_by(AuditLog.action)).all()
    action = action.strip()[:80]
    if action not in actions:
        action = ""
    conditions = [AuditLog.action == action] if action else []
    total = db.scalar(select(func.count(AuditLog.id)).where(*conditions)) or 0
    page_size = 25
    pages = max(1, (total + page_size - 1) // page_size)
    page_num = max(1, min(page_num, pages))
    rows = db.execute(
        select(AuditLog, User).outerjoin(User, User.id == AuditLog.actor_user_id)
        .where(*conditions).order_by(AuditLog.created_at.desc(), AuditLog.id.desc())
        .offset((page_num - 1) * page_size).limit(page_size)
    ).all()
    items = [{"log": log, "actor": actor} for log, actor in rows]
    pagination_query = urlencode({"action": action})
    return page(
        request, "admin/audit.html", items=items, actions=actions, action=action,
        page_num=page_num, pages=pages, total=total, pagination_query=pagination_query,
        action_labels=AUDIT_LABELS,
    )


def admin_account_page(request: Request, user_id: int, db: Session, error: str | None = None, notice: str | None = None):
    admin = db.get(User, user_id)
    if not admin:
        raise HTTPException(404)
    now = datetime.now(timezone.utc)
    active_sessions = db.scalar(select(func.count(AuthSession.id)).where(
        AuthSession.user_id == user_id, AuthSession.revoked_at.is_(None),
        AuthSession.expires_at > now, AuthSession.last_seen_at > now - timedelta(minutes=30),
    )) or 0
    return page(
        request, "admin/account.html", admin=admin, active_sessions=active_sessions,
        error=error, notice=notice,
    )


@app.get("/admin/account")
def admin_account(
    request: Request, ok: str = "", user: User = Depends(require_admin), db: Session = Depends(get_db),
):
    return admin_account_page(request, user.id, db, notice=ADMIN_NOTICES.get(ok))


@app.post("/admin/account/password")
def admin_password(
    request: Request, current_password: str = Form(...), new_password: str = Form(...),
    confirm_password: str = Form(...), csrf: str = Form(...),
    user: User = Depends(require_admin), db: Session = Depends(get_db),
):
    check_csrf(request, csrf)
    enforce_rate_limit(db, request, "admin-password", 10, 3600, identity=str(user.id))
    target = db.scalar(
        select(User).where(User.id == user.id, User.is_active == True).with_for_update()
    )
    if not target:
        raise HTTPException(404)
    if len(current_password) > MAX_PASSWORD_LENGTH or not verify_password(target.password_hash, current_password):
        return admin_account_page(request, target.id, db, error="رمز عبور فعلی اشتباه است.")
    if len(new_password) < 14 or len(new_password) > MAX_PASSWORD_LENGTH:
        return admin_account_page(request, target.id, db, error="رمز عبور جدید باید حداقل ۱۴ کاراکتر باشد.")
    if len(confirm_password) > MAX_PASSWORD_LENGTH or new_password != confirm_password:
        return admin_account_page(request, target.id, db, error="تکرار رمز عبور جدید مطابقت ندارد.")
    if new_password == current_password:
        return admin_account_page(request, target.id, db, error="رمز عبور جدید باید با رمز فعلی متفاوت باشد.")
    target.password_hash = hash_password(new_password)
    now = datetime.now(timezone.utc)
    db.execute(update(AuthSession).where(
        AuthSession.user_id == target.id, AuthSession.revoked_at.is_(None),
        AuthSession.id != request.state.auth_session.id,
    ).values(revoked_at=now))
    db.add(AuditLog(
        actor_user_id=target.id, action="admin.password_changed",
        entity_type="user", entity_id=str(target.id),
    ))
    db.commit()
    return RedirectResponse("/admin/account?ok=password", 303)


def load_public_product(db: Session, slug: str, product_id: int) -> tuple[Store, Product]:
    store = db.scalar(select(Store).join(User, User.id == Store.owner_user_id).where(
        Store.slug == slug, *public_store_filters(),
    ))
    if not store:
        raise HTTPException(404)
    p = db.scalar(
        select(Product).options(joinedload(Product.images), joinedload(Product.category)).where(
            Product.id == product_id, Product.store_id == store.id, *public_product_filters()
        )
    )
    if not p:
        raise HTTPException(404)
    return store, p


def render_public_product(
    request: Request, db: Session, store: Store, p: Product, *,
    inquiry_error: str | None = None, inquiry_form: dict[str, str] | None = None,
    status_code: int = 200,
):
    related_products = db.scalars(
        select(Product).join(Store, Store.id == Product.store_id)
        .join(User, User.id == Store.owner_user_id)
        .options(joinedload(Product.images), joinedload(Product.category), joinedload(Product.store))
        .where(
            *public_product_filters(), *public_store_filters(), Product.id != p.id,
            or_(Product.category_id == p.category_id, Product.store_id == store.id),
        )
        .order_by(
            case((Product.category_id == p.category_id, 0), else_=1),
            Product.created_at.desc(), Product.id.desc(),
        )
        .limit(4)
    ).unique().all()
    seo_image_path, seo_image_alt = product_og_image(p, store)
    availability_label = "موجود" if p.is_available else "ناموجود"
    fallback_description = (
        f"{p.title} در فروشگاه {store.name}؛ قیمت {format_toman(p.price_toman)} ({availability_label})."
    )
    return page(
        request, "public/product.html", status_code=status_code,
        store=store, product=p, related_products=related_products,
        inquiry_error=inquiry_error, inquiry_form=inquiry_form or {},
        seo=page_seo(
            title=f"{p.title} | {store.name} | شلف",
            description=p.description.strip() or fallback_description,
            path=f"/{store.slug}/p/{p.id}",
            og_type="product",
            image_path=seo_image_path,
            image_alt=seo_image_alt or p.title,
        ),
    )


@app.get("/{slug}/p/{product_id}")
def product_public(request: Request, slug: str, product_id: int = Path(ge=1, le=DB_ID_MAX), db: Session = Depends(get_db)):
    store, p = load_public_product(db, slug, product_id)
    return render_public_product(request, db, store, p)


@app.post("/{slug}/p/{product_id}/inquire")
def inquire(
    request: Request, slug: str, product_id: int = Path(ge=1, le=DB_ID_MAX), name: str = Form(""),
    instagram: str = Form(""), phone: str = Form(""), email: str = Form(""),
    message: str = Form(""), website: str = Form(""), csrf: str = Form(...),
    db: Session = Depends(get_db),
):
    check_anon_csrf(request, csrf)
    if website.strip():
        raise HTTPException(403, "درخواست نامعتبر است.")
    enforce_rate_limit(db, request, "inquiry", 20, 900)
    store, p = load_public_product(db, slug, product_id)
    form = {
        "name": name[:120], "instagram": instagram[:60], "phone": phone[:20],
        "email": email[:254], "message": message[:2000],
    }
    try:
        name_value, instagram_value, phone_value, email_value, message_value = validate_inquiry(
            name, instagram, phone, email, message
        )
    except ValueError as exc:
        return render_public_product(
            request, db, store, p, inquiry_error=str(exc), inquiry_form=form, status_code=400,
        )
    item = Inquiry(
        store_id=store.id, product_id=p.id, product_title_snapshot=p.title,
        product_price_snapshot_toman=p.price_toman, customer_name=name_value,
        customer_instagram=instagram_value,
        customer_phone=phone_value, customer_email=email_value,
        message=message_value, status="new",
    )
    db.add(item)
    db.commit()
    return RedirectResponse(f"/{slug}/p/{product_id}?sent=1", 303)


@app.get("/{slug}")
def store_public(
    request: Request, slug: str, q: str = "", category: str = "", availability: str = "",
    min_price: str = "", max_price: str = "", sort: str = "newest", page_num: int = 1,
    db: Session = Depends(get_db),
):
    store = db.scalar(
        select(Store).options(joinedload(Store.primary_category))
        .join(User, User.id == Store.owner_user_id)
        .where(Store.slug == slug, *public_store_filters())
    )
    if not store:
        raise HTTPException(404)
    q = q.strip()[:MAX_SEARCH_LENGTH]
    category = category.strip()[:40]
    availability = availability if availability in {"available", "unavailable"} else ""
    sort = sort if sort in PRODUCT_SORTS else "newest"
    min_price_filter = parse_optional_price(min_price)
    max_price_filter = parse_optional_price(max_price)
    has_product_filters = bool(
        q or category or availability or min_price_filter is not None
        or max_price_filter is not None
    )
    active_filters = has_product_filters or sort != "newest"
    store_categories = db.scalars(
        select(Category).join(Product, Product.category_id == Category.id)
        .where(Product.store_id == store.id, *public_product_filters())
        .distinct().order_by(Category.id)
    ).all()
    store_total = db.scalar(
        select(func.count(Product.id)).where(
            Product.store_id == store.id, *public_product_filters()
        )
    ) or 0
    query = select(Product).options(
        joinedload(Product.images), joinedload(Product.category)
    ).where(Product.store_id == store.id, *public_product_filters())
    if q:
        query = query.where(or_(
            Product.title.ilike(f"%{q}%"), Product.description.ilike(f"%{q}%")
        ))
    if category:
        query = query.join(Category, Product.category_id == Category.id).where(
            Category.slug == category
        )
    if availability == "available":
        query = query.where(Product.is_available == True)
    elif availability == "unavailable":
        query = query.where(Product.is_available == False)
    if min_price_filter is not None:
        query = query.where(Product.price_toman >= min_price_filter)
    if max_price_filter is not None:
        query = query.where(Product.price_toman <= max_price_filter)
    if has_product_filters:
        total = db.scalar(
            query.order_by(None).with_only_columns(
                func.count(Product.id), maintain_column_froms=True
            )
        ) or 0
    else:
        total = store_total
    pages = max(1, (total + PRODUCT_PAGE_SIZE - 1) // PRODUCT_PAGE_SIZE)
    page_num = max(1, min(page_num, pages))
    products = db.scalars(
        query.order_by(*product_order_by(sort))
        .offset((page_num - 1) * PRODUCT_PAGE_SIZE).limit(PRODUCT_PAGE_SIZE)
    ).unique().all()
    pagination_query = urlencode({
        key: value for key, value in {
            "q": q, "category": category, "availability": availability,
            "min_price": "" if min_price_filter is None else min_price_filter,
            "max_price": "" if max_price_filter is None else max_price_filter,
            "sort": "" if sort == "newest" else sort,
        }.items() if value not in ("", None)
    })
    category_name = next((c.name_fa for c in store_categories if c.slug == category), None)
    page_suffix = f" — صفحه {format_number(page_num)}" if page_num > 1 else ""
    if q:
        title = f"جست‌وجو برای «{clean_meta_text(q, limit=60)}» در {store.name}{page_suffix} | شلف"
    elif category_name:
        title = f"{category_name} در {store.name}{page_suffix} | شلف"
    else:
        title = f"{store.name}{page_suffix} | شلف"
    seo_image_path, seo_image_alt = store_og_image(store)
    if active_filters:
        canonical_path = f"/{store.slug}"
        robots = "noindex, follow"
        prev_path = next_path = None
        description = (
            f"محصولات {store.name} در شلف؛ مرور محصولات بر اساس جست‌وجو، دسته‌بندی، "
            "موجودی، قیمت و مرتب‌سازی."
        )
    else:
        canonical_path = f"/{store.slug}" if page_num == 1 else f"/{store.slug}?page_num={page_num}"
        robots = "index, follow"
        prev_path = None if page_num == 1 else (
            f"/{store.slug}" if page_num == 2 else f"/{store.slug}?page_num={page_num - 1}"
        )
        next_path = f"/{store.slug}?page_num={page_num + 1}" if page_num < pages else None
        description = store.description or (
            f"ویترین آنلاین {store.name} در شلف؛ محصولات، قیمت‌ها و راه‌های تماس."
        )
    return page(
        request, "public/store.html", store=store, products=products,
        store_categories=store_categories, store_total=store_total,
        q=q, category=category, availability=availability,
        min_price=min_price_filter, max_price=max_price_filter, sort=sort,
        total=total, page_num=page_num, pages=pages, pagination_query=pagination_query,
        active_filters=active_filters,
        seo=page_seo(
            title=title, description=description, path=canonical_path, robots=robots,
            prev_path=prev_path, next_path=next_path,
            image_path=seo_image_path,
            image_alt=seo_image_alt or f"ویترین فروشگاه {store.name}",
        ),
    )
