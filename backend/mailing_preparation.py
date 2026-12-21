"""Підготовка груп для модуля «Чат-розсилки».

Імпорт @username і t.me-посилань у кампанію, облік наявного членства акаунтів, вступ до погоджених груп
лише за явним підтвердженням оператора та перевірка нового учасника перед першою публікацією.
CAPTCHA та інші антибот-перевірки оператор проходить вручну; GramGPT їх не обходить.
"""

import asyncio
import logging
import re
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from datetime import timedelta
from uuid import uuid4
from typing import Annotated, Literal

from fastapi import HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field, StrictBool
from sqlalchemy import and_, delete, func, or_, select, update
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.ext.asyncio import async_sessionmaker
from starlette.responses import StreamingResponse
import mailing_topics
import telegram_service
from telethon import errors
from telethon.tl.functions.channels import JoinChannelRequest
from telethon.tl.types import Channel, Chat
from telethon.utils import get_peer_id

from account_antispam import antispam_blocked, record_publication_block
from automation_control import account_restricted, automation_allowed
from chat_sync_service import ChatSyncConflict, normalize_source_reference, sync_account_chats
from config import TELEGRAM_API_HASH, TELEGRAM_API_ID
from mailing_groups import ACCOUNT_BLOCKS, MANUAL_RECOVERY, MEMBERSHIP_HOLD, rules_forbid_ads, telegram_failure
from mailing_models import (
    MailingExcludedGroup, MailingGroupCategory, MailingImportReference, MailingMembership, MailingProfile, MailingRun,
    MailingSourceApproval,
)
from mailing_service import MailingOptions, account_pace, get_options, imported_group_ids
from models import (
    CoordinatorRestriction, RecruitingSourcePolicy, TelegramAccount, TelegramAccountAvailability, TelegramAccountChat,
    TelegramChat, TelegramChatSyncState, TelegramSourcePermission,
)
from parser_api import stamp
from parser_exports import MEDIA_TYPES, csv_line, stream_xlsx
from parser_service import write_transaction
from telegram_service import (
    AccountDialog, DialogSyncError, account_dialog, get_session_path, guarded_telegram_read, serialized_telegram_session,
    telegram_read_retry_after,
)
from vacancy_api import utc_now

logger = logging.getLogger(__name__)

GROUPS = ("group", "supergroup")
ACTIVE_RUNS = ("running", "paused")
CAMPAIGN_LIMIT = 100
# Стани членства акаунта в групі.
MEMBERSHIP_STATES = ("member", "not_member", "join_queued", "joined", "captcha_required", "join_pending",
                     "telegram_restricted", "join_failed")
# Підсумковий стан підготовки групи.
GROUP_STATES = ("ready", "posting_allowed", "posting_forbidden", "member", "not_member", "join_queued", "joined",
                "captcha_required", "join_pending", "telegram_restricted", "join_failed")
# Групи, що потребують дій оператора.
MANUAL_STATES = ("captcha_required", "join_pending", "posting_forbidden", "telegram_restricted", "join_failed")
NEW_MEMBER_HOLD = timedelta(minutes=10)
JOIN_INTERVAL = timedelta(minutes=3)
JOIN_DAILY_LIMIT = 20
JOIN_RETRY = timedelta(minutes=10)
JOIN_ATTEMPTS = 3
JOIN_TIMEOUT = 45
PENDING_RECHECK = timedelta(minutes=30)
CHECK_RETRY = timedelta(minutes=10)
TOO_MANY_CHANNELS = timedelta(days=7)
RESOLVE_BATCH = 20
RESOLVE_PAUSE = 1.5
# Масове оновлення статусів: пауза між читаннями Telegram і максимум записів про помилки у відповіді.
REFRESH_PAUSE = 1.5
REFRESH_TIMEOUT = 30
REFRESH_REPORT_LIMIT = 200
WORKER_INTERVAL = 5
INVITE_LINK = re.compile(r"(?:t\.me|telegram\.me)/(?:\+|joinchat/)", re.IGNORECASE)
ChatID = Annotated[int, Field(ge=-(2**63), lt=0)]
Identity = Annotated[int, Field(gt=0, le=2**63 - 1)]

PREPARATION_FIELDS = ("chat_id", "title", "username", "link", "status", "reason", "campaigns", "account_id", "account",
                      "membership", "posting", "membership_reason", "joined_at", "verify_after", "retry_at")
GROUP_EXPORT_FIELDS = ("chat_id", "title", "username", "link", "status", "reason", "campaigns", "members", "accounts")


def link(username):
    return f"https://t.me/{username}" if username else None


def chunks(values, size=500):
    values = list(values)
    for index in range(0, len(values), size):
        yield values[index:index + size]


# ---------------------------------------------------------------------------
# Telegram: лише читання сутності та вступ до публічної групи. Без обходу CAPTCHA й заявок.
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class GroupProbe:
    chat_id: int
    title: str
    username: str | None
    chat_type: str
    member: bool
    join_request: bool
    dialog: AccountDialog | None
    muted: bool
    group_forbidden: bool
    forum: bool = False
    topics: tuple | None = None  # гілки форуму; None — не читалися


def describe_entity(entity) -> GroupProbe | None:
    if not isinstance(entity, (Chat, Channel)):
        return None
    chat_type = "channel" if isinstance(entity, Channel) and entity.broadcast else (
        "supergroup" if isinstance(entity, Channel) else "group")
    member = not getattr(entity, "left", False)
    defaults = getattr(entity, "default_banned_rights", None)
    own = getattr(entity, "banned_rights", None)
    return GroupProbe(
        chat_id=get_peer_id(entity), title=entity.title, username=getattr(entity, "username", None),
        chat_type=chat_type, member=member, join_request=bool(getattr(entity, "join_request", False)),
        dialog=account_dialog(entity) if member else None,
        muted=bool(own and (own.send_messages or own.send_plain)),
        group_forbidden=bool(defaults and (defaults.send_messages or defaults.send_plain)),
        forum=bool(getattr(entity, "forum", False)),
    )


def telegram_client(phone):
    # Через telegram_service: спільна підміна клієнта в тестах забороняє реальні запити й тут.
    return telegram_service.TelegramClient(str(get_session_path(phone)), TELEGRAM_API_ID, TELEGRAM_API_HASH,
                          receive_updates=False, flood_sleep_threshold=0, request_retries=0)


@guarded_telegram_read
async def probe_mailing_group(phone: str, reference) -> GroupProbe | None:
    """Читає групу за @username або ID. None — групу не знайдено або доступу немає."""
    client = telegram_client(phone)
    try:
        await client.connect()
        if not await client.is_user_authorized():
            raise DialogSyncError("unauthorized")
        try:
            entity = await client.get_entity(reference)
        except (errors.UsernameNotOccupiedError, errors.UsernameInvalidError, errors.ChannelPrivateError,
                errors.ChannelInvalidError, ValueError):
            return None
        probe = describe_entity(entity)
        if probe is not None and probe.forum:
            try:
                topics = await mailing_topics.read_forum_topics(client, entity)
            except errors.FloodWaitError:
                raise
            except errors.RPCError:
                topics = None  # перелік гілок недоступний: група лишається в резерві
            probe = replace(probe, topics=topics)
        return probe
    finally:
        await client.disconnect()


@serialized_telegram_session
async def join_mailing_group(phone: str, username: str) -> tuple[str, GroupProbe | None]:
    """Вступ до публічної групи. Повертає ("joined" | "already" | "not_group", дані групи)."""
    client = telegram_client(phone)
    try:
        await client.connect()
        if not await client.is_user_authorized():
            raise DialogSyncError("unauthorized")
        entity = await client.get_entity(username)
        probe = describe_entity(entity)
        if probe is None or probe.chat_type not in GROUPS:
            return "not_group", probe
        if probe.member:
            return "already", probe
        await client(JoinChannelRequest(entity))
        return "joined", probe
    finally:
        await client.disconnect()


