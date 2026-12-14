"""Категорії груп, закріплення груп за акаунтами та відкладена перевірка публікацій чат-розсилок."""

import asyncio
import logging
import re
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone

from sqlalchemy import and_, case, func, or_, select, update
from sqlalchemy.dialects.sqlite import insert

from mailing_models import (
    MailingPublicationMaterial,
    MailingAssignment, MailingExcludedGroup, MailingGroupCategory, MailingMembership, MailingRun, MailingSlot,
)
from models import CoordinatorRestriction, PublicationPlan, TelegramAccount

logger = logging.getLogger(__name__)

CATEGORIES = ("verified", "rejected", "moderation", "unchecked", "manual_review", "blacklist")
# Помилки, що однозначно стосуються групи: публікації заборонені для всіх учасників.
GROUP_FORBIDDEN = ("posting_forbidden", "plain_forbidden", "media_forbidden", "admin_required", "ads_forbidden")
# Помилки, коли неясно, чи обмеження стосується групи, чи лише акаунта.
GROUP_AMBIGUOUS = ("write_forbidden", "chat_restricted", "removed", "access_lost", "guest_forbidden")
# Обмеження самого акаунта: групу не відсіюємо, операції акаунта зупиняємо.
ACCOUNT_BLOCKS = {"spam_block": timedelta(hours=24), "account_banned": timedelta(hours=24),
                  "account_frozen": timedelta(hours=24), "account_unauthorized": timedelta(hours=24),
                  "account_restricted": None}
# Ці обмеження знімаються лише після підтвердження оператора, а не автоматичною перевіркою з’єднання.
MANUAL_RECOVERY = ("spam_block", "account_banned", "account_frozen", "account_unauthorized")

CHECK_DELAY = timedelta(minutes=10)
FINAL_CHECK = timedelta(hours=24)
MISSING_RECHECK = timedelta(minutes=60)
UNVERIFIABLE_RETRY = timedelta(minutes=30)
CHECK_LIMIT = 3
CHECK_DEADLINE = timedelta(hours=72)
CHECK_INTERVAL = 30

_ADS_RULES = re.compile(
    r"(реклам\w*\s+(?:заборонен|запрещен|не\s+дозвол|не\s+разреш)|(?:без|ні|никакой|никакую|без\s+жодної)\s+реклам"
    r"|(?:заборонен\w*|запрещен\w*)\s+(?:\w+\s+){0,2}реклам|no\s+(?:ads|advert\w*|promotion)"
    r"|(?:ads|advertising)\s+(?:is\s+|are\s+)?(?:not\s+allowed|forbidden|prohibited)|zakaz\s+reklam|reklamy?\s+zabronion)",
    re.IGNORECASE,
)


def rules_forbid_ads(rules: str | None) -> bool:
    return bool(rules and _ADS_RULES.search(rules))


class MailingAccountBlocked(Exception):
    """Telegram обмежив акаунт: операції акаунта зупиняються, публікація не передається іншому акаунту."""

    def __init__(self, category: str):
        super().__init__(category)
        self.category = category
        self.hold = ACCOUNT_BLOCKS.get(category)


def telegram_failure(error) -> tuple[str, str] | None:
    """Повертає (причина, сфера) для відмови Telegram, після якої повідомлення точно не надіслано."""
    from telethon import errors

    mapping = (
        (errors.PeerFloodError, "spam_block", "account"),
        (errors.UserBannedInChannelError, "account_banned", "account"),
        ((errors.UserDeactivatedBanError, errors.UserDeactivatedError, errors.AuthKeyUnregisteredError,
          errors.SessionRevokedError), "account_unauthorized", "account"),
        ((errors.FrozenMethodInvalidError, errors.FrozenParticipantMissingError), "account_frozen", "account"),
        (errors.ChatSendPlainForbiddenError, "plain_forbidden", "group"),
        ((errors.ChatSendMediaForbiddenError, errors.ChatSendPhotosForbiddenError,
          errors.ChatSendVideosForbiddenError, errors.ChatSendStickersForbiddenError), "media_forbidden", "group"),
        (errors.ChatAdminRequiredError, "admin_required", "group"),
        (errors.ChatWriteForbiddenError, "write_forbidden", "ambiguous"),
        (errors.ChatRestrictedError, "chat_restricted", "ambiguous"),
        (errors.ChatGuestSendForbiddenError, "guest_forbidden", "ambiguous"),
        ((errors.ChannelPrivateError, errors.ChannelInvalidError), "access_lost", "ambiguous"),
        (errors.TopicDeletedError, "forum_topic_missing", "topic"),
    )
    for kinds, reason, scope in mapping:
        if isinstance(error, kinds):
            return reason, scope
    # «Заморожений» акаунт: Telegram відхиляє методи з кодом FROZEN_*; повідомлення не надіслано.
    if isinstance(error, errors.RPCError) and str(getattr(error, "message", "")).startswith("FROZEN_"):
        return "account_frozen", "account"
    if isinstance(error, errors.RPCError) and str(getattr(error, "message", "")) in ("TOPIC_CLOSED", "TOPIC_ID_INVALID"):
        return ("forum_topic_closed" if error.message == "TOPIC_CLOSED" else "forum_topic_missing"), "topic"
    return None


