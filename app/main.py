from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit, urlencode
import re, secrets, hashlib, io, os, logging, time, warnings
from fastapi import FastAPI, Request, Depends, Form, UploadFile, File, HTTPException
from fastapi.responses import HTMLResponse, RedirectResponse, FileResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy.orm import Session, joinedload
from sqlalchemy import select, func, or_, and_, delete, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from PIL import Image, ImageOps, UnidentifiedImageError
from app.db import get_db, engine, SessionLocal
from app.models import (
    User, Store, Product, ProductImage, Category, Inquiry, Subscription, AuthSession, AuditLog, RateLimitBucket
)
from app.security import (
    hash_password, verify_password, token, digest, csrf_hash, csrf_valid,
    session_csrf, session_csrf_valid, new_anon_csrf, valid_signed_csrf
)
from app.config import settings
from app.logging_config import configure_logging

logger = configure_logging()

app = FastAPI(title="Shelf", docs_url=None if settings.app_env == "production" else "/docs", redoc_url=None)
BASE = Path(__file__).parent
MEDIA = Path(settings.media_root)
MEDIA.mkdir(parents=True, exist_ok=True)
Image.MAX_IMAGE_PIXELS = 16_000_000
templates = Jinja2Templates(directory=str(BASE / "templates"))
app.mount("/static", StaticFiles(directory=str(BASE / "static")), name="static")

CATEGORIES = [
    ("jewelry", "زیورآلات"), ("bags", "کیف و کوله"), ("home-decor", "دکوراسیون خانه"),
    ("gift-sets", "ست هدیه"), ("accessories", "اکسسوری"), ("art", "آثار هنری"),
]
RESERVED = {
    "admin", "api", "catalog", "login", "logout", "signup", "seller", "static", "media",
    "healthz", "health", "privacy", "terms", "robots.txt",
}

ADMIN_NOTICES = {
    "plan": "پلن فروشگاه به‌روزرسانی شد.",
    "visibility": "وضعیت نمایش فروشگاه تغییر کرد.",
    "user_disabled": "حساب فروشنده غیرفعال شد، نشست‌هایش بسته شد و فروشگاهش از دسترس عمومی خارج شد.",
    "user_enabled": "حساب فروشنده فعال شد. برای نمایش دوباره فروشگاه، وضعیت نمایش را تغییر دهید.",
    "password": "رمز عبور مدیر تغییر کرد و سایر نشست‌های فعال بسته شدند.",
}
AUDIT_LABELS = {
    "subscription.changed": "تغییر پلن اشتراک",
    "store.visibility_changed": "تغییر نمایش فروشگاه",
    "user.deactivated": "غیرفعال‌سازی کاربر",
    "user.activated": "فعال‌سازی کاربر",
    "admin.password_changed": "تغییر رمز مدیر",
}


def admin_next(raw: str, fallback: str = "/admin") -> str:
    path = (raw or "").strip()
    allowed = {"/admin", "/admin/stores", "/admin/users", "/admin/audit", "/admin/account"}
    if path in allowed or re.fullmatch(r"/admin/stores/\d+", path):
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
    return request.client.host if request.client else "unknown"


def allowed_origins(request: Request) -> set[str]:
    origins = set()
    for raw in (str(request.base_url), settings.public_base_url):
        if not raw:
            continue
        parsed = urlsplit(raw)
        if parsed.scheme in {"http", "https"} and parsed.netloc:
            origins.add(f"{parsed.scheme}://{parsed.netloc}".lower())
    return origins


def origin_valid(request: Request) -> bool:
    source = request.headers.get("origin") or request.headers.get("referer")
    if not source:
        return False
    parsed = urlsplit(source)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return False
    return f"{parsed.scheme}://{parsed.netloc}".lower() in allowed_origins(request)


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
    if not re.fullmatch(r"[A-Za-z0-9._-]{1,64}", request_id):
        request_id = secrets.token_hex(12)
    request.state.request_id = request_id
    request.state.user = None
    request.state.auth_session = None
    request.state.csrf = ""
    clear_session_cookie = False

    raw = request.cookies.get("shelf_session")
    if raw:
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
    new_anon = False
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
        raise

    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; "
        "base-uri 'self'; form-action 'self'; frame-ancestors 'none'"
    )
    response.headers["X-Request-ID"] = request_id
    if clear_session_cookie:
        response.delete_cookie("shelf_session", path="/")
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


