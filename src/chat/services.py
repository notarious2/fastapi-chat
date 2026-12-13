import logging
from uuid import UUID

from sqlalchemy import and_, delete, func, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased, selectinload

from src.chat.schemas import GetDirectChatSchema, GetMessageSchema
from src.models import Chat, ChatType, Message, ReadStatus, User, chat_participant

logger = logging.getLogger(__name__)


async def create_direct_chat(db_session: AsyncSession, *, initiator_user: User, recipient_user: User) -> Chat:
    try:
        chat = Chat(chat_type=ChatType.DIRECT)
        chat.users.append(initiator_user)
        chat.users.append(recipient_user)
        db_session.add(chat)
        await db_session.flush()

        # make empty read statuses for both users last_read_message_id = 0
        initiator_read_status = ReadStatus(chat_id=chat.id, user_id=initiator_user.id, last_read_message_id=0)
        recipient_read_status = ReadStatus(chat_id=chat.id, user_id=recipient_user.id, last_read_message_id=0)
        db_session.add_all([initiator_read_status, recipient_read_status])
        await db_session.commit()

    except Exception as exc_info:
        await db_session.rollback()
        raise exc_info

    else:
        return chat


async def get_direct_chat_by_users(
    db_session: AsyncSession, *, initiator_user: User, recipient_user: User
) -> Chat | None:
    query = (
        select(Chat)
        .where(
            Chat.chat_type == ChatType.DIRECT,
            Chat.is_deleted.is_(False),
            Chat.users.contains(initiator_user),
            Chat.users.contains(recipient_user),
        )
        .options(selectinload(Chat.users))
    )

    result = await db_session.execute(query)
    chat: Chat | None = result.scalars().first()

    return chat


async def get_chat_by_guid(db_session: AsyncSession, *, chat_guid: UUID) -> Chat | None:
    query = (
        select(Chat)
        .where(Chat.guid == chat_guid)
        # never the messages: a chat's whole history must not be loaded to answer one request
        .options(selectinload(Chat.users), selectinload(Chat.read_statuses))
    )
    result = await db_session.execute(query)
    chat: Chat | None = result.scalar_one_or_none()

    return chat


async def get_user_by_guid(db_session: AsyncSession, *, user_guid: UUID) -> User | None:
    query = select(User).where(User.guid == user_guid)
    result = await db_session.execute(query)
    user: User | None = result.scalar_one_or_none()

    return user


async def get_new_messages_per_chat(
    db_session: AsyncSession, chats: list[Chat], current_user: User
) -> list[GetDirectChatSchema]:
    """
    New message are those messages that:
    - don't belong to current user
    - are not yet read by current user

    """
    # Create a dictionary with default values of 0
    new_messages_count_per_chat = {chat.id: 0 for chat in chats}

    # Create an alias for the ReadStatus table
    read_status_alias = aliased(ReadStatus)

    query = (
        select(Message.chat_id, func.count().label("message_count"))
        .join(
            read_status_alias,
            and_(read_status_alias.user_id == current_user.id, read_status_alias.chat_id == Message.chat_id),
        )
        .where(
            and_(
                Message.user_id != current_user.id,
                Message.id > func.coalesce(read_status_alias.last_read_message_id, 0),
                Message.is_deleted.is_(False),
                Message.chat_id.in_(new_messages_count_per_chat),
            )
        )
        .group_by(Message.chat_id)
    )

    result = await db_session.execute(query)
    new_messages_count = result.fetchall()

    for messages_count in new_messages_count:
        new_messages_count_per_chat[messages_count[0]] = messages_count[1]

    return [
        GetDirectChatSchema(
            chat_guid=chat.guid,
            chat_type=chat.chat_type,
            created_at=chat.created_at,
            updated_at=chat.updated_at,
            users=chat.users,
            new_messages_count=new_messages_count_per_chat[chat.id],
        )
        for chat in chats
    ]


