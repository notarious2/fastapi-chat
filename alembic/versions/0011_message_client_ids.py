"""Persist client message identifiers for idempotent sends."""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0011"
down_revision: Union[str, None] = "0010"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("message", sa.Column("client_message_id", sa.String(64), nullable=True), schema="chat")
    op.create_index(
        "uq_message_chat_sender_client_id",
        "message",
        ["chat_id", "user_id", "client_message_id"],
        unique=True,
        schema="chat",
        postgresql_where=sa.text("client_message_id IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_index("uq_message_chat_sender_client_id", table_name="message", schema="chat")
    op.drop_column("message", "client_message_id", schema="chat")
