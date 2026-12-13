"""Масове погодження груп кампанії однією дією оператора.

Оператор вручну перевірив правила груп і підтверджує одним рішенням: «Підтверджую, що правила вибраних груп
дозволяють публікації вакансій». Для кожної вибраної групи створюються ті самі записи, що й за індивідуального
погодження (правила джерела, дозвіл `recruiting_publication`, погодження розсилок). Отже наступні перевірки
не змінюються: права акаунтів, денні квоти, інтервали, робочі години, чорний список, відхилені групи,
заборона реклами в збережених правилах, а також обробка FloodWait, SpamBlock і CAPTCHA координатором.

Групи з чорного списку, відхилені групи, канали й групи, чиї збережені правила забороняють рекламу,
не погоджуються, а повертаються з причиною.
"""

from datetime import timezone
from typing import Annotated, Literal
from uuid import uuid4

from fastapi import HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field, StrictBool
from sqlalchemy import select

from chat_sync_service import write_source_permission
from mailing_groups import rules_forbid_ads
from mailing_models import MailingExcludedGroup, MailingGroupCategory, MailingSourceApproval
from models import RecruitingSourcePolicy, TelegramChat, TelegramSourcePermission
from parser_service import write_transaction
from vacancy_api import utc_now
from work_hours import validate_timezone_name

GROUPS = ("group", "supergroup")
ChatID = Annotated[int, Field(strict=True, ge=-(2**63), lt=0)]


class BulkApprovalInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    chat_ids: list[ChatID] = Field(min_length=1, max_length=500)
    # Явне підтвердження оператора; без нього погодження не створюється.
    confirm_rules_allow_vacancies: Literal[True]
    allow_photo: StrictBool = False
    timezone: str = Field("Europe/Kyiv", min_length=1, max_length=64)


def bulk_rules(now):
    return (f"Оператор вручну перевірив правила групи: публікації вакансій дозволені. "
            f"Масове підтвердження {now.replace(tzinfo=timezone.utc).strftime('%d.%m.%Y %H:%M')} UTC.")


async def approval_states(db, chat_ids):
    """Стан погодження для кожної групи: approved, pending або причина, з якої масове погодження неможливе."""
    rows = await db.execute(select(
        TelegramChat, RecruitingSourcePolicy, MailingSourceApproval, TelegramSourcePermission.allowed,
        MailingExcludedGroup.chat_id, MailingGroupCategory,
    ).select_from(TelegramChat)
        .outerjoin(RecruitingSourcePolicy, RecruitingSourcePolicy.telegram_chat_id == TelegramChat.telegram_chat_id)
        .outerjoin(MailingSourceApproval, MailingSourceApproval.chat_id == TelegramChat.telegram_chat_id)
        .outerjoin(TelegramSourcePermission, (TelegramSourcePermission.telegram_chat_id == TelegramChat.telegram_chat_id)
                   & (TelegramSourcePermission.operation == "recruiting_publication"))
        .outerjoin(MailingExcludedGroup, MailingExcludedGroup.chat_id == TelegramChat.telegram_chat_id)
        .outerjoin(MailingGroupCategory, MailingGroupCategory.chat_id == TelegramChat.telegram_chat_id)
        .where(TelegramChat.telegram_chat_id.in_(chat_ids)))
    states = {chat_id: "unknown_group" for chat_id in chat_ids}
    for chat, policy, approval, allowed, excluded, category in rows:
        if chat.chat_type not in GROUPS:
            state = "not_group"
        elif excluded:
            state = "source_excluded"
        elif category and category.category == "rejected":
            state = "source_rejected"
        elif policy and rules_forbid_ads(policy.rules) and not (category and category.manual
                                                                 and category.category == "verified"):
            # Збережені правила забороняють рекламу: масове підтвердження їх не перекриває.
            state = "ads_forbidden"
        elif policy and approval and approval.enabled and allowed and approval.policy_updated_at == policy.updated_at:
            state = "approved"
        else:
            state = "pending"
        states[chat.telegram_chat_id] = state
    return states


def summary(states):
    counts = {}
    for state in states.values():
        counts[state] = counts.get(state, 0) + 1
    return {"total": len(states), "approved": counts.get("approved", 0), "pending": counts.get("pending", 0),
            "blocked": {state: count for state, count in counts.items() if state not in ("approved", "pending")}}


def add_approval_routes(router, DB):
    @router.get("/sources/approval-summary")
    async def approval_summary(db: DB, chat_ids: Annotated[list[int], Query(max_length=500)] = ()):
        return summary(await approval_states(db, list(dict.fromkeys(chat_ids))))

    @router.post("/sources/approvals")
    async def approve_sources(data: BulkApprovalInput, db: DB):
        try:
            zone = validate_timezone_name(data.timezone)
        except ValueError as error:
            raise HTTPException(422, str(error)) from None
        await write_transaction(db)
        chat_ids = list(dict.fromkeys(data.chat_ids))
        states = await approval_states(db, chat_ids)
        now = utc_now()
        approved = []
        for chat_id in chat_ids:
            if states[chat_id] != "pending":
                continue
            policy = await db.get(RecruitingSourcePolicy, chat_id)
            if policy is None:
                # Правила, які оператор перевірив вручну, фіксуються одним записом без повторного введення.
                policy = RecruitingSourcePolicy(telegram_chat_id=chat_id, rules=bulk_rules(now), timezone=zone,
                                                max_posts_per_day=1, updated_at=now)
                db.add(policy)
                await db.flush()
            await write_source_permission(db, chat_id, "recruiting_publication", True)
            approval = await db.get(MailingSourceApproval, chat_id)
            if approval is None:
                approval = MailingSourceApproval(chat_id=chat_id, allow_photo=data.allow_photo, allow_video=False,
                                                 allow_document=False, allow_sticker=False, min_interval_minutes=60)
            elif data.allow_photo:
                approval.allow_photo = True
            # Наявні інтервали, години й дозволи вкладень групи зберігаються.
            approval.enabled = True
            approval.revision = uuid4().hex
            approval.policy_updated_at = policy.updated_at
            db.add(approval)
            approved.append(chat_id)
        await db.commit()
        states.update({chat_id: "approved" for chat_id in approved})
        return {**summary(states), "newly_approved": len(approved)}
