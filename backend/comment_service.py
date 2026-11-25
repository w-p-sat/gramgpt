from telethon import TelegramClient
from telethon.tl.functions.messages import GetDiscussionMessageRequest
from telethon.utils import get_peer_id

from config import TELEGRAM_API_ID, TELEGRAM_API_HASH
from telegram_service import get_session_path


async def get_post_comments(phone: str, channel: str, post_id: int):
    client = TelegramClient(
        str(get_session_path(phone)),
        TELEGRAM_API_ID,
        TELEGRAM_API_HASH
    )

    try:
        await client.connect()

        if not await client.is_user_authorized():
            raise ValueError("Telegram-акаунт не авторизований")

        channel_entity = await client.get_entity(channel)

        discussion = await client(
            GetDiscussionMessageRequest(
                peer=channel_entity,
                msg_id=post_id
            )
        )

        if not discussion.messages:
            raise ValueError("Обговорення для цього допису не знайдено")

        channel_id = get_peer_id(channel_entity)

        discussion_chat = next(
            (
                chat for chat in discussion.chats
                if get_peer_id(chat) != channel_id
            ),
            None
        )

        if discussion_chat is None:
            raise ValueError("Не вдалося знайти групу обговорення")

        discussion_chat_id = get_peer_id(discussion_chat)

        root_message = next(
            (
                message for message in discussion.messages
                if get_peer_id(message.peer_id) == discussion_chat_id
            ),
            None
        )

        if root_message is None:
            raise ValueError("Не вдалося знайти початкове повідомлення")

        comments = await client.get_messages(
            discussion_chat,
            reply_to=root_message.id,
            limit=100
        )

        return [
            {
                "id": comment.id,
                "sender_id": comment.sender_id,
                "text": comment.message or "",
                "date": comment.date.isoformat() if comment.date else None
            }
            for comment in reversed(comments)
        ]

    finally:
        if client.is_connected():
            await client.disconnect()