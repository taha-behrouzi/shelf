"""Controlled one-time administrative provisioning."""
import argparse
from getpass import getpass
from sqlalchemy import select
from app.db import SessionLocal
from app.models import User
from app.security import hash_password

def create_admin():
    email=input("Admin email: ").strip().lower()
    if "@" not in email or len(email)>254:
        raise SystemExit("A valid email is required.")
    password=getpass("New admin password (minimum 14 characters): ")
    confirm=getpass("Confirm password: ")
    if len(password)<14 or password!=confirm:
        raise SystemExit("Password confirmation failed or password is too short.")
    with SessionLocal() as db:
        if db.scalar(select(User.id).where(User.role=="admin")):
            raise SystemExit("An administrator already exists. Refusing to create another.")
        if db.scalar(select(User.id).where(User.email==email)):
            raise SystemExit("That email is already in use.")
        db.add(User(full_name="Shelf Administrator",email=email,password_hash=hash_password(password),role="admin",is_active=True))
        db.commit()
    print("Administrator created. Store the credentials in a password manager.")

if __name__=="__main__":
    parser=argparse.ArgumentParser(); parser.add_argument("command",choices=["create-admin"]); args=parser.parse_args()
    if args.command=="create-admin": create_admin()