def telegram_error_code(error) -> str:
    """Короткий код відповіді Telegram (RPC) або назва винятку — без тексту повідомлення чи даних акаунта."""
    from telethon import errors

    if not isinstance(error, errors.RPCError):
        return type(error).__name__[:64]
    if type(error).__module__.endswith("rpcbaseerrors"):
        # Невідомий Telethon код: оригінальний текст коду зберігається в message.
        return str(error.message)[:64]
    # Відомий клас (UserBannedInChannelError) -> USER_BANNED_IN_CHANNEL.
    name = type(error).__name__.removesuffix("Error")
    return re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", name).upper()[:64]


def utc_now():
    return datetime.now(timezone.utc).replace(tzinfo=None)


async def effective_category(db, chat_id):
    if await db.get(MailingExcludedGroup, chat_id):
        return "blacklist"
    row = await db.get(MailingGroupCategory, chat_id)
    return row.category if row else "unchecked"


async def set_category(db, chat_id, category, reason, *, manual=False, now=None):
    """Автоматичне рішення не перезаписує ручну категорію."""
    now = now or utc_now()
    statement = insert(MailingGroupCategory).values(
        chat_id=chat_id, category=category, manual=manual, reason=reason, updated_at=now,
    )
    statement = statement.on_conflict_do_update(
        index_elements=[MailingGroupCategory.chat_id],
        set_={"category": category, "manual": manual, "reason": reason, "updated_at": now},
        where=None if manual else MailingGroupCategory.manual.is_(False),
    )
    await db.execute(statement)
    if category == "rejected":
        await withdraw_group(db, chat_id, reason or "group_rejected", now)


async def withdraw_group(db, chat_id, reason, now):
    """Знімає ще не розпочаті публікації групи з активних кампаній."""
    plans = select(MailingSlot.plan_id).join(MailingRun, MailingRun.id == MailingSlot.run_id).where(
        MailingRun.status.in_(("running", "paused")),
    )
    ids = list(await db.scalars(select(PublicationPlan.id).where(
        PublicationPlan.chat_id == chat_id, PublicationPlan.status == "planned", PublicationPlan.id.in_(plans),
    )))
    if not ids:
        return
    await db.execute(update(PublicationPlan).where(PublicationPlan.id.in_(ids), PublicationPlan.status == "planned")
                     .values(status="cancelled", finished_at=now))
    await db.execute(update(MailingSlot).where(MailingSlot.plan_id.in_(ids)).values(failure_reason="group_rejected"))
    from mailing_rules import finish_mailing_runs
    await finish_mailing_runs(db, now)


def group_rejected():
    """SQL-умова: група має категорію «Відхилені»."""
    return select(MailingGroupCategory.chat_id).where(
        MailingGroupCategory.chat_id == PublicationPlan.chat_id, MailingGroupCategory.category == "rejected",
    ).correlate(PublicationPlan).exists()


async def record_failure(db, plan_id, chat_id, reason, scope, now=None):
    """Фіксує причину невдачі публікації та оновлює категорію лише для помилок групи."""
    now = now or utc_now()
    await db.execute(update(MailingSlot).where(MailingSlot.plan_id == plan_id).values(failure_reason=reason))
    if scope == "group":
        await set_category(db, chat_id, "rejected", reason, now=now)
    elif scope == "ambiguous":
        await set_category(db, chat_id, "manual_review", reason, now=now)


def assign_groups(sources, choices, *, max_groups=None, daily_posts=None, previous=None, limits=None):
    """Закріплює кожну групу за одним акаунтом.

    sources — список (chat_id, день публікації) у порядку профілю; choices — придатні акаунти для групи.
    limits — account_id -> (max_groups, daily_posts) для акаунтів із власними лімітами.
    Повертає (assignment, reserve): chat_id -> account_id і chat_id -> причина резерву.
    """
    previous = previous or {}
    limits = limits or {}

    def group_limit(account):
        return limits.get(account, (max_groups, daily_posts))[0]
    groups, daily = {}, {}
    assignment, reserve = {}, {}
    posts = {}
    for chat_id, day in sources:
        posts.setdefault(chat_id, []).append(day)
    for chat_id, days in posts.items():
        eligible = choices.get(chat_id) or []
        if not eligible:
            continue

        def fits(account):
            account_groups, account_daily = limits.get(account, (max_groups, daily_posts))
            if account_groups is not None and groups.get(account, 0) >= account_groups:
                return False
            if account_daily is not None and any(
                daily.get((account, day), 0) + days.count(day) > account_daily for day in set(days)
            ):
                return False
            return True

        candidates = [account for account in eligible if fits(account)]
        if not candidates:
            reserve[chat_id] = "account_group_limit" if all(
                group_limit(account) is not None and groups.get(account, 0) >= group_limit(account)
                for account in eligible) else "account_daily_limit"
            continue
        sticky = previous.get(chat_id)
        account = sticky if sticky in candidates else min(candidates, key=lambda item: (groups.get(item, 0), item))
        assignment[chat_id] = account
        groups[account] = groups.get(account, 0) + 1
        for day in days:
            daily[(account, day)] = daily.get((account, day), 0) + 1
    return assignment, reserve


