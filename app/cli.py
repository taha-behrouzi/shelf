"""Controlled administrative provisioning and maintenance commands."""
import argparse
import re
from getpass import getpass
from pathlib import Path
from sqlalchemy import select, text
from app.config import settings
from app.db import SessionLocal
from app.models import User, ProductImage, Store
from app.security import hash_password


def create_admin():
    email = input("Admin email: ").strip().lower()
    if len(email) > 254 or not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
        raise SystemExit("A valid email is required.")
    password = getpass("New admin password (minimum 14 characters): ")
    confirm = getpass("Confirm password: ")
    if len(password) < 14 or len(password) > 256 or password != confirm:
        raise SystemExit("Password confirmation failed or password length is invalid.")
    with SessionLocal() as db:
        db.execute(text("LOCK TABLE users IN EXCLUSIVE MODE"))
        if db.scalar(select(User.id).where(User.role == "admin")):
            raise SystemExit("An administrator already exists. Refusing to create another.")
        if db.scalar(select(User.id).where(User.email == email)):
            raise SystemExit("That email is already in use.")
        db.add(User(
            full_name="Shelf Administrator", email=email, password_hash=hash_password(password),
            role="admin", is_active=True,
        ))
        db.commit()
    print("Administrator created. Store the credentials in a password manager.")


def cleanup_media(dry_run=False):
    media = Path(settings.media_root)
    media.mkdir(parents=True, exist_ok=True)
    with SessionLocal() as db:
        keys = set(db.scalars(select(ProductImage.storage_key)).all())
        keys.update(k for k in db.scalars(select(Store.logo_key)).all() if k)
        keys.update(k for k in db.scalars(select(Store.cover_key)).all() if k)
    removed = 0
    for path in sorted(media.iterdir()):
        if not path.is_file() or not re.fullmatch(r"[a-f0-9]{48}\.webp", path.name):
            continue
        if path.name in keys:
            continue
        if dry_run:
            print(f"Would remove orphan: {path.name}")
        else:
            path.unlink(missing_ok=True)
        removed += 1
    print(f"{'Orphan files found' if dry_run else 'Orphan files removed'}: {removed}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("create-admin")
    cleanup = sub.add_parser("cleanup-media")
    cleanup.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    if args.command == "create-admin":
        create_admin()
    elif args.command == "cleanup-media":
        cleanup_media(dry_run=args.dry_run)
