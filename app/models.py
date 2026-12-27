from datetime import datetime, timezone
from sqlalchemy import String, Text, Boolean, Integer, BigInteger, DateTime, ForeignKey, UniqueConstraint, Index, CheckConstraint, text
from sqlalchemy.orm import Mapped, mapped_column, relationship
from app.db import Base


def now():
    return datetime.now(timezone.utc)


class User(Base):
    __tablename__ = "users"
    __table_args__ = (CheckConstraint("role IN ('seller','admin')", name="ck_users_role"),)
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    full_name: Mapped[str] = mapped_column(String(120))
    instagram_handle: Mapped[str | None] = mapped_column(String(60), unique=True, index=True, nullable=True)
    email: Mapped[str | None] = mapped_column(String(254), unique=True, index=True, nullable=True)
    password_hash: Mapped[str] = mapped_column(Text)
    role: Mapped[str] = mapped_column(String(16), default="seller")
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    store: Mapped["Store|None"] = relationship(back_populates="owner", uselist=False)


class Category(Base):
    __tablename__ = "categories"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    slug: Mapped[str] = mapped_column(String(40), unique=True)
    name_fa: Mapped[str] = mapped_column(String(80))


class Store(Base):
    __tablename__ = "stores"
    __table_args__ = (CheckConstraint("length(slug) >= 3", name="ck_stores_slug_len"),)
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    owner_user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), unique=True)
    name: Mapped[str] = mapped_column(String(120))
    slug: Mapped[str] = mapped_column(String(63), unique=True, index=True)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    primary_category_id: Mapped[int | None] = mapped_column(ForeignKey("categories.id"), nullable=True)
    logo_key: Mapped[str | None] = mapped_column(String(255), nullable=True)
    cover_key: Mapped[str | None] = mapped_column(String(255), nullable=True)
    contact_phone: Mapped[str | None] = mapped_column(String(30), nullable=True)
    contact_email: Mapped[str | None] = mapped_column(String(254), nullable=True)
    contact_instagram: Mapped[str | None] = mapped_column(String(60), nullable=True)
    contact_telegram: Mapped[str | None] = mapped_column(String(60), nullable=True)
    contact_website: Mapped[str | None] = mapped_column(String(255), nullable=True)
    is_public: Mapped[bool] = mapped_column(Boolean, default=False)
    is_published: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("false"))
    onboarding_completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    owner: Mapped[User] = relationship(back_populates="store")
    primary_category: Mapped[Category | None] = relationship(foreign_keys=[primary_category_id])
    products: Mapped[list["Product"]] = relationship(back_populates="store")


class Product(Base):
    __tablename__ = "products"
    __table_args__ = (
        CheckConstraint("price_toman > 0", name="ck_products_price_positive"),
        CheckConstraint(
            "status IN ('draft','published','unpublished','archived')", name="ck_products_status"
        ),
        Index("uq_products_store_sku", "store_id", "sku", unique=True, postgresql_where=text("sku IS NOT NULL")),
        Index(
            "ix_products_public_created", "created_at", "id",
            postgresql_where=text("is_active AND status = 'published'"),
        ),
        Index(
            "ix_products_public_store_created", "store_id", "created_at", "id",
            postgresql_where=text("is_active AND status = 'published'"),
        ),
        Index(
            "ix_products_public_category_created", "category_id", "created_at", "id",
            postgresql_where=text("is_active AND status = 'published'"),
        ),
        Index(
            "ix_products_public_store_category_created",
            "store_id", "category_id", "created_at", "id",
            postgresql_where=text("is_active AND status = 'published'"),
        ),
        Index(
            "ix_products_public_price", "price_toman", "id",
            postgresql_where=text("is_active AND status = 'published'"),
        ),
    )
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    store_id: Mapped[int] = mapped_column(ForeignKey("stores.id"), index=True)
    category_id: Mapped[int] = mapped_column(ForeignKey("categories.id"))
    title: Mapped[str] = mapped_column(String(160))
    description: Mapped[str] = mapped_column(Text)
    price_toman: Mapped[int] = mapped_column(BigInteger)
    sku: Mapped[str | None] = mapped_column(String(64), nullable=True)
    is_available: Mapped[bool] = mapped_column(Boolean, default=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    status: Mapped[str] = mapped_column(String(16), default="draft", server_default="draft")
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now, onupdate=now)
    store: Mapped[Store] = relationship(back_populates="products")
    category: Mapped[Category] = relationship()
    images: Mapped[list["ProductImage"]] = relationship(
        back_populates="product", cascade="all, delete-orphan", order_by="ProductImage.sort_order"
    )


