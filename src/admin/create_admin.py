"""
Create or reset an admin panel user.

Usage:
    python -m src.admin.create_admin --username <username> --email <email> [--name <name>]

The password is read from the ADMIN_PASSWORD environment variable or prompted for, never passed as an argument.
"""

import argparse
import asyncio
import getpass
import os
import sys

from sqlalchemy import or_, select

from src.admin.models import AdminUser
from src.database import async_session_maker
from src.utils import get_hashed_password

MIN_PASSWORD_LENGTH = 12


async def create_or_update_admin(*, username: str, email: str, name: str, password: str) -> AdminUser:
    async with async_session_maker() as db_session:
        result = await db_session.execute(
            select(AdminUser).where(or_(AdminUser.username == username, AdminUser.email == email))
        )
        admin: AdminUser | None = result.scalars().first()
        if admin is None:
            admin = AdminUser(username=username, email=email, name=name)
            db_session.add(admin)

        admin.password = get_hashed_password(password)
        admin.is_deleted = False
        await db_session.commit()
        return admin


def main() -> None:
    parser = argparse.ArgumentParser(description="Create or reset an admin panel user")
    parser.add_argument("--username", required=True)
    parser.add_argument("--email", required=True)
    parser.add_argument("--name", default="Admin")
    args = parser.parse_args()

    password = os.environ.get("ADMIN_PASSWORD") or getpass.getpass("Admin password: ")
    if len(password) < MIN_PASSWORD_LENGTH:
        sys.exit(f"Password must be at least {MIN_PASSWORD_LENGTH} characters long")

    asyncio.run(create_or_update_admin(username=args.username, email=args.email, name=args.name, password=password))
    print(f"Admin user '{args.username}' is ready")


if __name__ == "__main__":
    main()