def join_failure(error):
    """Повертає (стан, причина, обмеження) для відмови під час вступу; None — результат невідомий.

    Обмеження: (scope, причина, тривалість). scope "account" зупиняє всі операції акаунта,
    "mailing_join" — лише вступи. Операції не передаються іншим акаунтам.
    """
    if isinstance(error, errors.InviteRequestSentError):
        return "join_pending", "admin_approval", None
    if isinstance(error, errors.UserAlreadyParticipantError):
        return "joined", None, None
    if isinstance(error, errors.FloodWaitError):
        return "join_queued", "flood_wait", ("mailing_join", "flood_wait", timedelta(seconds=max(1, error.seconds)))
    if isinstance(error, DialogSyncError):
        if error.category == "rate_limit":
            return "join_queued", "flood_wait", ("mailing_join", "flood_wait",
                                                 timedelta(seconds=max(1, error.retry_after or 60)))
        if error.category == "unauthorized":
            return "telegram_restricted", "account_unauthorized", (
                "account", "account_unauthorized", ACCOUNT_BLOCKS["account_unauthorized"])
        return None
    if isinstance(error, errors.ChannelsTooMuchError):
        return "telegram_restricted", "channels_too_much", ("mailing_join", "channels_too_much", TOO_MANY_CHANNELS)
    if isinstance(error, (errors.ChannelPrivateError, errors.ChannelInvalidError, errors.InviteHashExpiredError)):
        return "join_failed", "join_forbidden", None
    if isinstance(error, (errors.UsernameNotOccupiedError, errors.UsernameInvalidError)):
        return "join_failed", "not_found", None
    failure = telegram_failure(error)
    if failure and failure[1] == "account":
        return "telegram_restricted", failure[0], ("account", failure[0], ACCOUNT_BLOCKS.get(failure[0]))
    return None


# ---------------------------------------------------------------------------
# Стан підготовки
# ---------------------------------------------------------------------------

async def restrict_account(db, account_id, scope, reason, hold, now):
    retry_at = now + (hold or timedelta(hours=24))
    statement = insert(CoordinatorRestriction).values(
        scope=scope, subject_id=account_id, operation="", retry_at=retry_at, reason=reason, task_id=None,
    )
    await db.execute(statement.on_conflict_do_update(
        index_elements=["scope", "subject_id", "operation"],
        set_={"retry_at": retry_at, "reason": reason, "task_id": None, "recovered_at": None},
        where=or_(CoordinatorRestriction.retry_at < retry_at, CoordinatorRestriction.recovered_at.is_not(None)),
    ))


def join_blocked(account_id, now):
    """SQL-умова: Telegram тимчасово обмежив вступи акаунта (FloodWait, забагато груп)."""
    return select(CoordinatorRestriction.subject_id).where(
        CoordinatorRestriction.scope == "mailing_join", CoordinatorRestriction.subject_id == account_id,
        CoordinatorRestriction.retry_at > now,
    ).correlate_except(CoordinatorRestriction).exists()


async def store_membership(db, account_id, chat_id, rights, now, active=True):
    statement = insert(TelegramAccountChat).values(
        account_id=account_id, telegram_chat_id=chat_id, active=active, rights=rights or {}, last_seen_at=now,
    )
    await db.execute(statement.on_conflict_do_update(
        index_elements=[TelegramAccountChat.account_id, TelegramAccountChat.telegram_chat_id],
        set_={"active": active, "rights": statement.excluded.rights, "last_seen_at": now},
    ))


async def store_chat(db, probe: GroupProbe, now):
    statement = insert(TelegramChat).values(
        telegram_chat_id=probe.chat_id, title=probe.title, username=probe.username, chat_type=probe.chat_type,
        observed_at=now,
    )
    await db.execute(statement.on_conflict_do_update(
        index_elements=[TelegramChat.telegram_chat_id],
        set_={"title": probe.title, "username": probe.username, "chat_type": probe.chat_type, "observed_at": now},
    ))


async def source_reasons(db, chat_ids):
    """Причина, через яку група ще не погоджена для розсилки (None — погоджена)."""
    approvals, policies, permissions, excluded, categories = {}, {}, {}, set(), {}
    for part in chunks(chat_ids):
        approvals.update({row.chat_id: row for row in await db.scalars(
            select(MailingSourceApproval).where(MailingSourceApproval.chat_id.in_(part)))})
        policies.update({row.telegram_chat_id: row for row in await db.scalars(
            select(RecruitingSourcePolicy).where(RecruitingSourcePolicy.telegram_chat_id.in_(part)))})
        permissions.update({row.telegram_chat_id: row.allowed for row in await db.scalars(
            select(TelegramSourcePermission).where(TelegramSourcePermission.telegram_chat_id.in_(part),
                                                   TelegramSourcePermission.operation == "recruiting_publication"))})
        excluded.update(await db.scalars(select(MailingExcludedGroup.chat_id).where(MailingExcludedGroup.chat_id.in_(part))))
        categories.update({row.chat_id: row for row in await db.scalars(
            select(MailingGroupCategory).where(MailingGroupCategory.chat_id.in_(part)))})
    result = {}
    for chat_id in chat_ids:
        policy, approval, category = policies.get(chat_id), approvals.get(chat_id), categories.get(chat_id)
        if chat_id in excluded:
            result[chat_id] = "source_excluded"
        elif category and category.category == "rejected":
            result[chat_id] = "source_rejected"
        elif not (policy and approval and approval.enabled and approval.policy_updated_at == policy.updated_at
                  and permissions.get(chat_id)):
            result[chat_id] = "source_not_approved"
        elif rules_forbid_ads(policy.rules) and not (category and category.manual and category.category == "verified"):
            result[chat_id] = "ads_forbidden"
        else:
            result[chat_id] = None
    return result


async def account_context(db, account_ids, now):
    accounts = {}
    for part in chunks(account_ids):
        for identity, name, status, enabled, availability in await db.execute(
            select(TelegramAccount.id, TelegramAccount.name, TelegramAccount.status, TelegramAccount.enabled,
                   TelegramAccountAvailability.state).outerjoin(TelegramAccountAvailability)
            .where(TelegramAccount.id.in_(part))
        ):
            accounts[identity] = {"name": name, "status": status, "enabled": enabled, "availability": availability}
    restrictions, join_blocks = {}, {}
    for part in chunks(account_ids):
        for row in await db.scalars(select(CoordinatorRestriction).where(
            CoordinatorRestriction.subject_id.in_(part),
            or_(and_(CoordinatorRestriction.scope == "account",
                     or_(CoordinatorRestriction.retry_at > now, CoordinatorRestriction.recovered_at.is_(None))),
                and_(CoordinatorRestriction.scope == "mailing_join", CoordinatorRestriction.retry_at > now)),
        )):
            (restrictions if row.scope == "account" else join_blocks)[row.subject_id] = row
    issues = {}
    for identity, item in accounts.items():
        restriction = restrictions.get(identity)
        if not item["enabled"]:
            issues[identity] = "disabled"
        elif item["status"] != "connected":
            issues[identity] = item["status"] or "disconnected"
        elif item["availability"] not in (None, "available"):
            issues[identity] = item["availability"]
        elif restriction:
            issues[identity] = restriction.reason
    return accounts, restrictions, join_blocks, issues


def pair_state(member, prep):
    """Стан членства акаунта в групі та можливість публікувати."""
    checking = bool(prep and prep.status == "joined" and prep.verified_at is None)
    if prep and (prep.status in MEMBERSHIP_HOLD or checking):
        state = prep.status
    elif member is not None:
        state = "joined" if prep and prep.status == "joined" else "member"
    elif prep and prep.status in ("join_queued", "telegram_restricted", "join_failed", "not_member"):
        state = prep.status
    else:
        state = "not_member"
    posting = None
    if member is not None:
        rights = member.rights or {}
        posting = "allowed" if rights.get("can_read") and rights.get("can_send_text") else "forbidden"
    return state, posting, checking