async def previous_assignment(db, profile_id):
    run_id = await db.scalar(select(MailingRun.id).where(MailingRun.profile_id == profile_id)
                             .order_by(MailingRun.id.desc()).limit(1))
    if run_id is None:
        return {}
    rows = await db.execute(select(MailingAssignment.chat_id, MailingAssignment.account_id).where(
        MailingAssignment.run_id == run_id, MailingAssignment.account_id.is_not(None),
    ))
    return dict(rows.all())


# Стани підготовки, за яких акаунт ще не може публікувати в групі.
MEMBERSHIP_HOLD = ("captcha_required", "join_pending")


def membership_hold(account_id, chat_id):
    """SQL-умова: новий учасник ще не пройшов перевірку (CAPTCHA, заявка або очікування після вступу)."""
    return select(MailingMembership.account_id).where(
        MailingMembership.account_id == account_id, MailingMembership.chat_id == chat_id,
        or_(MailingMembership.status.in_(MEMBERSHIP_HOLD),
            and_(MailingMembership.status == "joined", MailingMembership.verified_at.is_(None))),
    ).correlate_except(MailingMembership).exists()


def assigned_account_allowed(run_id, chat_id, account_id):
    """SQL-умова: якщо група закріплена в запуску, публікує лише закріплений акаунт."""
    pinned = select(MailingAssignment.account_id).where(
        MailingAssignment.run_id == run_id, MailingAssignment.chat_id == chat_id,
    ).correlate_except(MailingAssignment).scalar_subquery()
    return or_(pinned.is_(None), pinned == account_id)


def snapshot_account_value(field, account_id):
    """SQL: власне значення акаунта зі знімка запуску (account_pace) або NULL."""
    return func.json_extract(MailingRun.snapshot, func.printf('$.account_pace."%d".' + field, account_id))


def account_daily_allowed(run_id, account_id, now, exclude_plan=None):
    """SQL-умова: акаунт не перевищив добовий ліміт публікацій запуску (UTC-доба).

    exclude_plan не враховує поточну публікацію, яка вже зарезервована (status=processing).
    """
    limit = select(func.coalesce(
        snapshot_account_value("daily_posts", account_id),
        MailingRun.snapshot["daily_posts_per_account"].as_integer(),
    )).where(MailingRun.id == run_id).correlate_except(MailingRun).scalar_subquery()
    start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    usage = PublicationPlan.__table__.alias("account_daily_usage")
    used = select(func.count()).select_from(usage).where(
        usage.c.account_id == account_id, usage.c.dry_run.is_(False),
        usage.c.status.in_(("processing", "published", "review")),
        usage.c.started_at >= start, usage.c.started_at < start + timedelta(days=1),
        *([usage.c.id != exclude_plan] if exclude_plan is not None else []),
    ).correlate_except(usage).scalar_subquery()
    return or_(limit.is_(None), used < limit)


def schedule_check(slot_plan_id, now):
    return update(MailingSlot).where(MailingSlot.plan_id == slot_plan_id).values(
        check_state="pending", check_after=now + CHECK_DELAY, check_attempts=0, failure_reason=None,
    )