def ctx(request, **kw):
    return {
        "request": request,
        "user": getattr(request.state, "user", None),
        "csrf": getattr(request.state, "csrf", ""),
        "anon_csrf": getattr(request.state, "anon_csrf", ""),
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


def check_csrf(request: Request, value: str):
    s = request.state.auth_session
    if not s or not session_csrf_valid(value, s.token_hash) or not origin_valid(request):
        raise HTTPException(403, "درخواست نامعتبر است.")


def check_anon_csrf(request: Request, value: str):
    cookie = request.cookies.get("shelf_anon_csrf", "")
    if (
        not value
        or not cookie
        or not secrets.compare_digest(cookie, value)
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


def active_subscription(db, store, commit=True):
    db.scalar(select(Store.id).where(Store.id == store.id).with_for_update())
    now = datetime.now(timezone.utc)
    sub = db.scalar(
        select(Subscription).where(Subscription.store_id == store.id, Subscription.status == "active")
        .order_by(Subscription.id.desc())
    )
    changed = False
    if sub and sub.plan == "pro" and sub.ends_at and as_utc(sub.ends_at) <= now:
        sub.status = "expired"
        db.flush()
        sub = Subscription(store_id=store.id, plan="free", status="active", starts_at=now, product_limit=10)
        db.add(sub)
        db.flush()
        changed = True
    elif not sub:
        sub = Subscription(store_id=store.id, plan="free", status="active", starts_at=now, product_limit=10)
        db.add(sub)
        db.flush()
        changed = True
    if commit:
        db.commit()
    return sub


def owner_store(db, user):
    store = db.scalar(select(Store).where(Store.owner_user_id == user.id))
    if not store:
        raise HTTPException(404)
    return store


def save_image(upload: UploadFile):
    raw = upload.file.read(2 * 1024 * 1024 + 1)
    if not raw or len(raw) > 2 * 1024 * 1024:
        raise ValueError("تصویر باید حداکثر ۲ مگابایت باشد.")
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            im = Image.open(io.BytesIO(raw))
            im.verify()
            im = Image.open(io.BytesIO(raw))
            if im.width > 4000 or im.height > 4000 or im.width * im.height > 16_000_000:
                raise ValueError("ابعاد تصویر بیش از حد مجاز است.")
            transposed = ImageOps.exif_transpose(im)
            if transposed is None:
                raise ValueError("فایل تصویر معتبر نیست.")
            im = transposed
            im.load()
            if im.width > 4000 or im.height > 4000 or im.width * im.height > 16_000_000:
                raise ValueError("ابعاد تصویر بیش از حد مجاز است.")
            im = im.convert("RGB")
            im.thumbnail((1800, 1800))
            out = io.BytesIO()
            im.save(out, format="WEBP", quality=84, method=5)
            data = out.getvalue()
        if len(data) > 2 * 1024 * 1024:
            raise ValueError("حجم تصویر پردازش‌شده بیش از حد مجاز است.")
    except ValueError:
        raise
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError, Image.DecompressionBombWarning):
        raise ValueError("فایل تصویر معتبر نیست.")
    key = secrets.token_hex(24) + ".webp"
    (MEDIA / key).write_bytes(data)
    return key, len(data)


def page(request, name, **kw):
    return templates.TemplateResponse(request, name, ctx(request, **kw))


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


@app.get("/", response_class=HTMLResponse)
def home(request: Request, db: Session = Depends(get_db)):
    products = db.scalars(
        select(Product).join(Store).join(User, User.id == Store.owner_user_id).where(
            Product.is_active == True, Store.is_public == True,
            Store.onboarding_completed_at.is_not(None), User.is_active == True,
        ).order_by(Product.created_at.desc()).limit(8)
    ).all()
    return page(request, "public/home.html", products=products)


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
    return page(request, "public/legal.html", title="حریم خصوصی", paragraphs=PRIVACY_PARAGRAPHS)


@app.get("/terms")
def terms(request: Request):
    return page(request, "public/legal.html", title="شرایط استفاده", paragraphs=TERMS_PARAGRAPHS)


@app.get("/signup")
def signup_page(request: Request):
    return page(request, "auth/signup.html")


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
        or len(password) < 8 or password != password_confirm
    ):
        return page(request, "auth/signup.html", error="اطلاعات واردشده معتبر نیست یا رمزها یکسان نیستند.")
    if db.scalar(select(User).where(func.lower(User.instagram_handle) == handle)):
        return page(request, "auth/signup.html", error="این شناسه اینستاگرام قبلاً ثبت شده است.")
    try:
        user = User(full_name=name, instagram_handle=handle, password_hash=hash_password(password), role="seller")
        db.add(user)
        db.flush()
        slug = slugify(store_name) or "store"
        base = slug
        i = 2
        while slug in RESERVED or db.scalar(select(Store.id).where(Store.slug == slug)):
            slug = f"{base}-{i}"
            i += 1
        store = Store(owner_user_id=user.id, name=store_name, slug=slug, is_public=False)
        db.add(store)
        db.flush()
        db.add(Subscription(store_id=store.id, plan="free", status="active", product_limit=10))
        raw = new_session(db, user)
        db.commit()
    except IntegrityError:
        db.rollback()
        return page(request, "auth/signup.html", error="این شناسه اینستاگرام قبلاً ثبت شده است.")
    resp = RedirectResponse("/seller/onboarding", 303)
    resp.set_cookie(
        "shelf_session", raw, httponly=True, secure=settings.cookie_secure,
        samesite="lax", max_age=43200, path="/"
    )
    return resp