async def preparation_view(db, chat_accounts, now, campaigns=None, *, selected_accounts=()):
    """chat_accounts: {chat_id: [account_id, ...]} у потрібному порядку. Повертає список станів груп."""
    chat_ids = list(chat_accounts)
    account_ids = sorted(set(selected_accounts).union(account for accounts in chat_accounts.values() for account in accounts))
    chats = {}
    for part in chunks(chat_ids):
        chats.update({row.telegram_chat_id: row for row in await db.scalars(
            select(TelegramChat).where(TelegramChat.telegram_chat_id.in_(part)))})
    reasons = await source_reasons(db, chat_ids)
    accounts, restrictions, join_blocks, issues = await account_context(db, account_ids, now)
    members, preps = {}, {}
    for part in chunks(chat_ids):
        if not account_ids:
            break
        members.update({(row.account_id, row.telegram_chat_id): row for row in await db.scalars(
            select(TelegramAccountChat).where(TelegramAccountChat.telegram_chat_id.in_(part),
                                              TelegramAccountChat.account_id.in_(account_ids),
                                              TelegramAccountChat.active.is_(True)))})
        preps.update({(row.account_id, row.chat_id): row for row in await db.scalars(
            select(MailingMembership).where(MailingMembership.chat_id.in_(part),
                                            MailingMembership.account_id.in_(account_ids)))})
    result = []
    for chat_id in chat_ids:
        chat = chats.get(chat_id)
        rows = []
        for account_id in chat_accounts[chat_id]:
            member, prep = members.get((account_id, chat_id)), preps.get((account_id, chat_id))
            state, posting, checking = pair_state(member, prep)
            reason = prep.reason if prep and state == prep.status else None
            block = join_blocks.get(account_id)
            issue = issues.get(account_id)
            retry_at = prep.retry_at if prep else None
            if state == "join_queued" and (block or account_id in restrictions):
                state = "telegram_restricted"
                restriction = block or restrictions[account_id]
                reason, retry_at = restriction.reason, restriction.retry_at
            visible = member is not None or prep is not None
            rows.append({
                "account_id": account_id, "account": accounts.get(account_id, {}).get("name"),
                "membership": state, "posting": posting, "checking": checking, "reason": reason,
                "account_issue": issue, "join_blocked": block.reason if block else None, "visible": visible,
                "joined_at": stamp(prep.joined_at) if prep and prep.joined_at else None,
                "verify_after": stamp(prep.verify_after) if prep and prep.verify_after and checking else None,
                "retry_at": stamp(retry_at) if retry_at else None,
                "checked_at": stamp(prep.checked_at) if prep and prep.checked_at else None,
            })
        status, reason = group_status(rows, reasons.get(chat_id), chat)
        result.append({
            "chat_id": chat_id, "title": chat.title if chat else None, "username": chat.username if chat else None,
            "link": link(chat.username) if chat else None, "chat_type": chat.chat_type if chat else None,
            "status": status, "reason": reason, "approved": reasons.get(chat_id) is None,
            "source_reason": reasons.get(chat_id), "campaigns": (campaigns or {}).get(chat_id, []),
            "accounts": rows, "members": sum(row["membership"] in ("member", "joined") for row in rows),
        })
    return result, {"accounts": accounts, "issues": issues, "join_blocks": join_blocks, "restrictions": restrictions}


def group_status(rows, source_reason, chat):
    usable = [row for row in rows if row["membership"] in ("member", "joined") and row["posting"] == "allowed"
              and not row["checking"] and not row["account_issue"]]
    states = {row["membership"] for row in rows}
    if chat is None or chat.chat_type not in GROUPS:
        return "join_failed", "not_group"
    if usable:
        return ("ready", None) if source_reason is None else ("posting_allowed", source_reason)

    def first(state):
        return next((row for row in rows if row["membership"] == state), None)

    for state, default in (("captcha_required", "captcha"), ("join_pending", "admin_approval")):
        if state in states:
            return state, first(state)["reason"] or default
    checking = next((row for row in rows if row["checking"]), None)
    if checking:
        return "joined", "new_member_check"
    if "join_queued" in states:
        return "join_queued", first("join_queued")["reason"]
    forbidden = next((row for row in rows if row["membership"] in ("member", "joined") and row["posting"] == "forbidden"), None)
    if forbidden:
        return "posting_forbidden", forbidden["reason"] or "posting_forbidden"
    member = next((row for row in rows if row["membership"] in ("member", "joined")), None)
    if member:
        issue = member["account_issue"]
        return ("telegram_restricted" if issue in RESTRICTION_REASONS else "member"), issue
    if "telegram_restricted" in states:
        return "telegram_restricted", first("telegram_restricted")["reason"]
    if "join_failed" in states:
        return "join_failed", first("join_failed")["reason"]
    return "not_member", source_reason or (None if chat.username else "private_group")


RESTRICTION_REASONS = ("spam_block", "account_banned", "account_unauthorized", "account_restricted", "rate_limit",
                       "flood_wait", "channels_too_much")


def plan_joins(groups, account_ids, issues, join_blocks, max_groups, *, join_sources=None, group_limits=None):
    """Пропонує акаунт для вступу з урахуванням наявного членства й ліміту груп на акаунт.

    group_limits — account_id -> власний ліміт груп; інакше діє max_groups кампанії.
    """
    group_limits = group_limits or {}

    def limit(account):
        return group_limits.get(account, max_groups)
    load = {account: 0 for account in account_ids}
    for group in groups:
        for row in group["accounts"]:
            if row["membership"] in ("member", "joined", "join_queued", "captcha_required", "join_pending"):
                load[row["account_id"]] = load.get(row["account_id"], 0) + 1
    for group in groups:
        group["join_account_id"] = None
        group["joinable"] = False
        if group["status"] != "not_member" or not group["approved"]:
            group["join_reason"] = group["source_reason"] if group["status"] == "not_member" else None
            continue
        if not group["username"]:
            group["join_reason"] = "private_group"
            continue
        candidates = [account for account in account_ids if account not in issues and account not in join_blocks
                      and (join_sources is None or account in join_sources[group["chat_id"]])
                      and (limit(account) is None or load.get(account, 0) < limit(account))]
        if not candidates:
            if join_sources is not None and not join_sources[group["chat_id"]]:
                group["join_reason"] = "account_group_source"
            else:
                group["join_reason"] = "account_group_limit" if any(
                    limit(account) is not None for account in account_ids) else "no_available_account"
            continue
        account = min(candidates, key=lambda item: (load.get(item, 0), item))
        load[account] = load.get(account, 0) + 1
        group.update(join_account_id=account, joinable=True, join_reason=None)
    return groups


def summarize(groups):
    by_status = {state: 0 for state in GROUP_STATES}
    memberships = {state: 0 for state in MEMBERSHIP_STATES}
    reasons = {}
    for group in groups:
        by_status[group["status"]] = by_status.get(group["status"], 0) + 1
        for row in group["accounts"]:
            if row["visible"]:
                memberships[row["membership"]] = memberships.get(row["membership"], 0) + 1
        if group["status"] != "ready" and group["reason"]:
            reasons[group["reason"]] = reasons.get(group["reason"], 0) + 1
    return {
        "groups": len(groups), "by_status": by_status, "memberships": memberships,
        "ready": by_status["ready"], "manual": sum(by_status[state] for state in MANUAL_STATES),
        "join_requests": memberships["join_pending"], "join_queue": by_status["join_queued"],
        "reasons": dict(sorted(reasons.items(), key=lambda item: -item[1])),
    }


async def reconcile_memberships(db, account_ids, now):
    """Узгоджує стани підготовки з актуальним членством після синхронізації чатів акаунтів."""
    if not account_ids:
        return
    active = select(TelegramAccountChat.account_id).where(
        TelegramAccountChat.account_id == MailingMembership.account_id,
        TelegramAccountChat.telegram_chat_id == MailingMembership.chat_id, TelegramAccountChat.active.is_(True),
    ).correlate(MailingMembership).exists()
    scope = MailingMembership.account_id.in_(account_ids)
    # Оператор уже вступив вручну: повторний вступ не потрібен.
    await db.execute(delete(MailingMembership).where(
        scope, active, MailingMembership.status.in_(("join_queued", "telegram_restricted", "join_failed", "not_member"))))
    # Адміністратор схвалив заявку: далі — перевірка нового учасника.
    await db.execute(update(MailingMembership).where(scope, active, MailingMembership.status == "join_pending").values(
        status="joined", reason=None, joined_at=now, verify_after=now + NEW_MEMBER_HOLD, verified_at=None, updated_at=now))
    # Акаунт більше не учасник групи, до якої вступав через GramGPT.
    await db.execute(update(MailingMembership).where(
        scope, ~active, MailingMembership.status == "joined", MailingMembership.verified_at.is_not(None),
    ).values(status="not_member", reason="removed", updated_at=now))


async def apply_probe(db, row, probe, now, *, operator=False):
    """Оновлює стан підготовки за результатом читання групи акаунтом."""
    row.checked_at = now
    row.updated_at = now
    if probe is None or not probe.member:
        if row.status == "join_pending":
            return
        row.status, row.reason, row.verify_after = "not_member", "removed", None
        await db.execute(update(TelegramAccountChat).where(
            TelegramAccountChat.account_id == row.account_id, TelegramAccountChat.telegram_chat_id == row.chat_id,
        ).values(active=False))
        return
    rights = probe.dialog.rights if probe.dialog else {}
    await store_membership(db, row.account_id, row.chat_id, rights, now)
    if row.status == "join_pending" and not operator:
        row.status, row.reason, row.joined_at = "joined", None, now
        row.verify_after, row.verified_at = now + NEW_MEMBER_HOLD, None
        return
    if rights.get("can_read") and rights.get("can_send_text"):
        row.status, row.reason, row.verified_at, row.verify_after = "joined", None, now, None
        row.joined_at = row.joined_at or now
    elif probe.group_forbidden:
        row.status, row.reason, row.verified_at, row.verify_after = "joined", "posting_forbidden", now, None
    elif probe.muted:
        # Новий учасник обмежений до проходження перевірки (зазвичай CAPTCHA-бот). Проходить оператор вручну.
        row.status, row.reason, row.verify_after = "captcha_required", "new_member_restricted", None
    else:
        row.status, row.reason, row.verified_at, row.verify_after = "joined", "posting_forbidden", now, None


