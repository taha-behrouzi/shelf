import secrets, hashlib, hmac
from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError
from app.config import settings


ph = PasswordHasher()


def hash_password(password: str) -> str:
    return ph.hash(password)


def verify_password(encoded: str, password: str) -> bool:
    try:
        return ph.verify(encoded, password)
    except Exception:
        return False


def token() -> str:
    return secrets.token_urlsafe(32)


def digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def csrf_hash(value: str) -> str:
    return hmac.new(settings.app_secret_key.encode(), value.encode(), hashlib.sha256).hexdigest()


def csrf_valid(value: str, expected_hash: str) -> bool:
    return hmac.compare_digest(csrf_hash(value), expected_hash)


def session_csrf(token_hash: str) -> str:
    return hmac.new(settings.app_secret_key.encode(), ("session-csrf:" + token_hash).encode(), hashlib.sha256).hexdigest()


def session_csrf_valid(value: str, token_hash: str) -> bool:
    return bool(value) and hmac.compare_digest(value, session_csrf(token_hash))


def new_anon_csrf() -> str:
    nonce = token()
    return f"{nonce}.{csrf_hash('anon-csrf:' + nonce)}"


def valid_signed_csrf(value: str) -> bool:
    if not value or value.count(".") != 1:
        return False
    nonce, sig = value.split(".", 1)
    return bool(nonce) and hmac.compare_digest(csrf_hash("anon-csrf:" + nonce), sig)
