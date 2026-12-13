from datetime import datetime

from pydantic import UUID4, BaseModel, Field

# matches the length of the Message.content column
MESSAGE_MAX_LENGTH = 5000


class ReceiveMessageSchema(BaseModel):
    user_guid: UUID4 | None = None  # ignored: the sender is always the authenticated user
    chat_guid: UUID4
    content: str = Field(min_length=1, max_length=MESSAGE_MAX_LENGTH)
    # set by the sending client and echoed back, so it can match the confirmation to its pending message
    client_message_id: str | None = Field(default=None, max_length=64)


class SendMessageSchema(BaseModel):
    type: str = "new"
    message_guid: UUID4
    user_guid: UUID4
    chat_guid: UUID4
    content: str
    created_at: datetime
    is_read: bool | None = False
    client_message_id: str | None = None


class MessageReadSchema(BaseModel):
    type: str
    chat_guid: UUID4
    message_guid: UUID4


class UserTypingSchema(BaseModel):
    type: str
    chat_guid: UUID4
    user_guid: UUID4 | None = None  # overwritten with the authenticated user's guid


class NewChatCreated(BaseModel):
    type: str = "new_chat_created"
    chat_id: int  # need to pass for guid/id mapping [chats variable]
    chat_guid: UUID4
    created_at: datetime
    updated_at: datetime
    friend: dict
    has_new_messages: bool
    new_messages_count: int


class AddUserToChatSchema(BaseModel):
    chat_guid: UUID4
    chat_id: int | None = None  # ignored: the chat id is always resolved on the server


class NotifyChatRemovedSchema(BaseModel):
    type: str = "chat_deleted"
    chat_guid: UUID4