@app.get("/login")
def login_page(request: Request):
    return page(request, "auth/login.html")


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
    enforce_rate_limit(db, request, "login-id", 5, 900, identity=ident)
    user = db.scalar(select(User).where(
        or_(func.lower(User.instagram_handle) == ident, func.lower(User.email) == ident),
        User.is_active == True,
    ))
    if not user or not verify_password(user.password_hash, password):
        return page(request, "auth/login.html", error="شناسه یا رمز عبور اشتباه است.")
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
    resp.delete_cookie("shelf_session", path="/")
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
    store = owner_store(db, user)
    db.scalar(select(Store.id).where(Store.id == store.id).with_for_update())
    slug = slugify(slug)
    if store.onboarding_completed_at:
        raise HTTPException(409)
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
    if not db.get(Category, category_id):
        raise HTTPException(400)
    store.name = name.strip()
    store.description = description.strip()
    store.slug = slug
    store.primary_category_id = category_id
    store.onboarding_completed_at = datetime.now(timezone.utc)
    store.is_public = True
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


@app.get("/seller/dashboard")
def dashboard(request: Request, user: User = Depends(require_user), db: Session = Depends(get_db), error: str | None = None):
    if user.role != "seller":
        raise HTTPException(404)
    store = owner_store(db, user)
    sub = active_subscription(db, store)
    products = db.scalars(
        select(Product).where(Product.store_id == store.id, Product.is_active == True).order_by(Product.created_at.desc())
    ).all()
    inquiries = db.scalars(
        select(Inquiry).where(Inquiry.store_id == store.id).order_by(Inquiry.created_at.desc()).limit(5)
    ).all()
    return page(request, "seller/dashboard.html", store=store, products=products, inquiries=inquiries, sub=sub, error=error)


