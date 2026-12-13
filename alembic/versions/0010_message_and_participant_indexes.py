"""Indexes for message pages, message guids and chat participants

Revision ID: 0010
Revises: 0009
Create Date: 2026-12-13 00:00:00.000000

Created concurrently so that the tables stay writable while the indexes are built.
"""
from typing import Sequence, Union

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0010"
down_revision: Union[str, None] = "0009"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

INDEXES = [
    ("idx_message_on_chat_id_created_at_id", "message", ["chat_id", "created_at", "id"]),
    ("idx_message_on_guid", "message", ["guid"]),
    ("idx_chat_participant_on_chat_id", "chat_participant", ["chat_id"]),
]


def upgrade() -> None:
    with op.get_context().autocommit_block():
        for name, table, columns in INDEXES:
            op.create_index(
                name, table, columns, schema="chat", postgresql_concurrently=True, if_not_exists=True
            )


def downgrade() -> None:
    with op.get_context().autocommit_block():
        for name, table, _ in INDEXES:
            op.drop_index(name, table_name=table, schema="chat", postgresql_concurrently=True, if_exists=True)