# ---------------------------------------------------------------------------
# Фоновий виконавець: один запит до Telegram за цикл, із паузами між вступами.
# ---------------------------------------------------------------------------

def usable_account(now):
    return and_(TelegramAccount.enabled.is_(True), TelegramAccount.status == "connected",
                ~account_restricted(TelegramAccount.id, now))


async def run_join(sessions, now):
    async with sessions() as db:
        rows = (await db.execute(
            select(MailingMembership, TelegramAccount.phone, TelegramChat.username)
            .join(TelegramAccount, TelegramAccount.id == MailingMembership.account_id)
            .join(TelegramChat, TelegramChat.telegram_chat_id == MailingMembership.chat_id)
            .where(MailingMembership.status == "join_queued",
                   or_(MailingMembership.retry_at.is_(None), MailingMembership.retry_at <= now),
                   usable_account(now), ~join_blocked(TelegramAccount.id, now),
                   ~antispam_blocked(TelegramAccount.id))
            .order_by(MailingMembership.requested_at, MailingMembership.account_id, MailingMembership.chat_id).limit(50)
        )).all()
        day = now.replace(hour=0, minute=0, second=0, microsecond=0)
        chosen, checked = None, set()
        for row, phone, username in rows:
            if row.account_id in checked:
                continue
            checked.add(row.account_id)
            last, today = (await db.execute(select(
                func.max(MailingMembership.attempted_at),
                func.count().filter(MailingMembership.attempted_at >= day),
            ).where(MailingMembership.account_id == row.account_id))).one()
            if (last and now - last < JOIN_INTERVAL) or today >= JOIN_DAILY_LIMIT:
                continue
            chosen = (row, phone, username)
            break
        if chosen is None:
            return False
        row, phone, username = chosen
        await write_transaction(db)
        await db.refresh(row)
        if row.status != "join_queued":
            await db.rollback()
            return True
        reason = (await source_reasons(db, [row.chat_id]))[row.chat_id]
        profile = await db.get(MailingProfile, row.profile_id) if row.profile_id is not None else None
        if profile is not None:
            options = get_options(profile)
            mode = options.account_group_sources.get(row.account_id)
            if (row.account_id not in options.account_ids or row.chat_id not in options.chat_ids or mode == "existing"
                    or (mode is not None and row.chat_id not in await imported_group_ids(db, profile.id))):
                reason = "account_group_source"
        member = await db.get(TelegramAccountChat, (row.account_id, row.chat_id))
        if member is not None and member.active:
            await db.delete(row)
            await db.commit()
            return True
        if reason or not username:
            # Дозвіл відкликано або групу можна приєднати лише за запрошенням: вступ не виконується.
            row.status, row.reason, row.updated_at = "join_failed", reason or "private_group", now
            await db.commit()
            return True
        row.attempted_at, row.attempts, row.updated_at = now, row.attempts + 1, now
        account_id, chat_id, attempts = row.account_id, row.chat_id, row.attempts
        await db.commit()
    outcome, failure = None, None
    try:
        async with asyncio.timeout(JOIN_TIMEOUT):
            outcome, _ = await join_mailing_group(phone, username)
    except asyncio.CancelledError:
        raise
    except Exception as error:
        failure = join_failure(error)
        if failure is None:
            logger.warning("Вступ до групи чат-розсилки не завершено: %s", type(error).__name__)
    finished = utc_now()
    async with sessions() as db:
        await write_transaction(db)
        row = await db.get(MailingMembership, (account_id, chat_id))
        if row is None:
            await db.rollback()
            return True
        row.updated_at = finished
        if outcome in ("joined", "already"):
            row.status, row.reason, row.joined_at, row.verified_at, row.retry_at = "joined", None, finished, None, None
            # Нового учасника перевіряємо після паузи; «already» — одразу.
            row.verify_after = finished + (NEW_MEMBER_HOLD if outcome == "joined" else timedelta(0))
        elif outcome == "not_group":
            row.status, row.reason = "join_failed", "not_group"
        elif failure is not None:
            status, reason, restriction = failure
            if status == "joined":
                row.status, row.reason, row.joined_at, row.verified_at = "joined", None, finished, None
                row.verify_after = finished
            else:
                row.status, row.reason = status, reason
                if status == "join_pending":
                    row.checked_at = finished
            if restriction:
                scope, cause, hold = restriction
                await restrict_account(db, account_id, scope, cause, hold, finished)
                if scope == "account":
                    # PEER_FLOOD, USER_BANNED_IN_CHANNEL, FROZEN_* під час вступу — підтверджене обмеження акаунта.
                    await record_publication_block(db, account_id, cause, finished, operation="join")
                if status == "join_queued":
                    row.retry_at = finished + hold
        elif attempts >= JOIN_ATTEMPTS:
            row.status, row.reason = "join_failed", "unavailable"
        else:
            row.reason, row.retry_at = "unavailable", finished + JOIN_RETRY
        await db.commit()
    return True


async def run_verification(sessions, now):
    async with sessions() as db:
        candidates = (await db.execute(
            select(MailingMembership, TelegramAccount.phone, TelegramChat.username)
            .join(TelegramAccount, TelegramAccount.id == MailingMembership.account_id)
            .join(TelegramChat, TelegramChat.telegram_chat_id == MailingMembership.chat_id)
            .where(usable_account(now), or_(
                and_(MailingMembership.status == "joined", MailingMembership.verified_at.is_(None),
                     MailingMembership.verify_after <= now),
                and_(MailingMembership.status == "join_pending",
                     or_(MailingMembership.checked_at.is_(None), MailingMembership.checked_at <= now - PENDING_RECHECK)),
            ))
            .order_by(func.coalesce(MailingMembership.verify_after, MailingMembership.checked_at)).limit(20)
        )).all()
        chosen = next(((row, phone, username) for row, phone, username in candidates
                       if not telegram_read_retry_after(phone)), None)
        if chosen is None:
            return False
        row, phone, username = chosen
        account_id, chat_id = row.account_id, row.chat_id
    try:
        async with asyncio.timeout(30):
            probe = await probe_mailing_group(phone, f"@{username}" if username else chat_id)
    except asyncio.CancelledError:
        raise
    except Exception as error:
        retry = CHECK_RETRY
        if isinstance(error, DialogSyncError) and error.category == "rate_limit":
            retry = timedelta(seconds=max(60, error.retry_after or 60))
        async with sessions() as db:
            row = await db.get(MailingMembership, (account_id, chat_id))
            if row is not None:
                checked = utc_now()
                if row.status == "joined":
                    row.verify_after = checked + retry
                row.checked_at = checked
                await db.commit()
        return True
    async with sessions() as db:
        await write_transaction(db)
        row = await db.get(MailingMembership, (account_id, chat_id))
        if row is not None:
            await apply_probe(db, row, probe, utc_now())
        await db.commit()
    return True


async def preparation_step(sessions, *, instant=None):
    """Один цикл: вступ або перевірка нового учасника. Лише за увімкненої спільної автоматизації."""
    now = instant or utc_now()
    async with sessions() as db:
        if not await db.scalar(select(automation_allowed())):
            return False
    if await run_join(sessions, now):
        return True
    return await run_verification(sessions, now)


@asynccontextmanager
async def preparation_worker(sessions, interval=WORKER_INTERVAL):
    async def loop():
        while True:
            try:
                await preparation_step(sessions)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Помилка фонової підготовки груп")
            await asyncio.sleep(interval)

    task = asyncio.create_task(loop(), name="mailing-group-preparation")
    try:
        yield task
    finally:
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):
            pass


# ---------------------------------------------------------------------------
# Масове оновлення статусів: лише читання групи, без вступу та без повідомлень.
# ---------------------------------------------------------------------------

