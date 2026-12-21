"""Вкладка «Стан акаунтів»: зведення й деталі акаунта лише з уже збережених даних, без звернень до Telegram.

Антиспам-статус і час завершення обмеження тут не обчислюються: їх надає єдиний довідник `/api/account-status`.
Лічильники беруться з планів публікацій розсилок (без симуляцій), дія — із завдань координатора.
"""
from datetime import timezone
from typing import Annotated
from zoneinfo import ZoneInfo

from fastapi import HTTPException, Query
from pydantic import Field
from sqlalchemy import and_, func, or_, select

from account_dashboard import MODULES
from mailing_account_groups import batches
from mailing_approvals import GROUPS
from mailing_groups import ACCOUNT_BLOCKS, MANUAL_RECOVERY
from mailing_models import MailingAssignment, MailingRun, MailingSlot
from mailing_stats import failure_reason, publication_state
from models import (
    CoordinatorRestriction, CoordinatorTask, PublicationPlan, TelegramAccount, TelegramAccountChat, TelegramChat,
    TelegramChatSyncState,
)
from parser_api import stamp
from vacancy_api import utc_now

FAILED = ("failed", "forbidden")
ChatIDs = Annotated[list[Annotated[int, Field(ge=-(2**63), lt=0)]], Query(max_length=200)]


def kyiv_midnight(now):
    """Початок поточної доби за Києвом — як у розділі «Акаунти»."""
    local = now.replace(tzinfo=timezone.utc).astimezone(ZoneInfo("Europe/Kyiv"))
    return local.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc).replace(tzinfo=None)


def memberships():
    return select(TelegramAccountChat.account_id, func.count()).join(
        TelegramChat, TelegramChat.telegram_chat_id == TelegramAccountChat.telegram_chat_id,
    ).where(TelegramAccountChat.active.is_(True), TelegramChat.chat_type.in_(GROUPS)).group_by(TelegramAccountChat.account_id)


