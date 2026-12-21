"""Групи вибраних акаунтів для вкладки «Кампанія»: лише читання збереженого каталогу, без звернень до Telegram.

Членство й права беруться з останньої синхронізації акаунта, погодження — з чинних перевірок розсилок
(`approval_states`), стан гілок форумів — з `topic_states`. Нічого не змінює й не дозволяє публікацій:
перед надсиланням усі умови, як і раніше, перевіряють симуляція та координатор.
"""
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, select

from mailing_approvals import GROUPS, approval_states
from mailing_models import MailingSourceApproval
from mailing_topics import topic_states
from models import TelegramAccountChat, TelegramChat, TelegramChatSyncState

BATCH = 500
RIGHTS = {"read": "can_read", "text": "can_send_text", "photo": "can_send_photos", "video": "can_send_videos",
          "document": "can_send_docs", "sticker": "can_send_stickers"}


class AccountGroupsQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")
    account_ids: list[Annotated[int, Field(gt=0, lt=2**63)]] = Field(max_length=5000)
    # Групи кампанії, яких може не бути в жодного вибраного акаунта.
    chat_ids: list[Annotated[int, Field(ge=-(2**63), lt=0)]] = Field(default_factory=list, max_length=100)


def batches(values):
    values = list(values)
    return (values[start:start + BATCH] for start in range(0, len(values), BATCH))


def utc_stamp(value):
    return value.isoformat() + "Z" if value else None


def add_account_group_routes(router, DB):
    @router.get("/accounts/group-counts")
    async def group_counts(db: DB):
        """Кількість груп кожного акаунта за останньою синхронізацією."""
        rows = await db.execute(select(TelegramAccountChat.account_id, func.count()).join(
            TelegramChat, TelegramChat.telegram_chat_id == TelegramAccountChat.telegram_chat_id,
        ).where(TelegramAccountChat.active.is_(True), TelegramChat.chat_type.in_(GROUPS))
            .group_by(TelegramAccountChat.account_id))
        counts = dict(rows.all())
        synced = dict((await db.execute(select(TelegramChatSyncState.account_id,
                                               TelegramChatSyncState.last_synced_at))).all())
        return {account_id: {"groups": counts.get(account_id, 0), "synced_at": utc_stamp(synced.get(account_id))}
                for account_id in counts.keys() | synced.keys()}

    @router.post("/sources/by-accounts")
    async def groups_by_accounts(data: AccountGroupsQuery, db: DB):
        """Групи, у яких уже перебуває кожен вибраний акаунт, з правами, погодженням і станом гілок."""
        account_ids = list(dict.fromkeys(data.account_ids))
        accounts = {account_id: [] for account_id in account_ids}
        rows = await db.execute(select(
            TelegramAccountChat.account_id, TelegramAccountChat.telegram_chat_id, TelegramAccountChat.rights,
        ).join(TelegramChat, TelegramChat.telegram_chat_id == TelegramAccountChat.telegram_chat_id).where(
            TelegramAccountChat.account_id.in_(account_ids), TelegramAccountChat.active.is_(True),
            TelegramChat.chat_type.in_(GROUPS), TelegramChat.telegram_chat_id < 0,
        ).order_by(TelegramChat.title, TelegramChat.telegram_chat_id))
        chat_ids = set(data.chat_ids)
        for account_id, chat_id, rights in rows:
            chat_ids.add(chat_id)
            accounts[account_id].append({"chat_id": chat_id, "rights": [
                name for name, key in RIGHTS.items() if (rights or {}).get(key) is True]})
        synced = dict((await db.execute(select(
            TelegramChatSyncState.account_id, TelegramChatSyncState.last_synced_at,
        ).where(TelegramChatSyncState.account_id.in_(account_ids)))).all())
        groups = {}
        for batch in batches(sorted(chat_ids)):
            states = await approval_states(db, batch)
            topics = {item["chat_id"]: item for item in await topic_states(db, batch)}
            for chat, approval in await db.execute(select(TelegramChat, MailingSourceApproval).outerjoin(
                    MailingSourceApproval, MailingSourceApproval.chat_id == TelegramChat.telegram_chat_id,
            ).where(TelegramChat.telegram_chat_id.in_(batch))):
                topic = topics.get(chat.telegram_chat_id)
                groups[chat.telegram_chat_id] = {
                    "chat_id": chat.telegram_chat_id, "title": chat.title, "username": chat.username,
                    "approval": states[chat.telegram_chat_id],
                    "topic": {"state": topic["state"], "title": topic["topic_title"]} if topic else None,
                    "media": [name for name in ("photo", "video", "document", "sticker")
                              if approval is not None and getattr(approval, f"allow_{name}")],
                }
        return {"accounts": [{"account_id": account_id, "synced_at": utc_stamp(synced.get(account_id)),
                              "groups": accounts[account_id]} for account_id in account_ids],
                "groups": sorted(groups.values(), key=lambda item: ((item["title"] or "").casefold(), item["chat_id"]))}
