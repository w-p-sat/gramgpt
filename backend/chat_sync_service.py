from datetime import datetime, timezone

from pydantic import BaseModel, Field
from sqlalchemy import String, cast, literal, select, update
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.ext.asyncio import AsyncSession

from models import TelegramAccount, TelegramAccountChat, TelegramChat, TelegramChatSyncState
from telegram_service import AccountDialog, list_account_dialogs


SYNC_ROLES = ("monitoring", "recruiting")


class ChatSyncConflict(Exception):
    pass


class SyncedChat(BaseModel):
    telegram_chat_id: int
    title: str
    username: str | None
    chat_type: str
    active: bool
    rights: dict[str, bool | None] | None
    last_seen_at: datetime


class AccountChatSnapshot(BaseModel):
    account_id: int
    last_synced_at: datetime | None
    chats: list[SyncedChat]


class CatalogAccount(BaseModel):
    account_id: int
    name: str
    active: bool
    last_synced_at: datetime | None


class CatalogChat(BaseModel):
    telegram_chat_id: int
    title: str
    username: str | None
    chat_type: str
    accounts: list[CatalogAccount] = Field(default_factory=list)


async def get_chat_catalog(db: AsyncSession) -> list[CatalogChat]:
    rows = await db.execute(
        select(
            TelegramChat, TelegramAccount.id, TelegramAccount.name,
            TelegramAccountChat.active, TelegramChatSyncState.last_synced_at,
        )
        .outerjoin(TelegramAccountChat, TelegramChat.telegram_chat_id == TelegramAccountChat.telegram_chat_id)
        .outerjoin(TelegramAccount, TelegramAccount.id == TelegramAccountChat.account_id)
        .outerjoin(TelegramChatSyncState, TelegramChatSyncState.account_id == TelegramAccount.id)
        .order_by(TelegramChat.title, TelegramChat.telegram_chat_id, TelegramAccount.name, TelegramAccount.id)
    )
    catalog: dict[int, CatalogChat] = {}
    for chat, account_id, name, active, last_synced_at in rows:
        entry = catalog.get(chat.telegram_chat_id)
        if entry is None:
            entry = catalog[chat.telegram_chat_id] = CatalogChat(
                telegram_chat_id=chat.telegram_chat_id, title=chat.title,
                username=chat.username, chat_type=chat.chat_type,
            )
        if account_id is not None:
            entry.accounts.append(CatalogAccount(
                account_id=account_id, name=name, active=active,
                last_synced_at=last_synced_at.replace(tzinfo=timezone.utc) if last_synced_at else None,
            ))
    return list(catalog.values())


async def get_chat_snapshot(db: AsyncSession, account_id: int) -> AccountChatSnapshot:
    result = await db.execute(
        select(TelegramChatSyncState.last_synced_at, TelegramAccountChat, TelegramChat)
        .select_from(TelegramChatSyncState)
        .outerjoin(TelegramAccountChat, TelegramAccountChat.account_id == TelegramChatSyncState.account_id)
        .outerjoin(TelegramChat, TelegramChat.telegram_chat_id == TelegramAccountChat.telegram_chat_id)
        .where(TelegramChatSyncState.account_id == account_id)
        .order_by(TelegramAccountChat.active.desc(), TelegramChat.title, TelegramChat.telegram_chat_id)
    )
    rows = result.all()
    return AccountChatSnapshot(
        account_id=account_id,
        last_synced_at=rows[0][0].replace(tzinfo=timezone.utc) if rows else None,
        chats=[
            SyncedChat(
                telegram_chat_id=chat.telegram_chat_id, title=chat.title,
                username=chat.username, chat_type=chat.chat_type, active=membership.active,
                rights=membership.rights if membership.active else None,
                last_seen_at=membership.last_seen_at.replace(tzinfo=timezone.utc),
            )
            for _, membership, chat in rows
            if membership is not None
        ],
    )


async def save_dialogs(
    db: AsyncSession, account_id: int, phone: str, created_at: str,
    started_at: datetime, dialogs: list[AccountDialog],
) -> None:
    completed_at = datetime.now(timezone.utc).replace(tzinfo=None)
    eligible = select(TelegramAccount.id, literal(started_at), literal(completed_at)).where(
        TelegramAccount.id == account_id,
        TelegramAccount.phone == phone,
        cast(TelegramAccount.created_at, String) == created_at,
        TelegramAccount.enabled.is_(True),
        TelegramAccount.status == "connected",
        TelegramAccount.role.in_(SYNC_ROLES),
    )
    state = insert(TelegramChatSyncState).from_select(
        ["account_id", "started_at", "last_synced_at"], eligible,
    )
    accepted = await db.scalar(state.on_conflict_do_update(
        index_elements=[TelegramChatSyncState.account_id],
        set_={"started_at": started_at, "last_synced_at": completed_at},
        where=TelegramChatSyncState.started_at < started_at,
    ).returning(TelegramChatSyncState.account_id))
    if accepted is None:
        raise ChatSyncConflict

    await db.execute(update(TelegramAccountChat).where(
        TelegramAccountChat.account_id == account_id,
        TelegramAccountChat.active.is_(True),
    ).values(active=False))
    if dialogs:
        chats = insert(TelegramChat)
        await db.execute(chats.on_conflict_do_update(
            index_elements=[TelegramChat.telegram_chat_id],
            set_={
                "title": chats.excluded.title,
                "username": chats.excluded.username,
                "chat_type": chats.excluded.chat_type,
                "observed_at": chats.excluded.observed_at,
            },
            where=TelegramChat.observed_at <= chats.excluded.observed_at,
        ), [
            {"telegram_chat_id": chat.chat_id, "title": chat.title, "username": chat.username,
             "chat_type": chat.chat_type, "observed_at": started_at}
            for chat in dialogs
        ])
        memberships = insert(TelegramAccountChat)
        await db.execute(memberships.on_conflict_do_update(
            index_elements=[TelegramAccountChat.account_id, TelegramAccountChat.telegram_chat_id],
            set_={"active": True, "rights": memberships.excluded.rights, "last_seen_at": completed_at},
        ), [
            {"account_id": account_id, "telegram_chat_id": chat.chat_id, "active": True,
             "rights": chat.rights, "last_seen_at": completed_at}
            for chat in dialogs
        ])
    await db.commit()


async def sync_account_chats(db: AsyncSession, account: TelegramAccount) -> AccountChatSnapshot:
    account_id, phone = account.id, account.phone
    created_at = await db.scalar(select(cast(TelegramAccount.created_at, String)).where(
        TelegramAccount.id == account_id,
    ))
    await db.rollback()
    if created_at is None:
        raise ChatSyncConflict
    started_at = datetime.now(timezone.utc).replace(tzinfo=None)
    dialogs = await list_account_dialogs(phone)
    await save_dialogs(db, account_id, phone, created_at, started_at, dialogs)
    return await get_chat_snapshot(db, account_id)
