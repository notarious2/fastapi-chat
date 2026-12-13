"""Unique read status per user and chat

Revision ID: 0008
Revises: 0007
Create Date: 2026-12-13 00:00:00.000000

Duplicate read_status rows for the same (user_id, chat_id) made unread counts double and the
read pointer ambiguous. Keep the most advanced pointer of each pair, then enforce uniqueness.
"""
from typing import Sequence, Union

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0008"
down_revision: Union[str, None] = "0007"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute(
        """
        DELETE FROM chat.read_status AS duplicate
        USING chat.read_status AS kept
        WHERE duplicate.user_id = kept.user_id
          AND duplicate.chat_id = kept.chat_id
          AND (
            COALESCE(duplicate.last_read_message_id, 0) < COALESCE(kept.last_read_message_id, 0)
            OR (
              COALESCE(duplicate.last_read_message_id, 0) = COALESCE(kept.last_read_message_id, 0)
              AND duplicate.id < kept.id
            )
          )
        """
    )
    op.create_unique_constraint(
        "uq_read_status_user_id_chat_id", "read_status", ["user_id", "chat_id"], schema="chat"
    )


def downgrade() -> None:
    op.drop_constraint("uq_read_status_user_id_chat_id", "read_status", schema="chat", type_="unique")