@app.post("/seller/store/media")
async def store_media(
    request: Request, csrf: str = Form(...), logo: UploadFile | None = File(None),
    cover: UploadFile | None = File(None), remove_logo: str = Form(""), remove_cover: str = Form(""),
    user: User = Depends(require_user), db: Session = Depends(get_db),
):
    check_csrf(request, csrf)
    if user.role != "seller":
        raise HTTPException(404)
    enforce_rate_limit(db, request, "upload", 30, 3600, identity=str(user.id))
    store = owner_store(db, user)
    new_keys = []
    old_keys = []
    try:
        for field, upload, remove_flag in (
            ("logo", logo, remove_logo), ("cover", cover, remove_cover),
        ):
            current = getattr(store, f"{field}_key")
            if upload is not None and upload.filename:
                key, size = save_image(upload)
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
        return page(
            request, "seller/dashboard.html", store=store,
            sub=active_subscription(db, store), products=[], inquiries=[], error=str(exc),
        )
    for key in set(old_keys) - set(new_keys):
        (MEDIA / key).unlink(missing_ok=True)
    return RedirectResponse("/seller/dashboard", 303)


@app.get("/seller/products")
def products_page(request: Request, user: User = Depends(require_user), db: Session = Depends(get_db)):
    store = owner_store(db, user)
    products = db.scalars(
        select(Product).options(joinedload(Product.images)).where(
            Product.store_id == store.id, Product.is_active == True
        ).order_by(Product.created_at.desc())
    ).unique().all()
    return page(request, "seller/products.html", store=store, products=products)


@app.get("/seller/products/new")
def product_new(request: Request, user: User = Depends(require_user), db: Session = Depends(get_db)):
    return page(request, "seller/product_form.html", categories=db.scalars(select(Category)).all(), product=None)


