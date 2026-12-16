import os
from pydantic_settings import BaseSettings, SettingsConfigDict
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
if len(settings.app_secret_key) < 32: raise RuntimeError("APP_SECRET_KEY must be at least 32 characters. Generate a random secret and set it in .env.")
if settings.app_env == "production" and not settings.cookie_secure: raise RuntimeError("COOKIE_SECURE must be true in production.")