async def get_user_direct_chats(db_session: AsyncSession, *, current_user: User) -> list[Chat]:
    query = (
        select(Chat)
        .where(
            and_(
                Chat.users.contains(current_user),
                Chat.is_deleted.is_(False),
                Chat.chat_type == ChatType.DIRECT,
            )
        )
        .options(selectinload(Chat.users))
    ).order_by(Chat.updated_at.desc())
    result = await db_session.execute(query)

    chats: list[Chat] = result.scalars().all()

    return chats


async def lock_direct_chat_creation(db_session: AsyncSession, *, first_user: User, second_user: User) -> None:
    """Transaction-level advisory lock for creating a direct chat between two users (released on commit)."""
    low, high = sorted((first_user.id, second_user.id))
    await db_session.execute(select(func.pg_advisory_xact_lock(low, high)))


async def direct_chat_exists(db_session: AsyncSession, *, current_user: User, recipient_user: User) -> bool:
    query = select(Chat.id).where(
        and_(
            Chat.chat_type == ChatType.DIRECT,
            Chat.is_deleted.is_(False),
            Chat.users.contains(current_user),
            Chat.users.contains(recipient_user),
        )
    )
    result = await db_session.execute(query)
    existing_chat = result.scalars().first()
    return existing_chat is not None


def get_read_pointers(chat: Chat, *, user_id: int) -> tuple[int, int]:
    """
    Returns (user's last read message id, other participant's last read message id) of a direct chat,
    0 meaning nothing has been read. `chat.read_statuses` must be loaded.
    """
    my_last_read_message_id = 0
    other_user_last_read_message_id = 0
    for read_status in chat.read_statuses:
        if read_status.user_id == user_id:
            my_last_read_message_id = read_status.last_read_message_id or 0
        else:
            other_user_last_read_message_id = read_status.last_read_message_id or 0
    return my_last_read_message_id, other_user_last_read_message_id


async def delete_chat(db_session: AsyncSession, *, chat: Chat) -> None:
    """Deletes a chat with its messages, read statuses and participants in one transaction, set-based."""
    await db_session.execute(delete(Message).where(Message.chat_id == chat.id))
    await db_session.execute(delete(ReadStatus).where(ReadStatus.chat_id == chat.id))
    await db_session.execute(delete(chat_participant).where(chat_participant.c.chat_id == chat.id))
    await db_session.execute(delete(Chat).where(Chat.id == chat.id))
    await db_session.commit()


async def get_chat_messages(
    db_session: AsyncSession, *, user_id: int, chat: Chat, size: int
) -> tuple[list[Chat], bool, Message | None]:
    query = (
        select(Message)
        .where(and_(Message.chat_id == chat.id, Message.is_deleted.is_(False)))
        # id breaks ties between messages with the same timestamp, so pages never skip or repeat one
        .order_by(Message.created_at.desc(), Message.id.desc())
        .limit(size + 1)
        .options(selectinload(Message.user), selectinload(Message.chat))
    )
    result = await db_session.execute(query)
    messages: list[Message] = result.scalars().all()
    # check if there are more messages
    has_more_messages = len(messages) > size
    messages = messages[:size]

    my_last_read_message_id, other_user_last_read_message_id = get_read_pointers(chat, user_id=user_id)

    # the requesting user's own last read message: the client uses it to decide which messages still need
    # a read receipt (the other user's read state is already conveyed by each message's `is_read`)
    last_read_message = await db_session.get(Message, my_last_read_message_id) if my_last_read_message_id else None

    # Construct GetMessageSchema list
    get_message_schemas = [
        GetMessageSchema(
            message_guid=message.guid,
            content=message.content,
            created_at=message.created_at,
            chat_guid=message.chat.guid,
            user_guid=message.user.guid,
            client_message_id=message.client_message_id if message.user_id == user_id else None,
            is_read=message.id
            <= (other_user_last_read_message_id if message.user.id == user_id else my_last_read_message_id),
        )
        for message in messages
    ]

    return get_message_schemas, has_more_messages, last_read_message