async def check_publication(sessions, *, instant=None):
    """Перевіряє одну опубліковану кампанією публікацію, якщо настав її час. Повертає True, якщо була перевірка."""
    from automation_control import automation_allowed
    from telegram_service import DialogSyncError, recruiting_publication_is_missing, telegram_read_retry_after

    now = instant or utc_now()
    await finish_overdue_checks(sessions, now)
    restricted = select(CoordinatorRestriction.subject_id).where(
        CoordinatorRestriction.scope == "account", CoordinatorRestriction.subject_id == PublicationPlan.account_id,
        CoordinatorRestriction.recovered_at.is_(None), CoordinatorRestriction.retry_at > now,
    ).correlate(PublicationPlan).exists()
    async with sessions() as db:
        row = (await db.execute(
            select(MailingSlot, PublicationPlan.chat_id, PublicationPlan.telegram_message_id,
                   PublicationPlan.finished_at, TelegramAccount.phone)
            .join(PublicationPlan, PublicationPlan.id == MailingSlot.plan_id)
            .join(TelegramAccount, TelegramAccount.id == PublicationPlan.account_id)
            .where(
                MailingSlot.check_after.is_not(None), MailingSlot.check_after <= now,
                PublicationPlan.status == "published", PublicationPlan.dry_run.is_(False),
                PublicationPlan.telegram_message_id.is_not(None), TelegramAccount.enabled.is_(True),
                TelegramAccount.status == "connected", ~restricted, automation_allowed(),
            ).order_by(MailingSlot.check_after, MailingSlot.plan_id).limit(1)
        )).first()
        if row is None:
            return False
        slot, chat_id, message_id, published_at, phone = row
        plan_id, state, attempts = slot.plan_id, slot.check_state, slot.check_attempts
        metric_options = {"metrics": {}} if await db.get(MailingPublicationMaterial, plan_id) else {}
    wait = telegram_read_retry_after(phone)
    if wait:
        async with sessions() as db:
            await db.execute(update(MailingSlot).where(MailingSlot.plan_id == plan_id)
                             .values(check_after=now + timedelta(seconds=wait)))
            await db.commit()
        return False
    result = None
    retry = None
    try:
        async with asyncio.timeout(20):
            result = await recruiting_publication_is_missing(phone, chat_id, message_id, **metric_options)
    except DialogSyncError as error:
        if error.category == "rate_limit":
            retry = timedelta(seconds=max(60, error.retry_after or 60))
    except (TimeoutError, OSError):
        pass
    except Exception:
        logger.warning("Перевірку публікації чат-розсилки не завершено")
    checked = utc_now()
    values = {"checked_at": checked}
    category = None
    if retry is not None:
        values.update(check_after=checked + retry)
    elif result is None:
        attempts += 1
        values.update(check_attempts=attempts)
        if attempts >= CHECK_LIMIT:
            values.update(check_state="unverifiable", check_after=None)
        else:
            values.update(check_state="unverifiable" if state != "present" else state,
                          check_after=checked + UNVERIFIABLE_RETRY)
    elif result:
        if state == "missing":
            # Дві відсутності поспіль ще не є підтвердженим видаленням: потрібне підтвердження оператора.
            values.update(check_state="absent", check_after=None)
            category = ("manual_review", "message_not_found")
        else:
            values.update(check_state="missing", check_after=checked + MISSING_RECHECK)
            category = ("moderation", "message_not_visible")
    else:
        final = published_at is not None and checked - published_at >= FINAL_CHECK - CHECK_DELAY
        values.update(check_state="present", check_attempts=0, deleted_confirmed_at=None,
                      check_after=None if final else (published_at or checked) + FINAL_CHECK)
        category = ("verified", None)
    async with sessions() as db:
        await db.execute(update(MailingSlot).where(MailingSlot.plan_id == plan_id).values(**values))
        observed = {key: value for key, value in metric_options.get("metrics", {}).items() if value is not None}
        if observed:
            await db.execute(update(MailingPublicationMaterial).where(
                MailingPublicationMaterial.plan_id == plan_id,
            ).values(**observed))
        if category:
            await set_category(db, chat_id, *category, now=checked)
        await db.commit()
    return True


async def finish_overdue_checks(sessions, now):
    """Завершує перевірки, які не вдалося виконати до кінцевого терміну (акаунт обмежено, автоматизацію вимкнено,
    кампанію завершено чи зупинено). Видалення при цьому не фіксується."""
    overdue = select(PublicationPlan.id).where(
        PublicationPlan.id == MailingSlot.plan_id,
        or_(PublicationPlan.status != "published", PublicationPlan.finished_at < now - CHECK_DEADLINE),
    ).correlate(MailingSlot).exists()
    async with sessions() as db:
        # Спершу лише читання: транзакція запису потрібна тільки за наявності прострочених перевірок.
        if await db.scalar(select(MailingSlot.plan_id).where(MailingSlot.check_after.is_not(None), overdue).limit(1)) is None:
            return
        await db.execute(update(MailingSlot).where(MailingSlot.check_after.is_not(None), overdue).values(
            check_after=None,
            check_state=case((MailingSlot.check_state == "present", "present"), else_="unverifiable"),
        ))
        await db.commit()


@asynccontextmanager
async def publication_check_worker(sessions, interval=CHECK_INTERVAL):
    async def loop():
        while True:
            try:
                await check_publication(sessions)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Помилка фонової перевірки публікацій")
            await asyncio.sleep(interval)

    task = asyncio.create_task(loop(), name="mailing-publication-checks")
    try:
        yield task
    finally:
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):
            pass