@app.post("/seller/products/new")
async def product_create(
    request: Request, title: str = Form(...), description: str = Form(""), price_toman: int = Form(...),
    category_id: int = Form(...), sku: str = Form(""), is_available: bool = Form(False),
    csrf: str = Form(...), images: list[UploadFile] = File(...), user: User = Depends(require_user),
    db: Session = Depends(get_db),
):
    check_csrf(request, csrf)
    enforce_rate_limit(db, request, "upload", 30, 3600, identity=str(user.id))
    store = owner_store(db, user)
    sub = active_subscription(db, store, commit=False)
    count = db.scalar(
        select(func.count(Product.id)).where(Product.store_id == store.id, Product.is_active == True)
    ) or 0
    cats = db.scalars(select(Category)).all()
    if sub.plan == "free" and count >= 10:
        return page(request, "seller/product_form.html", categories=cats, error="در پلن رایگان حداکثر ۱۰ محصول فعال دارید.")
    if (
        len(title.strip()) < 1 or len(title) > 160 or len(description) > 5000
        or price_toman <= 0 or not db.get(Category, category_id) or not 1 <= len(images) <= 5
    ):
        return page(request, "seller/product_form.html", categories=cats, error="اطلاعات محصول یا تعداد تصاویر معتبر نیست.")
    sku_value = sku.strip() or None
    if len(sku_value or "") > 64:
        return page(request, "seller/product_form.html", categories=cats, error="کد محصول بیش از حد طولانی است.")
    if sku_value and db.scalar(select(Product.id).where(
        Product.store_id == store.id, func.lower(Product.sku) == sku_value.lower()
    )):
        return page(request, "seller/product_form.html", categories=cats, error="این کد محصول قبلاً در فروشگاه استفاده شده است.")
    keys = []
    try:
        for up in images:
            key, size = save_image(up)
            keys.append((key, size))
        p = Product(
            store_id=store.id, category_id=category_id, title=title.strip(),
            description=description.strip(), price_toman=price_toman, sku=sku_value, is_available=is_available,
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
        return page(request, "seller/product_form.html", categories=cats, error=str(exc))
    except IntegrityError:
        db.rollback()
        for key, _ in keys:
            (MEDIA / key).unlink(missing_ok=True)
        return page(request, "seller/product_form.html", categories=cats, error="اطلاعات محصول تکراری یا نامعتبر است.")
    except Exception:
        db.rollback()
        for key, _ in keys:
            (MEDIA / key).unlink(missing_ok=True)
        raise
    return RedirectResponse("/seller/products", 303)


@app.post("/seller/products/{product_id}/delete")
def product_delete(
    request: Request, product_id: int, csrf: str = Form(...), user: User = Depends(require_user),
    db: Session = Depends(get_db),
):
    check_csrf(request, csrf)
    store = owner_store(db, user)
    p = db.scalar(
        select(Product).options(joinedload(Product.images)).where(
            Product.id == product_id, Product.store_id == store.id, Product.is_active == True
        )
    )
    if not p:
        raise HTTPException(404)
    keys = [img.storage_key for img in p.images]
    for img in list(p.images):
        db.delete(img)
    p.is_active = False
    p.is_available = False
    db.commit()
    for key in keys:
        (MEDIA / key).unlink(missing_ok=True)
    return RedirectResponse("/seller/products", 303)


@app.get("/seller/inquiries")
def inbox(request: Request, status: str = "", user: User = Depends(require_user), db: Session = Depends(get_db)):
    store = owner_store(db, user)
    q = select(Inquiry).where(Inquiry.store_id == store.id)
    if status in {"new", "answered", "resolved"}:
        q = q.where(Inquiry.status == status)
    items = db.scalars(q.order_by(Inquiry.created_at.desc())).all()
    return page(request, "seller/inquiries.html", items=items, status=status)


@app.post("/seller/inquiries/{inquiry_id}")
def inquiry_update(
    request: Request, inquiry_id: int, status: str = Form(...), seller_note: str = Form(""),
    csrf: str = Form(...), user: User = Depends(require_user), db: Session = Depends(get_db),
):
    check_csrf(request, csrf)
    store = owner_store(db, user)
    item = db.scalar(select(Inquiry).where(Inquiry.id == inquiry_id, Inquiry.store_id == store.id))
    if not item or status not in {"new", "answered", "resolved"} or len(seller_note) > 2000:
        raise HTTPException(400)
    item.status = status
    item.seller_note = seller_note.strip() or None
    db.commit()
    return RedirectResponse("/seller/inquiries", 303)


@app.get("/catalog")
def catalog(
    request: Request, q: str = "", category: str = "", availability: str = "",
    min_price: int | None = None, max_price: int | None = None, page_num: int = 1,
    db: Session = Depends(get_db),
):
    query = select(Product).join(Store).join(User, User.id == Store.owner_user_id).options(
        joinedload(Product.images), joinedload(Product.store), joinedload(Product.category)
    ).where(
        Product.is_active == True, Store.is_public == True,
        Store.onboarding_completed_at.is_not(None), User.is_active == True,
    )
    if q.strip():
        query = query.where(or_(
            Product.title.ilike(f"%{q.strip()}%"), Product.description.ilike(f"%{q.strip()}%")
        ))
    if category:
        query = query.join(Category, Product.category_id == Category.id).where(Category.slug == category)
    if availability == "available":
        query = query.where(Product.is_available == True)
    if availability == "unavailable":
        query = query.where(Product.is_available == False)
    if min_price is not None:
        query = query.where(Product.price_toman >= min_price)
    if max_price is not None:
        query = query.where(Product.price_toman <= max_price)
    total = db.scalar(select(func.count()).select_from(query.order_by(None).subquery())) or 0
    pages = max(1, (total + 11) // 12)
    page_num = max(1, min(page_num, pages))
    items = db.scalars(
        query.order_by(Product.created_at.desc()).offset((page_num - 1) * 12).limit(12)
    ).unique().all()
    cats = db.scalars(select(Category).order_by(Category.id)).all()
    pagination_query = urlencode({
        "q": q, "category": category, "availability": availability,
        "min_price": "" if min_price is None else min_price,
        "max_price": "" if max_price is None else max_price,
    })
    return page(
        request, "public/catalog.html", products=items, q=q, categories=cats, category=category,
        availability=availability, min_price=min_price, max_price=max_price,
        page_num=page_num, pages=pages, pagination_query=pagination_query,
    )


@app.get("/media/{key}")
def media(key: str):
    if not re.fullmatch(r"[a-f0-9]{48}\.webp", key):
        raise HTTPException(404)
    path = MEDIA / key
    if not path.is_file():
        raise HTTPException(404)
    return FileResponse(path, media_type="image/webp", headers={"Cache-Control": "public, max-age=86400"})


@app.get("/admin")
def admin_home(request: Request, ok: str = "", user: User = Depends(require_admin), db: Session = Depends(get_db)):
    now = datetime.now(timezone.utc)
    pro_filter = (
        Subscription.status == "active", Subscription.plan == "pro",
        or_(Subscription.ends_at.is_(None), Subscription.ends_at > now),
    )
    total_stores = db.scalar(select(func.count(Store.id))) or 0
    public_stores = db.scalar(
        select(func.count(Store.id)).join(User, User.id == Store.owner_user_id).where(
            Store.is_public == True, Store.onboarding_completed_at.is_not(None), User.is_active == True,
        )
    ) or 0
    pending_stores = db.scalar(
        select(func.count(Store.id)).where(Store.onboarding_completed_at.is_(None))
    ) or 0
    total_sellers = db.scalar(select(func.count(User.id)).where(User.role == "seller")) or 0
    active_sellers = db.scalar(
        select(func.count(User.id)).where(User.role == "seller", User.is_active == True)
    ) or 0
    active_pro = db.scalar(select(func.count(Subscription.id)).where(*pro_filter)) or 0
    active_products = db.scalar(
        select(func.count(Product.id)).where(Product.is_active == True)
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
        "public": bool(s.is_public and s.onboarding_completed_at and s.owner.is_active),
    } for s in recent_stores]
    log_rows = db.execute(
        select(AuditLog, User).outerjoin(User, User.id == AuditLog.actor_user_id)
        .order_by(AuditLog.created_at.desc(), AuditLog.id.desc()).limit(8)
    ).all()
    recent_logs = [{"log": log, "actor": actor} for log, actor in log_rows]
    stats = {
        "total_stores": total_stores, "public_stores": public_stores, "pending_stores": pending_stores,
        "total_sellers": total_sellers, "active_sellers": active_sellers, "active_pro": active_pro,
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
    q = q.strip()
    plan = plan if plan in {"free", "pro"} else ""
    visibility = visibility if visibility in {"public", "hidden"} else ""
    onboarding = onboarding if onboarding in {"done", "pending"} else ""
    conditions = []
    if q:
        like = f"%{q}%"
        conditions.append(or_(
            Store.name.ilike(like), Store.slug.ilike(like), User.full_name.ilike(like),
            User.instagram_handle.ilike(like), User.email.ilike(like),
        ))
    pro_store_ids = select(Subscription.store_id).where(
        Subscription.status == "active", Subscription.plan == "pro",
        or_(Subscription.ends_at.is_(None), Subscription.ends_at > now),
    )
    if plan == "pro":
        conditions.append(Store.id.in_(pro_store_ids))
    elif plan == "free":
        conditions.append(Store.id.not_in(pro_store_ids))
    if visibility == "public":
        conditions.append(and_(
            Store.is_public == True, Store.onboarding_completed_at.is_not(None), User.is_active == True,
        ))
    elif visibility == "hidden":
        conditions.append(or_(
            Store.is_public == False, Store.onboarding_completed_at.is_(None), User.is_active == False,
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
    if ids:
        for sub in db.scalars(select(Subscription).where(
            Subscription.store_id.in_(ids), Subscription.status == "active"
        )).all():
            subs[sub.store_id] = sub
        prod_counts = {
            store_id: count for store_id, count in db.execute(
                select(Product.store_id, func.count(Product.id)).where(
                    Product.store_id.in_(ids), Product.is_active == True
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
            ends_label = as_utc(sub.ends_at).strftime("%Y-%m-%d") if sub.ends_at else "نامحدود"
        cards.append({
            "store": store, "sub": sub, "pro": is_pro, "ends_label": ends_label,
            "ends_input": ends_at_input(sub, now), "products": prod_counts.get(store.id, 0),
            "inquiries": inq_total, "new_inquiries": inq_new,
            "owner_active": store.owner.is_active,
            "onboarded": store.onboarding_completed_at is not None,
            "public": bool(store.is_public and store.onboarding_completed_at and store.owner.is_active),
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
    request: Request, store_id: int, ok: str = "",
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
    products = db.scalars(
        select(Product).options(joinedload(Product.images), joinedload(Product.category))
        .where(Product.store_id == store.id).order_by(Product.created_at.desc())
    ).unique().all()
    active_products = sum(1 for p in products if p.is_active)
    inquiry_counts = {"new": 0, "answered": 0, "resolved": 0}
    for status_value, count_value in db.execute(
        select(Inquiry.status, func.count(Inquiry.id)).where(Inquiry.store_id == store.id).group_by(Inquiry.status)
    ).all():
        if status_value in inquiry_counts:
            inquiry_counts[status_value] = count_value
    log_rows = db.execute(
        select(AuditLog, User).outerjoin(User, User.id == AuditLog.actor_user_id).where(or_(
            and_(AuditLog.entity_type == "store", AuditLog.entity_id == str(store.id)),
            and_(AuditLog.entity_type == "user", AuditLog.entity_id == str(store.owner_user_id)),
        )).order_by(AuditLog.created_at.desc(), AuditLog.id.desc()).limit(10)
    ).all()
    logs = [{"log": log, "actor": actor} for log, actor in log_rows]
    ends_label = None
    if is_pro:
        if current_sub is not None and current_sub.ends_at is not None:
            ends_label = as_utc(current_sub.ends_at).strftime("%Y-%m-%d %H:%M")
        else:
            ends_label = "نامحدود"
    return page(
        request, "admin/store_detail.html", store=store, owner_active=store.owner.is_active,
        onboarded=store.onboarding_completed_at is not None,
        public=bool(store.is_public and store.onboarding_completed_at and store.owner.is_active),
        current_sub=current_sub, is_pro=is_pro, subscriptions=subscriptions,
        ends_label=ends_label,
        ends_input=ends_at_input(current_sub, now), products=products,
        active_products=active_products, inquiry_counts=inquiry_counts,
        inquiry_total=sum(inquiry_counts.values()), logs=logs, action_labels=AUDIT_LABELS,
        notice=ADMIN_NOTICES.get(ok),
    )


@app.post("/admin/stores/{store_id}/plan")
def admin_plan(
    request: Request, store_id: int, plan: str = Form(...), ends_at: str = Form(""),
    csrf: str = Form(...), next_url: str = Form("", alias="next"),
    user: User = Depends(require_admin), db: Session = Depends(get_db),
):
    check_csrf(request, csrf)
    store = db.scalar(select(Store).where(Store.id == store_id).with_for_update())
    if not store or plan not in {"free", "pro"}:
        raise HTTPException(400)
    end = None
    if plan == "pro":
        try:
            end = datetime.fromisoformat(ends_at.strip())
        except Exception:
            raise HTTPException(400, "تاریخ پایان نامعتبر است.")
        if end.tzinfo is None:
            end = end.replace(tzinfo=timezone.utc)
        else:
            end = end.astimezone(timezone.utc)
        if end <= datetime.now(timezone.utc):
            raise HTTPException(400)
    old = db.scalar(select(Subscription).where(Subscription.store_id == store.id, Subscription.status == "active"))
    if old:
        old.status = "expired"
        db.flush()
    db.add(Subscription(
        store_id=store.id, plan=plan, status="active", starts_at=datetime.now(timezone.utc),
        ends_at=end, product_limit=10 if plan == "free" else None,
    ))
    db.add(AuditLog(
        actor_user_id=user.id, action="subscription.changed", entity_type="store", entity_id=str(store.id)
    ))
    db.commit()
    target = admin_next(next_url, "")
    if target:
        return RedirectResponse(f"{target}?ok=plan", 303)
    return RedirectResponse("/admin", 303)


@app.post("/admin/stores/{store_id}/visibility")
def admin_store_visibility(
    request: Request, store_id: int, action: str = Form(...), csrf: str = Form(...),
    next_url: str = Form("", alias="next"), user: User = Depends(require_admin), db: Session = Depends(get_db),
):
    check_csrf(request, csrf)
    if action not in {"show", "hide"}:
        raise HTTPException(400)
    store = db.scalar(select(Store).where(Store.id == store_id).with_for_update())
    if not store:
        raise HTTPException(404)
    owner = db.get(User, store.owner_user_id)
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


@app.get("/admin/users")
def admin_users(
    request: Request, q: str = "", role: str = "", status: str = "", page_num: int = 1,
    ok: str = "", user: User = Depends(require_admin), db: Session = Depends(get_db),
):
    q = q.strip()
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
    request: Request, user_id: int, action: str = Form(...), csrf: str = Form(...),
    next_url: str = Form("", alias="next"), user: User = Depends(require_admin), db: Session = Depends(get_db),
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
    action = action.strip()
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
    target = db.get(User, user.id)
    if not target:
        raise HTTPException(404)
    if not verify_password(target.password_hash, current_password):
        return admin_account_page(request, target.id, db, error="رمز عبور فعلی اشتباه است.")
    if len(new_password) < 14 or len(new_password) > 256:
        return admin_account_page(request, target.id, db, error="رمز عبور جدید باید حداقل ۱۴ کاراکتر باشد.")
    if new_password != confirm_password:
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


@app.get("/{slug}/p/{product_id}")
def product_public(request: Request, slug: str, product_id: int, db: Session = Depends(get_db)):
    store = db.scalar(select(Store).join(User, User.id == Store.owner_user_id).where(
        Store.slug == slug, Store.is_public == True,
        Store.onboarding_completed_at.is_not(None), User.is_active == True,
    ))
    if not store:
        raise HTTPException(404)
    p = db.scalar(
        select(Product).options(joinedload(Product.images), joinedload(Product.category)).where(
            Product.id == product_id, Product.store_id == store.id, Product.is_active == True
        )
    )
    if not p:
        raise HTTPException(404)
    return page(request, "public/product.html", store=store, product=p)


@app.post("/{slug}/p/{product_id}/inquire")
def inquire(
    request: Request, slug: str, product_id: int, name: str = Form(...), instagram: str = Form(""),
    phone: str = Form(""), email: str = Form(""), message: str = Form(...), website: str = Form(""),
    csrf: str = Form(...), db: Session = Depends(get_db),
):
    check_anon_csrf(request, csrf)
    if website.strip():
        raise HTTPException(403, "درخواست نامعتبر است.")
    enforce_rate_limit(db, request, "inquiry", 20, 900)
    store = db.scalar(select(Store).join(User, User.id == Store.owner_user_id).where(
        Store.slug == slug, Store.is_public == True,
        Store.onboarding_completed_at.is_not(None), User.is_active == True,
    ))
    if not store:
        raise HTTPException(404)
    p = db.scalar(
        select(Product).where(
            Product.id == product_id, Product.store_id == store.id, Product.is_active == True
        )
    )
    if not p:
        raise HTTPException(404)
    email_value = email.strip()
    if (
        len(name.strip()) < 2 or len(name) > 120 or len(message.strip()) < 1 or len(message) > 2000
        or len(instagram.strip()) > 60 or len(phone.strip()) > 20 or len(email_value) > 254
        or (email_value and not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email_value))
        or (not instagram.strip() and not phone.strip())
    ):
        raise HTTPException(400, "اطلاعات فرم معتبر نیست.")
    item = Inquiry(
        store_id=store.id, product_id=p.id, product_title_snapshot=p.title,
        product_price_snapshot_toman=p.price_toman, customer_name=name.strip(),
        customer_instagram=instagram.strip().removeprefix("@").lower() or None,
        customer_phone=phone.strip() or None, customer_email=email_value or None,
        message=message.strip(), status="new",
    )
    db.add(item)
    db.commit()
    return RedirectResponse(f"/{slug}/p/{product_id}?sent=1", 303)


@app.get("/{slug}")
def store_public(request: Request, slug: str, db: Session = Depends(get_db)):
    store = db.scalar(select(Store).join(User, User.id == Store.owner_user_id).where(
        Store.slug == slug, Store.is_public == True,
        Store.onboarding_completed_at.is_not(None), User.is_active == True,
    ))
    if not store:
        raise HTTPException(404)
    products = db.scalars(
        select(Product).options(joinedload(Product.images)).where(
            Product.store_id == store.id, Product.is_active == True
        ).order_by(Product.created_at.desc())
    ).unique().all()
    return page(request, "public/store.html", store=store, products=products)
