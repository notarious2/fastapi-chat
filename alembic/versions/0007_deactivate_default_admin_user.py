"""Deactivate the admin user seeded with a publicly known password

Revision ID: 0007
Revises: 0006
Create Date: 2026-12-13 00:00:00.000000

Migration 0002 seeded an admin account whose password was published in the README.
The account is deactivated only while it still has that original password hash,
so an admin that has already changed the password is left untouched.
Create a new admin with: python -m src.admin.create_admin
"""
from typing import Sequence, Union

from sqlalchemy.sql import text

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0007"
down_revision: Union[str, None] = "0006"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

DEFAULT_ADMIN_PASSWORD_HASH = "$2b$12$tp2weomut5QJjYnpA7UIJ.Go5V5QZAPziEzUjl/gK8b41UcjanG6O"


def upgrade() -> None:
    op.execute(
        text("UPDATE chat.admin_user SET is_deleted = TRUE WHERE password = :password_hash").bindparams(
            password_hash=DEFAULT_ADMIN_PASSWORD_HASH
        )
    )


def downgrade() -> None:
    # intentionally not re-activating an account with a publicly known password
    pass
