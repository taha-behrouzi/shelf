import secrets, hashlib, hmac
from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError
from app.config import settings


ph = PasswordHasher()
DUMMY_PASSWORD_HASH = ph.hash(secrets.token_urlsafe(32))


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


def constant_time_equals(left: str, right: str) -> bool:
    # hmac.compare_digest raises TypeError for non-ASCII str operands; compare
    # UTF-8 bytes so arbitrary request input never causes a 500 error.
    return hmac.compare_digest(left.encode("utf-8"), right.encode("utf-8"))


def csrf_valid(value: str, expected_hash: str) -> bool:
    if not value or len(value) > 256 or len(expected_hash) != 64:
        return False
    return constant_time_equals(csrf_hash(value), expected_hash)


def session_csrf(token_hash: str) -> str:
    return hmac.new(settings.app_secret_key.encode(), ("session-csrf:" + token_hash).encode(), hashlib.sha256).hexdigest()


def session_csrf_valid(value: str, token_hash: str) -> bool:
    return bool(value) and len(value) == 64 and constant_time_equals(value, session_csrf(token_hash))


def new_anon_csrf() -> str:
    nonce = token()
    return f"{nonce}.{csrf_hash('anon-csrf:' + nonce)}"


def valid_signed_csrf(value: str) -> bool:
    if not value or len(value) > 256 or value.count(".") != 1:
        return False
    nonce, sig = value.split(".", 1)
    return bool(nonce) and len(sig) == 64 and constant_time_equals(csrf_hash("anon-csrf:" + nonce), sig)