class ProductImage(Base):
    __tablename__ = "product_images"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    product_id: Mapped[int] = mapped_column(ForeignKey("products.id", ondelete="CASCADE"), index=True)
    storage_key: Mapped[str] = mapped_column(String(255), unique=True)
    mime_type: Mapped[str] = mapped_column(String(32), default="image/webp")
    size_bytes: Mapped[int] = mapped_column(Integer)
    sort_order: Mapped[int] = mapped_column(Integer, default=0)
    product: Mapped[Product] = relationship(back_populates="images")


class Inquiry(Base):
    __tablename__ = "inquiries"
    __table_args__ = (CheckConstraint("status IN ('new','answered','resolved')", name="ck_inquiries_status"),)
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    store_id: Mapped[int] = mapped_column(ForeignKey("stores.id"), index=True)
    product_id: Mapped[int | None] = mapped_column(ForeignKey("products.id", ondelete="SET NULL"), nullable=True)
    product_title_snapshot: Mapped[str] = mapped_column(String(160))
    product_price_snapshot_toman: Mapped[int] = mapped_column(BigInteger)
    customer_name: Mapped[str] = mapped_column(String(120))
    customer_instagram: Mapped[str | None] = mapped_column(String(60), nullable=True)
    customer_phone: Mapped[str | None] = mapped_column(String(20), nullable=True)
    customer_email: Mapped[str | None] = mapped_column(String(254), nullable=True)
    message: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(16), default="new")
    seller_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class Subscription(Base):
    __tablename__ = "subscriptions"
    __table_args__ = (
        CheckConstraint("plan IN ('free','pro')", name="ck_subscriptions_plan"),
        CheckConstraint("status IN ('active','expired','cancelled')", name="ck_subscriptions_status"),
        Index("uq_subscriptions_active_store", "store_id", unique=True, postgresql_where=text("status = 'active'")),
    )
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    store_id: Mapped[int] = mapped_column(ForeignKey("stores.id"), index=True)
    plan: Mapped[str] = mapped_column(String(16), default="free")
    status: Mapped[str] = mapped_column(String(16), default="active")
    starts_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    ends_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    product_limit: Mapped[int | None] = mapped_column(Integer, nullable=True)


class SubscriptionRequest(Base):
    __tablename__ = "subscription_requests"
    __table_args__ = (
        CheckConstraint("plan = 'pro'", name="ck_subscription_requests_plan"),
        CheckConstraint("kind IN ('upgrade','renewal')", name="ck_subscription_requests_kind"),
        CheckConstraint(
            "status IN ('pending','approved','rejected','cancelled')",
            name="ck_subscription_requests_status",
        ),
        CheckConstraint(
            "admin_note IS NULL OR length(admin_note) <= 1000",
            name="ck_subscription_requests_note_len",
        ),
        Index(
            "uq_subscription_requests_pending_store", "store_id", unique=True,
            postgresql_where=text("status = 'pending'"),
        ),
        Index("ix_subscription_requests_status_created", "status", "created_at"),
    )
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    store_id: Mapped[int] = mapped_column(ForeignKey("stores.id"), index=True)
    plan: Mapped[str] = mapped_column(String(16), default="pro", server_default="pro")
    kind: Mapped[str] = mapped_column(String(16), default="upgrade", server_default="upgrade")
    status: Mapped[str] = mapped_column(String(16), default="pending", server_default="pending")
    admin_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    reviewed_by_user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now, server_default=text("now()"))
    store: Mapped[Store] = relationship()
    reviewed_by: Mapped[User | None] = relationship()


class AuthSession(Base):
    __tablename__ = "auth_sessions"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    csrf_hash: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class AuditLog(Base):
    __tablename__ = "audit_logs"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    actor_user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    action: Mapped[str] = mapped_column(String(80))
    entity_type: Mapped[str] = mapped_column(String(80))
    entity_id: Mapped[str] = mapped_column(String(80))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class RateLimitBucket(Base):
    __tablename__ = "rate_limit_buckets"
    __table_args__ = (
        CheckConstraint("count >= 0", name="ck_rate_limit_count"),
        Index("ix_rate_limit_buckets_window_start", "window_start"),
    )
    key: Mapped[str] = mapped_column(String(200), primary_key=True)
    window_start: Mapped[datetime] = mapped_column(DateTime(timezone=True), primary_key=True)
    count: Mapped[int] = mapped_column(Integer, default=0, server_default=text("0"))
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now, onupdate=now, server_default=text("now()")
    )
