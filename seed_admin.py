"""Create or update the administrator account.

Public registration refuses the admin address, so this script is the only way
to provision it. It never prints or stores the password in plain text.

Usage (DATABASE_URL must be set):

    ADMIN_EMAIL=admin@example.com python seed_admin.py

The password is read from ADMIN_PASSWORD or asked interactively.
Running it again with the same email rotates the password.
"""

import getpass
import os
import sys

from dotenv import load_dotenv
from werkzeug.security import generate_password_hash

import database as db

MIN_PASSWORD_LENGTH = 12


def main():
    load_dotenv()
    email = (os.getenv("ADMIN_EMAIL") or "").strip().lower()
    if not email:
        print("ERROR: ADMIN_EMAIL is not set.", file=sys.stderr)
        return 1
    if "@" not in email:
        print("ERROR: ADMIN_EMAIL does not look like an email address.", file=sys.stderr)
        return 1

    password = os.getenv("ADMIN_PASSWORD") or ""
    if not password:
        password = getpass.getpass(f"Password for {email}: ")
        if password != getpass.getpass("Repeat password: "):
            print("ERROR: passwords do not match.", file=sys.stderr)
            return 1
    if len(password) < MIN_PASSWORD_LENGTH:
        print(f"ERROR: password must be at least {MIN_PASSWORD_LENGTH} characters.", file=sys.stderr)
        return 1

    db.init_db()
    password_hash = generate_password_hash(password)

    existing = db.get_user_auth_record(email)
    if existing:
        db.update_password(email, password_hash)
        db.mark_email_verified(email)
        print(f"Updated password for existing administrator: {email}")
        return 0

    created = db.create_user(email, password_hash, db.initial_user_data(), email_verified=True)
    if created is None:
        print("ERROR: could not create the administrator account.", file=sys.stderr)
        return 1
    db.mark_email_verified(email)
    print(f"Administrator created: {email}")
    print("Set ADMIN_EMAIL to the same address in the deployment environment.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