@dataclass
class RefreshJob:
    profile_id: int
    scope: str
    plan: list
    names: dict
    titles: dict
    id: str = field(default_factory=lambda: uuid4().hex)
    status: str = "running"
    checked: int = 0
    reads: int = 0
    updated: int = 0
    errors: list = field(default_factory=list)
    skipped: list = field(default_factory=list)
    started_at: object = field(default_factory=utc_now)
    finished_at: object = None
    stop: asyncio.Event = field(default_factory=asyncio.Event)

    def note(self, target, chat_id, account_id, reason):
        target.append({"chat_id": chat_id, "title": self.titles.get(chat_id), "account_id": account_id,
                       "account": self.names.get(account_id), "reason": reason})

    def view(self):
        return {
            "id": self.id, "profile_id": self.profile_id, "scope": self.scope, "status": self.status,
            "total": len(self.plan), "checked": self.checked, "reads": self.reads, "updated": self.updated,
            "error_count": len(self.errors), "errors": self.errors[-REFRESH_REPORT_LIMIT:],
            "skipped_count": len(self.skipped), "skipped": self.skipped[-REFRESH_REPORT_LIMIT:],
            "started_at": stamp(self.started_at), "finished_at": stamp(self.finished_at) if self.finished_at else None,
        }


def refresh_skip_reason(row):
    """Стан, який масове оновлення не змінює: перевірку нового учасника та CAPTCHA, позначену оператором."""
    if row is None:
        return None
    if row.status == "joined" and row.verified_at is None:
        return "new_member_check"
    if row.status == "captcha_required" and row.reason == "manual_captcha":
        return "manual_captcha"
    return None


async def apply_refresh(db, account_id, chat_id, probe, now):
    """Записує фактичне членство й права акаунта. Погодження групи не змінюється."""
    row = await db.get(MailingMembership, (account_id, chat_id))
    if reason := refresh_skip_reason(row):
        return reason
    if row is not None and row.status in ("joined", "captcha_required", "join_pending"):
        # Заявку на вступ підтверджуємо як звичайний вступ: далі діє перевірка нового учасника.
        await apply_probe(db, row, probe, now, operator=row.status != "join_pending")
        return None
    if probe.member:
        await store_membership(db, account_id, chat_id, probe.dialog.rights if probe.dialog else {}, now)
    else:
        await db.execute(update(TelegramAccountChat).where(
            TelegramAccountChat.account_id == account_id, TelegramAccountChat.telegram_chat_id == chat_id,
        ).values(active=False))
    await reconcile_memberships(db, [account_id], now)
    return None


async def run_refresh(sessions, job, phones):
    """Перевіряє групи по черзі з паузою між читаннями. Обмежений акаунт пропускається до кінця перевірки."""
    limited = {}
    try:
        for chat_id, pairs in job.plan:
            if job.stop.is_set():
                break
            for account_id, reference in pairs:
                if job.stop.is_set():
                    break
                phone = phones[account_id]
                if account_id in limited:
                    job.note(job.errors, chat_id, account_id, limited[account_id])
                    continue
                if telegram_read_retry_after(phone):
                    limited[account_id] = "flood_wait"
                    job.note(job.errors, chat_id, account_id, "flood_wait")
                    continue
                async with sessions() as db:
                    restricted = await db.scalar(select(account_restricted(account_id, utc_now())))
                if restricted:
                    limited[account_id] = "account_restricted"
                    job.note(job.errors, chat_id, account_id, "account_restricted")
                    continue
                if job.reads:
                    try:
                        await asyncio.wait_for(job.stop.wait(), REFRESH_PAUSE)
                        break
                    except TimeoutError:
                        pass
                job.reads += 1
                try:
                    async with asyncio.timeout(REFRESH_TIMEOUT):
                        probe = await probe_mailing_group(phone, reference)
                except asyncio.CancelledError:
                    raise
                except DialogSyncError as error:
                    reason = {"rate_limit": "flood_wait", "unauthorized": "account_unauthorized"}.get(error.category)
                    if reason:
                        limited[account_id] = reason
                    job.note(job.errors, chat_id, account_id, reason or "unavailable")
                    continue
                except (TimeoutError, OSError):
                    job.note(job.errors, chat_id, account_id, "unavailable")
                    continue
                if probe is None:
                    # Група недоступна за посиланням: членство не змінюємо, оператор перевіряє вручну.
                    job.note(job.errors, chat_id, account_id, "group_unavailable")
                    continue
                if probe.chat_id != chat_id:
                    job.note(job.errors, chat_id, account_id, "group_mismatch")
                    continue
                async with sessions() as db:
                    await write_transaction(db)
                    skipped = await apply_refresh(db, account_id, chat_id, probe, utc_now())
                    await mailing_topics.store_topics(db, chat_id, probe.forum, probe.topics, utc_now())
                    await db.commit()
                if skipped:
                    job.note(job.skipped, chat_id, account_id, skipped)
                else:
                    job.updated += 1
            else:
                job.checked += 1
        job.status = "stopped" if job.stop.is_set() else "finished"
    except asyncio.CancelledError:
        job.status = "stopped"
        raise
    except Exception:
        logger.exception("Помилка масового оновлення статусів груп")
        job.status = "failed"
    finally:
        job.finished_at = utc_now()


# ---------------------------------------------------------------------------
# API
# ---------------------------------------------------------------------------

class ImportInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    entries: list[Annotated[str, Field(max_length=4000)]] = Field(min_length=1, max_length=500)


class ConfirmInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    confirm: StrictBool = False


class JoinInput(ConfirmInput):
    chat_ids: list[ChatID] = Field(min_length=1, max_length=CAMPAIGN_LIMIT)


class RefreshInput(ConfirmInput):
    # None — усі групи кампанії; інакше лише вибрані.
    chat_ids: list[ChatID] | None = Field(None, min_length=1, max_length=CAMPAIGN_LIMIT)


class PreparationFilters(BaseModel):
    model_config = ConfigDict(extra="forbid")
    profile_id: Identity | None = None
    account_id: Identity | None = None
    status: Literal[GROUP_STATES] | None = None
    membership: Literal[MEMBERSHIP_STATES] | None = None
    q: str = Field("", max_length=120)
    limit: int = Field(25, ge=1, le=200)
    offset: int = Field(0, ge=0, le=2**31 - 1)


class PreparationExport(PreparationFilters):
    kind: Literal["groups", "memberships"] = "memberships"
    format: Literal["txt", "csv", "xlsx"] = "csv"
    limit: int = Field(200, ge=1, le=200)


async def sync_account_groups(db, account_id, now):
    """Лише читає діалоги акаунта в Telegram і зберігає групи, у яких він перебуває. `None` — акаунта немає.

    Вимкнений, відключений чи обмежений акаунт не звертається до Telegram; FloodWait і паузи читання
    враховує спільний шлюз `guarded_telegram_read`, тож повтор під час паузи до Telegram не доходить.
    """
    account = await db.get(TelegramAccount, account_id, populate_existing=True)
    if account is None:
        return None
    enabled, status = account.enabled, account.status
    item = {"account_id": account_id, "name": account.name, "synced": False, "reason": None}
    restricted = await db.scalar(select(account_restricted(account_id, now)))
    await db.rollback()
    if not enabled or status != "connected":
        item["reason"] = "disabled" if not enabled else "disconnected"
    elif restricted:
        item["reason"] = "account_restricted"
    else:
        try:
            account = await db.get(TelegramAccount, account_id, populate_existing=True)
            snapshot = await sync_account_chats(db, account)
            item.update(synced=True, chats=len(snapshot.chats))
        except DialogSyncError as error:
            await db.rollback()
            item["reason"] = "flood_wait" if error.category == "rate_limit" else error.category
        except ChatSyncConflict:
            await db.rollback()
            item["reason"] = "sync_conflict"
    return item


