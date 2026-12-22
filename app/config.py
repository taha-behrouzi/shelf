import os
from urllib.parse import urlsplit
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.engine import make_url
class Settings(BaseSettings):
    app_env: str = "development"
    app_secret_key: str = ""
    database_url: str = "postgresql+psycopg://shelf:shelf_dev_password@localhost:5432/shelf"
    public_base_url: str = "http://localhost:8000"
    cookie_secure: bool = False
    media_root: str = "./media"
    admin_email: str = ""
    admin_password: str = ""
    model_config=SettingsConfigDict(env_file=".env", extra="ignore")

settings=Settings()
settings.app_env = settings.app_env.strip().lower()
if settings.app_env not in {"development", "production", "test"}:
    raise RuntimeError("APP_ENV must be development, production, or test.")
if len(settings.app_secret_key.strip()) < 32: raise RuntimeError("APP_SECRET_KEY must be at least 32 characters. Generate a random secret and set it in .env.")
if settings.app_secret_key == "replace-with-at-least-32-random-bytes": raise RuntimeError("APP_SECRET_KEY still uses the placeholder value from .env.example.")
raw_public = settings.public_base_url.strip()
if ("\\" in raw_public
        or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in raw_public)):
    raise RuntimeError("PUBLIC_BASE_URL must be an absolute http(s) URL without credentials, whitespace, query, fragment, or path.")
try:
    parsed_public = urlsplit(raw_public)
    _ = parsed_public.port
except ValueError:
    raise RuntimeError("PUBLIC_BASE_URL must be a valid absolute http(s) URL.")
if (parsed_public.scheme.lower() not in {"http", "https"} or not parsed_public.hostname
        or parsed_public.username is not None or parsed_public.password is not None
        or parsed_public.path not in {"", "/"}
        or parsed_public.query or parsed_public.fragment):
    raise RuntimeError("PUBLIC_BASE_URL must be an absolute http(s) URL without credentials, whitespace, query, fragment, or path.")
settings.public_base_url = raw_public.rstrip("/")
if settings.app_env == "production":
    if not settings.cookie_secure: raise RuntimeError("COOKIE_SECURE must be true in production.")
    if parsed_public.scheme.lower() != "https": raise RuntimeError("PUBLIC_BASE_URL must be an https URL in production.")
    try:
        db_url = make_url(settings.database_url)
    except Exception:
        raise RuntimeError("DATABASE_URL must be a valid database URL.")
    db_password = str(db_url.password) if db_url.password is not None else ""
    if (len(db_password) < 12
            or db_password in {"shelf_dev_password", "replace-with-a-long-random-password"}):
        raise RuntimeError("DATABASE_URL must use a strong non-placeholder database password in production.")
