"""Розподіл публікацій кампанії в часі.

Спільний час старту кампанії — найраніший момент публікації. Групи, закріплені за одним акаунтом,
отримують послідовні моменти з урахуванням:
- мінімального інтервалу акаунта (власного або кампанії);
- робочого графіка кампанії чи акаунта, робочих годин акаунта в координаторі та годин, погоджених для групи;
- мінімального інтервалу й денної квоти групи разом з уже запланованими й виконаними публікаціями.

Інтервали, ліміти, акаунти й групи не змінюються: змінюється лише момент публікації в межах цих правил.
Якщо в межах горизонту планування місця немає, час лишається незмінним і симуляція показує перешкоду.
"""

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import func, select

from mailing_rules import fits_hours, respects_account_interval, respects_interval
from models import CoordinatorRoleWorkHours, PublicationPlan, TelegramAccountWorkHours
from publication_plans_api import RESERVED_PLAN_STATES, publication_day_bounds

HORIZON = timedelta(days=14)
STEP_LIMIT = 400
# Крок пошуку, коли перешкодою є публікація з бази, час якої не відомий заздалегідь.
DB_STEP = timedelta(minutes=5)


def window_starts(hours, after, days=9):
    """Початки робочих вікон після `after` (UTC без часового поясу) на найближчі дні."""
    if hours is None:
        return []
    try:
        zone = ZoneInfo(hours["timezone"])
    except (ZoneInfoNotFoundError, ValueError, KeyError):
        return []
    local = after.replace(tzinfo=timezone.utc).astimezone(zone)
    result = []
    for offset in range(days):
        day = local.date() + timedelta(days=offset)
        for window in hours["windows"]:
            if window["weekday"] != day.weekday():
                continue
            hour, minute = map(int, window["start"].split(":"))
            start = datetime(day.year, day.month, day.day, hour, minute, tzinfo=zone)
            start = start.astimezone(timezone.utc).replace(tzinfo=None)
            if start > after:
                result.append(start)
    return sorted(result)


def next_working_time(constraints, after):
    """Найраніший момент після `after`, коли діють усі робочі графіки; None — у межах тижня такого немає."""
    candidates = sorted({start for hours in constraints for start in window_starts(hours, after)})
    return next((start for start in candidates if all(fits_hours(hours, start) for hours in constraints)), None)


async def account_hours(db, account_ids):
    """Робочі години акаунтів у координаторі: власні або спільні для ролі рекрутингу."""
    role = await db.get(CoordinatorRoleWorkHours, "recruiting")
    own = {row.account_id: row for row in await db.scalars(
        select(TelegramAccountWorkHours).where(TelegramAccountWorkHours.account_id.in_(account_ids)))}
    result = {}
    for account_id in account_ids:
        hours = own.get(account_id) or role
        result[account_id] = {"timezone": hours.timezone, "windows": hours.windows} if hours else None
    return result


async def group_quota_free(db, chat_id, policy, at, peers, max_daily):
    start, end = publication_day_bounds(at, policy.timezone)
    count = await db.scalar(select(func.count()).select_from(PublicationPlan).where(
        PublicationPlan.chat_id == chat_id, PublicationPlan.status.in_(RESERVED_PLAN_STATES),
        PublicationPlan.scheduled_at >= start, PublicationPlan.scheduled_at < end,
    ))
    if count + sum(start <= time < end for time in peers) < min(policy.max_posts_per_day, max_daily):
        return None
    return end


async def spread_schedule(db, options, targets, previews, automatic, paces, sources, *, max_daily=2):
    """Змінює час автоматичних публікацій у `targets`; повертає індекси, час яких змінено."""
    active = [index for index in automatic if not previews[index]["reserve"]
              and previews[index]["assigned_account_id"] is not None]
    if not active:
        return set()
    automatic_set = set(automatic)
    accounts = sorted({previews[index]["assigned_account_id"] for index in active})
    coordinator_hours = await account_hours(db, accounts)
    # Публікації з власним часом (окремий графік групи, додаткові повідомлення) займають свої моменти.
    account_busy, group_busy = {}, {}
    for index, (chat_id, scheduled, _) in enumerate(targets):
        if index in automatic_set or previews[index]["reserve"]:
            continue
        account = previews[index]["assigned_account_id"]
        if account is not None:
            account_busy.setdefault(account, []).append(scheduled)
        group_busy.setdefault(chat_id, []).append(scheduled)
    moved = set()
    for account in accounts:
        gap = timedelta(seconds=paces[account]["interval_seconds"] or 0)
        busy = account_busy.setdefault(account, [])
        for index in (index for index in active if previews[index]["assigned_account_id"] == account):
            chat_id, original, override = targets[index]
            _, policy, approval, *_ = sources[chat_id]
            group_gap = timedelta(seconds=max(approval.min_interval_minutes * 60, options.min_interval_seconds))
            constraints = [hours for hours in (paces[account]["hours"], coordinator_hours[account], approval.hours)
                           if hours is not None]
            peers = group_busy.setdefault(chat_id, [])
            found = await earliest(db, account, chat_id, policy, original, gap, group_gap, busy, peers,
                                   constraints, max_daily)
            at = found or original
            if at != original:
                targets[index] = (chat_id, at, override)
                moved.add(index)
            busy.append(at)
            peers.append(at)
    return moved


async def earliest(db, account, chat_id, policy, start, gap, group_gap, busy, peers, constraints, max_daily):
    at, limit = start, start + HORIZON
    for _ in range(STEP_LIMIT):
        if at > limit:
            return None
        conflicts = [time for time in busy if abs(time - at) < gap]
        if conflicts:
            at = max(conflicts) + gap
            continue
        conflicts = [time for time in peers if abs(time - at) < group_gap]
        if conflicts:
            at = max(conflicts) + group_gap
            continue
        if not all(fits_hours(hours, at) for hours in constraints):
            at = next_working_time(constraints, at)
            if at is None:
                return None
            continue
        if policy is not None and (day_end := await group_quota_free(db, chat_id, policy, at, peers, max_daily)):
            at = day_end
            continue
        if gap and not await respects_account_interval(db, account, chat_id, at, int(gap.total_seconds())):
            at += max(DB_STEP, gap / 4)
            continue
        if not await respects_interval(db, chat_id, at, int(group_gap.total_seconds())):
            at += max(DB_STEP, group_gap / 4)
            continue
        return at
    return None