def add_account_state_routes(router, DB):
    @router.get("/accounts/overview")
    async def overview(db: DB, chat_ids: ChatIDs = ()):
        """Лічильники кожного акаунта; `selected` — у скількох переданих групах кампанії він є учасником."""
        now = utc_now()
        midnight = kyiv_midnight(now)
        groups = dict((await db.execute(memberships())).all())
        selected = {}
        for batch in batches(set(chat_ids)):
            for account_id, count in await db.execute(memberships().where(TelegramAccountChat.telegram_chat_id.in_(batch))):
                selected[account_id] = selected.get(account_id, 0) + count
        synced = dict((await db.execute(select(
            TelegramChatSyncState.account_id, TelegramChatSyncState.last_synced_at))).all())
        published = PublicationPlan.status == "published"
        totals = {row.account_id: row for row in await db.execute(select(
            PublicationPlan.account_id, func.count().filter(published).label("published"),
            func.count().filter(published, PublicationPlan.finished_at >= midnight).label("today"),
            func.count().filter(publication_state(now).in_(FAILED)).label("failed"),
            func.count().filter(PublicationPlan.status == "review").label("review"),
        ).join(MailingSlot, MailingSlot.plan_id == PublicationPlan.id).where(
            PublicationPlan.dry_run.is_(False), PublicationPlan.account_id.is_not(None),
        ).group_by(PublicationPlan.account_id))}
        running = {}
        for row in await db.execute(select(
            CoordinatorTask.account_id, CoordinatorTask.task_type, CoordinatorTask.module, CoordinatorTask.started_at,
            TelegramChat.title,
        ).outerjoin(TelegramChat, TelegramChat.telegram_chat_id == CoordinatorTask.chat_id).where(
            CoordinatorTask.status == "running", CoordinatorTask.account_id.is_not(None),
        ).order_by(CoordinatorTask.id)):
            title = MODULES.get(row.module or row.task_type, MODULES.get(row.task_type, (None,)))[0]
            running[row.account_id] = {"title": title, "chat": row.title, "started_at": stamp(row.started_at)}
        pending = dict((await db.execute(select(CoordinatorTask.account_id, func.count()).where(
            CoordinatorTask.status == "pending", CoordinatorTask.account_id.is_not(None),
        ).group_by(CoordinatorTask.account_id))).all())
        owner = func.coalesce(PublicationPlan.account_id, MailingAssignment.account_id)
        planned = {row.owner: row for row in await db.execute(select(
            owner.label("owner"), func.count().label("total"), func.min(PublicationPlan.scheduled_at).label("next_at"),
        ).select_from(PublicationPlan).join(MailingSlot, MailingSlot.plan_id == PublicationPlan.id)
            .join(MailingRun, MailingRun.id == MailingSlot.run_id)
            .outerjoin(MailingAssignment, and_(MailingAssignment.run_id == MailingSlot.run_id,
                                               MailingAssignment.chat_id == PublicationPlan.chat_id))
            .where(PublicationPlan.status == "planned", MailingRun.status == "running", MailingSlot.expires_at >= now,
                   owner.is_not(None)).group_by(owner))}
        result = {}
        for account_id in await db.scalars(select(TelegramAccount.id)):
            total, plan = totals.get(account_id), planned.get(account_id)
            result[account_id] = {
                "groups": groups.get(account_id, 0), "selected": selected.get(account_id, 0),
                "synced_at": stamp(synced.get(account_id)),
                "published": total.published if total else 0, "published_today": total.today if total else 0,
                "failed": total.failed if total else 0, "review": total.review if total else 0,
                "running": running.get(account_id), "pending": pending.get(account_id, 0),
                "planned": plan.total if plan else 0, "next_publication_at": stamp(plan.next_at) if plan else None,
            }
        return result

    @router.get("/accounts/{account_id}/state")
    async def details(account_id: int, db: DB):
        """Чинні обмеження координатора та причини невдалих публікацій одного акаунта."""
        if await db.get(TelegramAccount, account_id) is None:
            raise HTTPException(404, "Акаунт не знайдено")
        now = utc_now()
        restrictions = await db.scalars(select(CoordinatorRestriction).where(
            CoordinatorRestriction.subject_id == account_id, CoordinatorRestriction.recovered_at.is_(None), or_(
                and_(CoordinatorRestriction.scope == "account", or_(
                    CoordinatorRestriction.retry_at > now, CoordinatorRestriction.reason.in_(tuple(ACCOUNT_BLOCKS)))),
                and_(CoordinatorRestriction.scope == "mailing_join", CoordinatorRestriction.retry_at > now),
            )).order_by(CoordinatorRestriction.scope, CoordinatorRestriction.operation))
        reason = failure_reason().label("reason")
        moment = func.max(func.coalesce(PublicationPlan.finished_at, PublicationPlan.started_at)).label("last_at")
        failures = await db.execute(select(
            PublicationPlan.chat_id, TelegramChat.title, reason, func.count().label("total"), moment,
        ).join(MailingSlot, MailingSlot.plan_id == PublicationPlan.id)
            .outerjoin(TelegramChat, TelegramChat.telegram_chat_id == PublicationPlan.chat_id)
            .where(PublicationPlan.account_id == account_id, PublicationPlan.dry_run.is_(False),
                   publication_state(now).in_(FAILED))
            .group_by(PublicationPlan.chat_id, reason).order_by(moment.desc()))
        return {
            "account_id": account_id,
            # Для блокувань retry_at — внутрішня пауза GramGPT, а не названий Telegram час: його не видаємо за завершення.
            "restrictions": [{"scope": row.scope, "reason": row.reason,
                              "until": None if row.reason in ACCOUNT_BLOCKS else stamp(row.retry_at),
                              "needs_confirmation": row.scope == "account" and row.reason in MANUAL_RECOVERY}
                             for row in restrictions],
            "failures": [{"chat_id": row.chat_id, "title": row.title, "reason": row.reason, "count": row.total,
                          "last_at": stamp(row.last_at)} for row in failures],
        }