def add_preparation_routes(router, DB, *, required, save_profile, profile_data):

    async def no_active_run(db, profile_id):
        if await db.scalar(select(MailingRun.id).where(MailingRun.profile_id == profile_id,
                                                       MailingRun.status.in_(ACTIVE_RUNS)).limit(1)):
            raise HTTPException(409, "Спочатку зупиніть активний запуск кампанії")

    async def add_chats(db, row, chat_ids):
        options = get_options(row)
        current = list(options.chat_ids)
        new = [chat_id for chat_id in dict.fromkeys(chat_ids) if chat_id not in current]
        capacity = max(0, CAMPAIGN_LIMIT - len(current) - len(options.extra_materials))
        added, overflow = new[:capacity], new[capacity:]
        if added:
            data = MailingOptions.model_validate({**row.options, "name": row.name, "chat_ids": current + added})
            await save_profile(db, row, data)
        return added, overflow

    async def profile_view(db, row, now):
        options = get_options(row)
        imported = await imported_group_ids(db, row.id)
        sources = options.account_group_sources
        chat_accounts = {
            chat_id: [account for account in options.account_ids
                      if sources.get(account) != "imported" or chat_id in imported]
            for chat_id in options.chat_ids
        }
        join_sources = {
            chat_id: {account for account in accounts if account not in sources
                      or (sources[account] != "existing" and chat_id in imported)}
            for chat_id, accounts in chat_accounts.items()
        }
        groups, context = await preparation_view(db, chat_accounts, now, selected_accounts=options.account_ids)
        plan_joins(groups, list(options.account_ids), context["issues"], context["join_blocks"],
                   options.max_groups_per_account, join_sources=join_sources,
                   group_limits={account: account_pace(options, account)["max_groups"]
                                 for account in options.account_ids})
        references = [{"reference": item.reference, "status": item.status, "reason": item.reason,
                       "chat_id": item.chat_id, "updated_at": stamp(item.updated_at)}
                      for item in await db.scalars(select(MailingImportReference).where(
                          MailingImportReference.profile_id == row.id, MailingImportReference.status != "resolved",
                      ).order_by(MailingImportReference.created_at, MailingImportReference.reference))]
        accounts = [{"account_id": account, "name": context["accounts"].get(account, {}).get("name"),
                     "issue": context["issues"].get(account),
                     "join_blocked": context["join_blocks"][account].reason if account in context["join_blocks"] else None,
                     "join_until": stamp(context["join_blocks"][account].retry_at) if account in context["join_blocks"] else None,
                     "groups": sum(1 for group in groups for item in group["accounts"]
                                   if item["account_id"] == account and item["membership"] in ("member", "joined"))}
                    for account in options.account_ids]
        automation = bool(await db.scalar(select(automation_allowed())))
        return {"profile_id": row.id, "groups": groups, "references": references, "accounts": accounts,
                "summary": summarize(groups), "automation": automation,
                "max_groups_per_account": options.max_groups_per_account,
                "limits": {"join_interval_seconds": int(JOIN_INTERVAL.total_seconds()),
                           "join_daily_limit": JOIN_DAILY_LIMIT,
                           "new_member_hold_seconds": int(NEW_MEMBER_HOLD.total_seconds())}}

    refresh = {"job": None, "task": None}

    def refresh_running():
        job = refresh["job"]
        return job is not None and job.status in ("running", "stopping")

    @router.post("/profiles/{profile_id}/preparation/refresh", status_code=202)
    async def start_refresh(profile_id: int, data: RefreshInput, db: DB):
        """Масово перевіряє членство й права акаунтів у групах кампанії. Лише читання: без вступу й повідомлень."""
        if not data.confirm:
            raise HTTPException(422, "Підтвердьте перевірку статусів груп у Telegram")
        if refresh_running():
            raise HTTPException(409, "Перевірка статусів уже виконується")
        row = await required(db, MailingProfile, profile_id)
        options = get_options(row)
        imported = await imported_group_ids(db, row.id)
        sources = options.account_group_sources
        chat_ids = list(options.chat_ids)
        if data.chat_ids is not None:
            wanted = set(data.chat_ids)
            chat_ids = [chat_id for chat_id in chat_ids if chat_id in wanted]
        if not chat_ids:
            raise HTTPException(422, "Немає груп кампанії для перевірки")
        account_ids = list(options.account_ids)
        accounts = {account.id: account for account in await db.scalars(
            select(TelegramAccount).where(TelegramAccount.id.in_(account_ids)))} if account_ids else {}
        chats, members, preps = {}, set(), {}
        for part in chunks(chat_ids):
            chats.update({chat.telegram_chat_id: chat for chat in await db.scalars(
                select(TelegramChat).where(TelegramChat.telegram_chat_id.in_(part)))})
            if account_ids:
                members.update((item.account_id, item.telegram_chat_id) for item in await db.scalars(
                    select(TelegramAccountChat).where(TelegramAccountChat.telegram_chat_id.in_(part),
                                                      TelegramAccountChat.account_id.in_(account_ids),
                                                      TelegramAccountChat.active.is_(True))))
                preps.update({(item.account_id, item.chat_id): item for item in await db.scalars(
                    select(MailingMembership).where(MailingMembership.chat_id.in_(part),
                                                    MailingMembership.account_id.in_(account_ids)))})
        names = {account_id: account.name for account_id, account in accounts.items()}
        titles = {chat_id: chat.title for chat_id, chat in chats.items()}
        plan, skipped = [], []
        for chat_id in chat_ids:
            chat, pairs = chats.get(chat_id), []
            for account_id in account_ids:
                if sources.get(account_id) == "imported" and chat_id not in imported:
                    continue
                member, prep = (account_id, chat_id) in members, preps.get((account_id, chat_id))
                if not member and prep is None:
                    # Членство не відоме: його показує «Синхронізувати членство акаунтів» без читання кожної групи.
                    continue
                account = accounts.get(account_id)
                reason = ("account_missing" if account is None else "disabled" if not account.enabled
                          else "disconnected" if account.status != "connected" else refresh_skip_reason(prep))
                if reason:
                    skipped.append((chat_id, account_id, reason))
                    continue
                # Учасник читає групу за ID зі своєї сесії: без зайвих запитів на пошук @username.
                reference = chat_id if member or not (chat and chat.username) else f"@{chat.username}"
                pairs.append((account_id, reference))
            plan.append((chat_id, pairs))
        phones = {account_id: account.phone for account_id, account in accounts.items()}
        await db.rollback()
        job = RefreshJob(profile_id=profile_id, scope="all" if data.chat_ids is None else "selected",
                         plan=plan, names=names, titles=titles)
        for chat_id, account_id, reason in skipped:
            job.note(job.skipped, chat_id, account_id, reason)
        sessions = async_sessionmaker(db.bind, expire_on_commit=False)
        refresh["job"] = job
        refresh["task"] = asyncio.create_task(run_refresh(sessions, job, phones))
        return job.view()

    @router.get("/profiles/{profile_id}/preparation/refresh")
    async def refresh_status(profile_id: int):
        job = refresh["job"]
        if job is None or job.profile_id != profile_id:
            return {"status": "idle", "profile_id": profile_id, "busy": refresh_running()}
        return job.view()

    @router.post("/profiles/{profile_id}/preparation/refresh/stop")
    async def stop_refresh(profile_id: int):
        job = refresh["job"]
        if job is None or job.profile_id != profile_id:
            raise HTTPException(404, "Перевірку статусів не запущено")
        if job.status == "running":
            job.status = "stopping"
            job.stop.set()
        return job.view()

    @router.get("/profiles/{profile_id}/preparation")
    async def preparation(profile_id: int, db: DB):
        row = await required(db, MailingProfile, profile_id)
        return await profile_view(db, row, utc_now())

    @router.post("/profiles/{profile_id}/preparation/import")
    async def import_groups(profile_id: int, data: ImportInput, db: DB):
        await write_transaction(db)
        row = await required(db, MailingProfile, profile_id)
        await no_active_run(db, profile_id)
        entries = [entry for line in data.entries for entry in line.split()]
        if not entries or len(entries) > 500:
            raise HTTPException(422, "Введіть від 1 до 500 посилань")
        invalid, references = [], {}
        for entry in entries:
            if INVITE_LINK.search(entry):
                invalid.append({"entry": entry, "reason": "invite_link"})
                continue
            reference = normalize_source_reference(entry)
            if reference is None:
                invalid.append({"entry": entry, "reason": "invalid_reference"})
            else:
                references.setdefault(reference, entry)
        ids = [int(ref) for ref in references if not ref.startswith("@")]
        names = [ref[1:] for ref in references if ref.startswith("@")]
        found = {}
        for part in chunks(ids):
            found.update({str(chat.telegram_chat_id): chat for chat in await db.scalars(
                select(TelegramChat).where(TelegramChat.telegram_chat_id.in_(part)))})
        for part in chunks(names):
            found.update({"@" + chat.username.lower(): chat for chat in await db.scalars(
                select(TelegramChat).where(func.lower(TelegramChat.username).in_(part))) if chat.username})
        matched, pending = [], []
        now = utc_now()
        for reference, entry in references.items():
            chat = found.get(reference)
            if chat is not None:
                if chat.chat_type in GROUPS:
                    matched.append(chat.telegram_chat_id)
                    statement = insert(MailingImportReference).values(
                        profile_id=profile_id, reference=reference, status="resolved", reason=None,
                        chat_id=chat.telegram_chat_id, created_at=now, updated_at=now,
                    )
                    await db.execute(statement.on_conflict_do_update(
                        index_elements=[MailingImportReference.profile_id, MailingImportReference.reference],
                        set_={"status": "resolved", "reason": None, "chat_id": chat.telegram_chat_id, "updated_at": now},
                    ))
                else:
                    invalid.append({"entry": entry, "reason": "not_group"})
            elif reference.startswith("@"):
                pending.append(reference)
            else:
                invalid.append({"entry": entry, "reason": "unknown_id"})
        for reference in pending:
            statement = insert(MailingImportReference).values(
                profile_id=profile_id, reference=reference, status="pending", reason=None, chat_id=None,
                created_at=now, updated_at=now)
            await db.execute(statement.on_conflict_do_update(
                index_elements=[MailingImportReference.profile_id, MailingImportReference.reference],
                set_={"status": "pending", "reason": None, "updated_at": now},
                where=MailingImportReference.status != "resolved"))
        current = set(get_options(row).chat_ids)
        already = sum(chat_id in current for chat_id in dict.fromkeys(matched))
        added, overflow = await add_chats(db, row, matched)
        await db.commit()
        return {"added": len(added), "already": already, "pending": pending, "invalid": invalid,
                "overflow": len(overflow), "profile": profile_data(row)}

    @router.post("/accounts/{account_id}/groups/sync")
    async def sync_one_account(account_id: int, db: DB):
        """Оновлення груп одного акаунта без кампанії: вибрані групи кампаній не змінюються."""
        item = await sync_account_groups(db, account_id, utc_now())
        if item is None:
            raise HTTPException(404, "Акаунт не знайдено")
        await write_transaction(db)
        if item["synced"]:
            await reconcile_memberships(db, [account_id], utc_now())
        await db.commit()
        groups = await db.scalar(select(func.count()).select_from(TelegramAccountChat).join(
            TelegramChat, TelegramChat.telegram_chat_id == TelegramAccountChat.telegram_chat_id,
        ).where(TelegramAccountChat.account_id == account_id, TelegramAccountChat.active.is_(True),
                TelegramChat.chat_type.in_(GROUPS)))
        synced = await db.scalar(select(TelegramChatSyncState.last_synced_at).where(
            TelegramChatSyncState.account_id == account_id))
        return {**item, "groups": groups, "synced_at": stamp(synced)}

    @router.post("/profiles/{profile_id}/preparation/sync")
    async def sync_memberships(profile_id: int, db: DB):
        row = await required(db, MailingProfile, profile_id)
        options = get_options(row)
        now = utc_now()
        report = []
        for account_id in options.account_ids:
            item = await sync_account_groups(db, account_id, now)
            if item is not None:
                report.append(item)
        await write_transaction(db)
        await reconcile_memberships(db, [item["account_id"] for item in report if item["synced"]], utc_now())
        await db.commit()
        row = await db.get(MailingProfile, profile_id, populate_existing=True)
        return {**(await profile_view(db, row, utc_now())), "sync": report}

    @router.post("/profiles/{profile_id}/preparation/resolve")
    async def resolve_references(profile_id: int, data: ConfirmInput, db: DB):
        if not data.confirm:
            raise HTTPException(422, "Підтвердьте пошук груп у Telegram")
        row = await required(db, MailingProfile, profile_id)
        await no_active_run(db, profile_id)
        options = get_options(row)
        now = utc_now()
        references = list(await db.scalars(select(MailingImportReference).where(
            MailingImportReference.profile_id == profile_id,
            MailingImportReference.status.in_(("pending", "rate_limited")),
        ).order_by(MailingImportReference.created_at, MailingImportReference.reference).limit(RESOLVE_BATCH)))
        if not references:
            raise HTTPException(409, "Немає посилань, які потрібно знайти в Telegram")
        phone, reader = None, None
        for account_id in options.account_ids:
            account = await db.get(TelegramAccount, account_id)
            if (account and account.enabled and account.status == "connected"
                    and not await db.scalar(select(account_restricted(account_id, now)))
                    and not telegram_read_retry_after(account.phone)):
                phone, reader = account.phone, account_id
                break
        if phone is None:
            raise HTTPException(409, "Немає доступного акаунта без обмежень Telegram")
        names = [item.reference for item in references]
        await db.rollback()
        results, stopped = {}, None
        for index, reference in enumerate(names):
            if stopped:
                results[reference] = ("rate_limited", stopped)
                continue
            try:
                async with asyncio.timeout(30):
                    results[reference] = ("probe", await probe_mailing_group(phone, reference))
            except DialogSyncError as error:
                if error.category == "rate_limit":
                    stopped = "flood_wait"
                    results[reference] = ("rate_limited", stopped)
                elif error.category == "unauthorized":
                    stopped = "account_unauthorized"
                    results[reference] = ("rate_limited", stopped)
                else:
                    results[reference] = ("pending", "unavailable")
            except (TimeoutError, OSError):
                results[reference] = ("pending", "unavailable")
            if index + 1 < len(names) and not stopped:
                await asyncio.sleep(RESOLVE_PAUSE)
        finished = utc_now()
        await write_transaction(db)
        resolved = []
        for reference in names:
            kind, value = results[reference]
            fields = {"updated_at": finished}
            if kind == "probe":
                if value is None:
                    fields.update(status="not_found", reason="not_found")
                elif value.chat_type not in GROUPS:
                    fields.update(status="not_group", reason="not_group", chat_id=value.chat_id)
                else:
                    await store_chat(db, value, finished)
                    if value.member and value.dialog:
                        await store_membership(db, reader, value.chat_id, value.dialog.rights, finished)
                    fields.update(status="resolved", reason=None, chat_id=value.chat_id)
                    resolved.append(value.chat_id)
            else:
                fields.update(status=kind, reason=value)
            await db.execute(update(MailingImportReference).where(
                MailingImportReference.profile_id == profile_id, MailingImportReference.reference == reference,
            ).values(**fields))
        await db.flush()
        row = await required(db, MailingProfile, profile_id)
        added, overflow = await add_chats(db, row, resolved)
        if overflow:
            await db.execute(update(MailingImportReference).where(
                MailingImportReference.profile_id == profile_id, MailingImportReference.chat_id.in_(overflow),
            ).values(status="overflow", reason="campaign_publication_limit"))
        await db.commit()
        return {"resolved": len(resolved), "added": len(added), "overflow": len(overflow), "stopped": stopped,
                "profile": profile_data(row)}

    @router.post("/profiles/{profile_id}/preparation/join")
    async def queue_joins(profile_id: int, data: JoinInput, db: DB):
        if not data.confirm:
            raise HTTPException(422, "Підтвердьте вступ до вибраних груп")
        await write_transaction(db)
        row = await required(db, MailingProfile, profile_id)
        now = utc_now()
        view = await profile_view(db, row, now)
        groups = {group["chat_id"]: group for group in view["groups"]}
        queued, skipped = [], []
        for chat_id in dict.fromkeys(data.chat_ids):
            group = groups.get(chat_id)
            if group is None:
                skipped.append({"chat_id": chat_id, "reason": "not_in_campaign"})
            elif not group["joinable"]:
                skipped.append({"chat_id": chat_id, "reason": group.get("join_reason") or group["status"]})
            else:
                statement = insert(MailingMembership).values(
                    account_id=group["join_account_id"], chat_id=chat_id, status="join_queued", reason=None,
                    profile_id=profile_id, requested_at=now, attempts=0, updated_at=now)
                await db.execute(statement.on_conflict_do_update(
                    index_elements=[MailingMembership.account_id, MailingMembership.chat_id],
                    set_={"status": "join_queued", "reason": None, "profile_id": profile_id, "requested_at": now,
                          "retry_at": None, "attempts": 0, "updated_at": now},
                    where=MailingMembership.status.in_(("not_member", "join_failed"))))
                queued.append({"chat_id": chat_id, "account_id": group["join_account_id"]})
        await db.commit()
        return {"queued": queued, "skipped": skipped, "automation": view["automation"],
                "interval_seconds": int(JOIN_INTERVAL.total_seconds()), "daily_limit": JOIN_DAILY_LIMIT}

    async def membership_target(db, account_id, chat_id):
        account = await db.get(TelegramAccount, account_id)
        chat = await db.get(TelegramChat, chat_id)
        if account is None or chat is None or chat.chat_type not in GROUPS:
            raise HTTPException(404, "Акаунт або групу не знайдено")
        return account, chat

    @router.post("/preparation/memberships/{account_id}/{chat_id}/check")
    async def check_membership(account_id: int, chat_id: int, data: ConfirmInput, db: DB):
        """Перевірка оператором після ручного проходження CAPTCHA або схвалення заявки."""
        if not data.confirm:
            raise HTTPException(422, "Підтвердьте перевірку членства в Telegram")
        account, chat = await membership_target(db, account_id, chat_id)
        now = utc_now()
        if not account.enabled or account.status != "connected":
            raise HTTPException(409, "Потрібен увімкнений підключений акаунт")
        if await db.scalar(select(account_restricted(account_id, now))):
            raise HTTPException(409, "Акаунт обмежено Telegram: перевірка відкладена до зняття обмеження")
        phone, reference = account.phone, f"@{chat.username}" if chat.username else chat_id
        await db.rollback()
        try:
            async with asyncio.timeout(30):
                probe = await probe_mailing_group(phone, reference)
        except DialogSyncError as error:
            if error.category == "rate_limit":
                raise HTTPException(429, f"Обмеження Telegram, повторіть через {error.retry_after or 60} с") from None
            raise HTTPException(503, "Не вдалося перевірити членство в Telegram") from None
        except (TimeoutError, OSError):
            raise HTTPException(503, "Не вдалося перевірити членство в Telegram") from None
        now = utc_now()
        await write_transaction(db)
        row = await db.get(MailingMembership, (account_id, chat_id))
        if row is not None:
            await apply_probe(db, row, probe, now, operator=True)
        elif probe is not None and probe.member:
            await store_membership(db, account_id, chat_id, probe.dialog.rights if probe.dialog else {}, now)
        else:
            await db.execute(update(TelegramAccountChat).where(
                TelegramAccountChat.account_id == account_id, TelegramAccountChat.telegram_chat_id == chat_id,
            ).values(active=False))
        await db.commit()
        group, _ = await preparation_view(db, {chat_id: [account_id]}, utc_now())
        return {"member": bool(probe and probe.member), **group[0]["accounts"][0], "status": group[0]["status"]}

    @router.post("/preparation/memberships/{account_id}/{chat_id}/captcha")
    async def mark_captcha(account_id: int, chat_id: int, db: DB):
        """Оператор бачить CAPTCHA або іншу перевірку: публікації акаунта в групі заборонені до перевірки."""
        await write_transaction(db)
        await membership_target(db, account_id, chat_id)
        now = utc_now()
        statement = insert(MailingMembership).values(
            account_id=account_id, chat_id=chat_id, status="captcha_required", reason="manual_captcha",
            attempts=0, updated_at=now)
        await db.execute(statement.on_conflict_do_update(
            index_elements=[MailingMembership.account_id, MailingMembership.chat_id],
            set_={"status": "captcha_required", "reason": "manual_captcha", "verified_at": None, "updated_at": now}))
        await db.commit()
        return {"account_id": account_id, "chat_id": chat_id, "membership": "captcha_required"}

    @router.post("/preparation/memberships/{account_id}/{chat_id}/cancel")
    async def cancel_join(account_id: int, chat_id: int, db: DB):
        await write_transaction(db)
        deleted = await db.scalar(delete(MailingMembership).where(
            MailingMembership.account_id == account_id, MailingMembership.chat_id == chat_id,
            MailingMembership.status.in_(("join_queued", "join_failed", "not_member")),
        ).returning(MailingMembership.chat_id))
        if deleted is None:
            raise HTTPException(409, "Вступ уже виконується або завершений")
        await db.commit()
        return {"account_id": account_id, "chat_id": chat_id, "cancelled": True}

    async def stats_groups(db, filters, now):
        statement = select(MailingProfile).where(MailingProfile.archived_at.is_(None)).order_by(MailingProfile.id)
        if filters.profile_id:
            statement = statement.where(MailingProfile.id == filters.profile_id)
        chat_accounts, campaigns = {}, {}
        for profile in await db.scalars(statement):
            options = get_options(profile)
            for chat_id in options.chat_ids:
                accounts = chat_accounts.setdefault(chat_id, [])
                accounts.extend(account for account in options.account_ids if account not in accounts)
                campaigns.setdefault(chat_id, []).append(profile.name)
        groups, context = await preparation_view(db, chat_accounts, now, campaigns)
        needle = filters.q.strip().casefold().removeprefix("@")
        result = []
        for group in groups:
            if filters.account_id:
                group["accounts"] = [row for row in group["accounts"] if row["account_id"] == filters.account_id]
                if not group["accounts"]:
                    continue
            if needle and not any(needle in str(value or "").casefold()
                                  for value in (group["title"], group["username"], group["chat_id"])):
                continue
            result.append(group)
        return result, context

    def visible_filter(groups, filters):
        rows = groups
        if filters.status:
            rows = [group for group in rows if group["status"] == filters.status]
        if filters.membership:
            rows = [group for group in rows if any(row["membership"] == filters.membership for row in group["accounts"])]
        return rows

    @router.get("/stats/preparation")
    async def stats_preparation(filters: Annotated[PreparationFilters, Query()], db: DB):
        now = utc_now()
        groups, context = await stats_groups(db, filters, now)
        rows = visible_filter(groups, filters)
        restrictions = []
        for account_id, item in context["accounts"].items():
            restriction = context["restrictions"].get(account_id)
            block = context["join_blocks"].get(account_id)
            if restriction or block:
                restrictions.append({
                    "account_id": account_id, "name": item["name"],
                    "reason": restriction.reason if restriction else None,
                    "until": stamp(restriction.retry_at) if restriction else None,
                    "join_reason": block.reason if block else None,
                    "join_until": stamp(block.retry_at) if block else None,
                    "needs_confirmation": bool(restriction and restriction.reason in MANUAL_RECOVERY),
                })
        return {"summary": summarize(groups), "restrictions": restrictions, "total": len(rows),
                "rows": rows[filters.offset:filters.offset + filters.limit], "updated_at": stamp(now)}

    @router.get("/stats/preparation/export")
    async def export_preparation(filters: Annotated[PreparationExport, Query()], db: DB):
        now = utc_now()
        groups, _ = await stats_groups(db, filters, now)
        groups = visible_filter(groups, filters)

        def records():
            if filters.kind == "groups":
                for group in groups:
                    yield {**{key: group.get(key) for key in GROUP_EXPORT_FIELDS},
                           "campaigns": "; ".join(group["campaigns"]),
                           "accounts": "; ".join(f"{row['account'] or row['account_id']}: {row['membership']}"
                                                 for row in group["accounts"] if row["visible"])}
                return
            for group in groups:
                rows = [row for row in group["accounts"] if row["visible"]] or [None]
                for row in rows:
                    if row is not None and filters.membership and row["membership"] != filters.membership:
                        continue
                    yield {
                        "chat_id": group["chat_id"], "title": group["title"], "username": group["username"],
                        "link": group["link"], "status": group["status"], "reason": group["reason"],
                        "campaigns": "; ".join(group["campaigns"]),
                        "account_id": row and row["account_id"], "account": row and row["account"],
                        "membership": row["membership"] if row else "not_member",
                        "posting": row and row["posting"], "membership_reason": row and row["reason"],
                        "joined_at": row and row["joined_at"], "verify_after": row and row["verify_after"],
                        "retry_at": row and row["retry_at"],
                    }

        fields = GROUP_EXPORT_FIELDS if filters.kind == "groups" else PREPARATION_FIELDS

        async def rows():
            for record in records():
                yield record

        name = f"chat-mailings-preparation-{filters.kind}.{filters.format}"
        if filters.format == "xlsx":
            content = stream_xlsx(rows(), fields, sheet_name="Preparation")
        else:
            async def content_rows():
                seen = set()
                if filters.format == "csv":
                    yield "﻿" + csv_line(fields)
                async for record in rows():
                    if filters.format == "csv":
                        yield csv_line(record[key] for key in fields)
                    elif record["chat_id"] not in seen:
                        seen.add(record["chat_id"])
                        yield f"{record['link'] or record['chat_id']}\n"
            content = content_rows()
        media = "text/plain; charset=utf-8" if filters.format == "txt" else MEDIA_TYPES[filters.format]
        return StreamingResponse(content, media_type=media,
                                 headers={"Content-Disposition": f"attachment; filename={name}"})

    return router
