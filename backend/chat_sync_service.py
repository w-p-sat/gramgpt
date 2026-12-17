import re
from datetime import datetime, timezone
from typing import Literal

from pydantic import BaseModel, Field, StrictBool
from sqlalchemy import String, cast, literal, select, update
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.ext.asyncio import AsyncSession

from models import (
    TelegramAccount, TelegramAccountAvailability, TelegramAccountChat, TelegramChat, TelegramChatSyncState,
    TelegramSourcePermission, TelegramSourceReference,
)
from telegram_service import AccountDialog, list_account_dialogs


SYNC_ROLES = ("monitoring", "recruiting")
PUBLIC_SOURCE_URL = re.compile(r"(?:https?://)?(?:t\.me|telegram\.me)/([a-z0-9_]+)/?", re.IGNORECASE | re.ASCII)
USERNAME_REFERENCE = re.compile(r"[a-z][a-z0-9_]{3,30}[a-z0-9]", re.IGNORECASE | re.ASCII)
ID_REFERENCE = re.compile(r"-?[0-9]{1,19}")
SourceOperation = Literal["monitoring", "ai_analysis", "recruiting_publication", "candidate_inquiry", "parser_read",
                          "author_stats", "author_contacts"]


class SourcePermissionUpdate(BaseModel):
    allowed: StrictBool


class SourcePermissions(BaseModel):
    monitoring: bool = False
    ai_analysis: bool = False
    recruiting_publication: bool = False


async def set_source_permission(
    db: AsyncSession, chat_id: int, operation: SourceOperation, allowed: bool,
) -> bool:
    chat = await db.get(TelegramChat, chat_id)
    if chat is None or (operation == "candidate_inquiry" and chat.chat_type != "private"):
        return False
    if operation == "parser_read" and chat.chat_type not in ("group", "supergroup", "channel"):
        return False
    if operation in ("author_stats", "author_contacts") and chat.chat_type not in ("group", "supergroup"):
        return False
    await write_source_permission(db, chat_id, operation, allowed)
    await db.commit()
    return True


async def write_source_permission(db: AsyncSession, chat_id: int, operation: SourceOperation, allowed: bool) -> None:
    statement = insert(TelegramSourcePermission).values(
        telegram_chat_id=chat_id, operation=operation, allowed=allowed,
    )
    await db.execute(statement.on_conflict_do_update(
        index_elements=[TelegramSourcePermission.telegram_chat_id, TelegramSourcePermission.operation],
        set_={"allowed": statement.excluded.allowed},
    ))


class SourceImportRequest(BaseModel):
    entries: list[str] = Field(min_length=1, max_length=500)


class SourceImportResult(BaseModel):
    added: int
    duplicates: int
    invalid_rows: list[int]


def normalize_source_reference(entry: str) -> str | None:
    entry = entry.strip()
    if ID_REFERENCE.fullmatch(entry):
        identifier = int(entry)
        if identifier and -(2**63) <= identifier < 2**63:
            return str(identifier)
    url = PUBLIC_SOURCE_URL.fullmatch(entry)
    username = url[1] if url else entry.removeprefix("@")
    return f"@{username.lower()}" if USERNAME_REFERENCE.fullmatch(username) else None


async def get_source_references(db: AsyncSession, limit: int | None = None, offset: int = 0) -> list[str]:
    statement = select(TelegramSourceReference.reference).order_by(TelegramSourceReference.reference)
    return list(await db.scalars(statement.limit(limit).offset(offset)))


async def import_source_references(db: AsyncSession, entries: list[str]) -> SourceImportResult:
    invalid_rows = []
    references = set()
    for row, entry in enumerate(entries, start=1):
        reference = normalize_source_reference(entry)
        if reference is None:
            invalid_rows.append(row)
        else:
            references.add(reference)

    added = 0
    if references:
        statement = insert(TelegramSourceReference).values([{"reference": item} for item in sorted(references)])
        inserted = await db.scalars(statement.on_conflict_do_nothing().returning(TelegramSourceReference.reference))
        added = len(inserted.all())
        await db.commit()
    return SourceImportResult(added=added, duplicates=len(entries) - len(invalid_rows) - added, invalid_rows=invalid_rows)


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
    enabled: bool
    role: str | None
    status: str
    rights: dict[str, bool | None] | None
    available: bool
    last_synced_at: datetime | None


class CatalogChat(BaseModel):
    telegram_chat_id: int
    title: str
    username: str | None
    chat_type: str
    accounts: list[CatalogAccount] = Field(default_factory=list)
    permissions: SourcePermissions = Field(default_factory=SourcePermissions)


async def get_chat_catalog(db: AsyncSession, chat_ids: list[int] | None = None) -> list[CatalogChat]:
    permission_query = select(TelegramSourcePermission)
    if chat_ids is not None:
        permission_query = permission_query.where(TelegramSourcePermission.telegram_chat_id.in_(chat_ids))
    permissions: dict[int, dict[str, bool]] = {}
    for permission in await db.scalars(permission_query):
        permissions.setdefault(permission.telegram_chat_id, {})[permission.operation] = permission.allowed

    statement = (
        select(
            TelegramChat, TelegramAccount, TelegramAccountChat,
            TelegramChatSyncState.last_synced_at, TelegramAccountAvailability.state,
        )
        .outerjoin(TelegramAccountChat, TelegramChat.telegram_chat_id == TelegramAccountChat.telegram_chat_id)
        .outerjoin(TelegramAccount, TelegramAccount.id == TelegramAccountChat.account_id)
        .outerjoin(TelegramChatSyncState, TelegramChatSyncState.account_id == TelegramAccount.id)
        .outerjoin(TelegramAccountAvailability, TelegramAccountAvailability.account_id == TelegramAccount.id)
        .order_by(TelegramChat.title, TelegramChat.telegram_chat_id, TelegramAccount.name, TelegramAccount.id)
    )
    if chat_ids is not None:
        statement = statement.where(TelegramChat.telegram_chat_id.in_(chat_ids))
    rows = await db.execute(statement)
    catalog: dict[int, CatalogChat] = {}
    for chat, account, membership, last_synced_at, health in rows:
        entry = catalog.get(chat.telegram_chat_id)
        if entry is None:
            entry = catalog[chat.telegram_chat_id] = CatalogChat(
                telegram_chat_id=chat.telegram_chat_id, title=chat.title,
                username=chat.username, chat_type=chat.chat_type,
                permissions=SourcePermissions.model_validate(permissions.get(chat.telegram_chat_id, {})),
            )
        if account is not None:
            rights = membership.rights if membership.active else None
            entry.accounts.append(CatalogAccount(
                account_id=account.id, name=account.name, active=membership.active,
                enabled=account.enabled, role=account.role, status=account.status, rights=rights,
                available=(
                    account.enabled and account.status == "connected"
                    and health in (None, "available")
                    and rights is not None and rights.get("can_read") is True
                ),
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