async def get_active_message_by_guid_and_chat(
    db_session: AsyncSession, *, chat_id: int, message_guid: UUID
) -> Message | None:
    query = select(Message).where(
        and_(Message.guid == message_guid, Message.is_deleted.is_(False), Message.chat_id == chat_id)
    )

    result = await db_session.execute(query)
    message: Message | None = result.scalar_one_or_none()

    return message


async def get_older_chat_messages(
    db_session: AsyncSession,
    *,
    chat: Chat,
    user_id: int,
    limit: int = 10,
    before: Message,
) -> tuple[list[Message], bool]:
    query = (
        select(Message)
        .where(
            and_(
                Message.chat_id == chat.id,
                Message.is_deleted.is_(False),
                # strictly older than the cursor message in (created_at, id) order
                tuple_(Message.created_at, Message.id) < tuple_(before.created_at, before.id),
            )
        )
        .order_by(Message.created_at.desc(), Message.id.desc())
        .limit(limit + 1)  # Fetch limit + 1 messages
        .options(selectinload(Message.user), selectinload(Message.chat))
    )

    result = await db_session.execute(query)
    older_messages: list[Message] = result.scalars().all()

    # Determine if there are more messages
    has_more_messages = len(older_messages) > limit
    older_messages = older_messages[:limit]

    my_last_read_message_id, other_user_last_read_message_id = get_read_pointers(chat, user_id=user_id)

    get_message_schemas = [
        GetMessageSchema(
            message_guid=message.guid,
            content=message.content,
            created_at=message.created_at,
            chat_guid=message.chat.guid,
            user_guid=message.user.guid,
            client_message_id=message.client_message_id if message.user_id == user_id else None,
            is_read=message.id
            <= (other_user_last_read_message_id if message.user.id == user_id else my_last_read_message_id),
        )
        for message in older_messages
    ]

    # Return the first 'limit' messages and a flag indicating if there are more
    return get_message_schemas, has_more_messages


async def add_new_messages_stats_to_direct_chat(
    db_session: AsyncSession, *, current_user: User, chat: Chat
) -> GetDirectChatSchema:
    # new non-model (chat) fields are added
    has_new_messages: bool = False
    new_messages_count: int

    # assuming chat has two read statuses
    # current user's read status is used to determine new messages count
    for read_status in chat.read_statuses:
        # own read status -> for new messages
        if read_status.user_id == current_user.id:
            my_last_read_message_id = read_status.last_read_message_id

    new_messages_query = select(func.count()).where(
        and_(
            Message.user_id != current_user.id,
            Message.id > my_last_read_message_id,
            Message.is_deleted.is_(False),
            Message.chat_id == chat.id,
        )
    )
    result = await db_session.execute(new_messages_query)
    new_messages_count: int = result.scalar_one_or_none()
    if new_messages_count:
        has_new_messages = True

    return GetDirectChatSchema(
        chat_guid=chat.guid,
        chat_type=chat.chat_type,
        created_at=chat.created_at,
        updated_at=chat.updated_at,
        users=chat.users,
        has_new_messages=has_new_messages,
        new_messages_count=new_messages_count,
    )


async def get_unread_messages_count(db_session: AsyncSession, *, user_id: int, chat: Chat) -> int:
    # Get the user's last read message ID in the chat
    user_read_status = next((rs for rs in chat.read_statuses if rs.user_id == user_id), None)
    if not user_read_status:
        return 0  # User has no read status in this chat

    user_last_read_message_id = user_read_status.last_read_message_id

    # Count the number of unread messages for the user
    query = select(func.count()).where(
        and_(
            Message.chat_id == chat.id,
            Message.is_deleted.is_(False),
            Message.id > user_last_read_message_id,
        )
    )

    result = await db_session.execute(query)
    unread_messages_count = result.scalar()

    return unread_messages_count
