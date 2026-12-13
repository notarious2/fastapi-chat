"""Add google_linked and session_version to user

Revision ID: 0009
Revises: 0008
Create Date: 2026-12-13 00:00:00.000000

google_linked: the account has been claimed by Google sign-in and signs in with Google only.
session_version: tokens carry it; incrementing it ends every existing session of the user.
Existing accounts start unlinked with version 0, which is also the version of existing tokens.
"""
from typing import Sequence, Union

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0009"
down_revision: Union[str, None] = "0008"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "user", sa.Column("google_linked", sa.Boolean(), server_default=sa.false(), nullable=False), schema="chat"
    )
    op.add_column(
        "user", sa.Column("session_version", sa.Integer(), server_default="0", nullable=False), schema="chat"
    )


def downgrade() -> None:
    op.drop_column("user", "session_version", schema="chat")
    op.drop_column("user", "google_linked", schema="chat")
