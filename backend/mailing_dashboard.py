"""Дашборд вкладки «Статистика»: усі картки, графіки й журнали з одного знімка збережених планів публікацій.

Лише читання: без звернень до Telegram і без змін у базі. Тестові запуски до результатів не входять, показується
тільки їх кількість. Дні й години рахуються за Києвом. Причина, якої немає в базі, повертається як `null`.
"""
from collections import Counter, defaultdict
from datetime import timedelta, timezone
from typing import Annotated
from zoneinfo import ZoneInfo

from fastapi import Query
from sqlalchemy import and_, case, func, select

from mailing_models import MailingPublicationMaterial, MailingRun, MailingSlot
from mailing_stats import StatsFilters, publication_query, utc
from models import PublicationPlan
from parser_api import stamp
from vacancy_api import utc_now

KYIV = ZoneInfo("Europe/Kyiv")
OUTCOMES = ("published", "failed", "skipped", "review", "cancelled", "waiting")
ATTEMPTS = ("published", "failed", "review")
ROWS = 100  # найбільше рядків у переліках груп, акаунтів, матеріалів, запусків і журналі помилок


def outcome():
    """Той самий поділ, що й у вкладці «Поточна розсилка»: невдача без спроби надсилання — це пропуск."""
    return case(
        (PublicationPlan.status.in_(("planned", "processing")), "waiting"),
        (and_(PublicationPlan.status == "failed", PublicationPlan.started_at.is_(None)), "skipped"),
        else_=PublicationPlan.status,
    )


def local(moment):
    return moment.replace(tzinfo=timezone.utc).astimezone(KYIV)


def tally(counts):
    attempts = sum(counts[key] for key in ATTEMPTS)
    total = sum(counts[key] for key in OUTCOMES)
    return {**{key: counts[key] for key in OUTCOMES}, "total": total, "processed": total - counts["waiting"],
            "success_rate": round(counts["published"] * 100 / attempts, 1) if attempts else None}


def ranked(groups, titles):
    """Найбільші за кількістю завдань; порядок однакових сталий, щоб графік не стрибав під час оновлення."""
    order = sorted(groups, key=lambda key: (-sum(groups[key].values()), str(titles[key].get("name")), str(key)))
    return {"total": len(order), "rows": [{"id": key, **titles[key], **tally(groups[key])} for key in order[:ROWS]]}


def reasons(counts):
    return [{"reason": reason, "count": count}
            for reason, count in sorted(counts.items(), key=lambda item: (-item[1], str(item[0])))]


def days(counts, filters, now):
    """Неперервні дні: від початку періоду (або першої спроби) до його кінця, але не пізніше сьогодні."""
    if not counts:
        return []
    first = local(utc(filters.date_from)).date() if filters.date_from else min(counts)
    last = local(now).date()
    if filters.date_until:
        last = min(last, local(utc(filters.date_until) - timedelta(microseconds=1)).date())
    first, last = min(first, *counts), max(last, *counts)
    return [{"day": (first + timedelta(days=step)).isoformat(),
             **{key: counts[first + timedelta(days=step)][key] if first + timedelta(days=step) in counts else 0
                for key in ATTEMPTS}} for step in range((last - first).days + 1)]


def add_dashboard_routes(router, DB):
    @router.get("/stats/dashboard")
    async def dashboard(filters: Annotated[StatsFilters, Query()], db: DB):
        now = utc_now()
        moment = func.coalesce(PublicationPlan.started_at, PublicationPlan.scheduled_at)
        rows = (await db.execute(publication_query(now).add_columns(
            outcome().label("outcome"), moment.label("moment"), MailingSlot.telegram_error,
            MailingRun.status.label("run_status"), MailingRun.created_at.label("run_created_at"),
            MailingRun.finished_at.label("run_finished_at"), MailingPublicationMaterial.name.label("material"),
        ).where(*filters.scope()).order_by(moment.desc(), PublicationPlan.id.desc()))).all()
        totals, failures, skips, tests = Counter(), Counter(), Counter(), set()
        by_day, by_hour = defaultdict(Counter), defaultdict(Counter)
        accounts, chats, materials, runs = (defaultdict(Counter) for _ in range(4))
        names = {"accounts": {}, "chats": {}, "materials": {}, "runs": {}}
        errors = []
        for row in rows:
            names["runs"].setdefault(row.run_id, {
                "name": row.campaign, "status": row.run_status, "dry_run": row.dry_run,
                "created_at": stamp(row.run_created_at), "finished_at": stamp(row.run_finished_at)})
            if row.dry_run:
                tests.add(row.run_id)
                continue
            kind = row.outcome
            totals[kind] += 1
            runs[row.run_id][kind] += 1
            accounts[row.account_id][kind] += 1
            names["accounts"].setdefault(row.account_id, {"name": row.account})
            chats[row.chat_id][kind] += 1
            names["chats"].setdefault(row.chat_id, {"name": row.title, "username": row.username})
            # Рядки впорядковано від найновіших: показується остання назва матеріалу.
            materials[row.material_id][kind] += 1
            names["materials"].setdefault(row.material_id, {"name": row.material, "format": row.material_format})
            if kind in ATTEMPTS and row.moment:
                at = local(row.moment)
                by_day[at.date()][kind] += 1
                by_hour[at.hour][kind] += 1
            if kind == "failed":
                failures[row.reason] += 1
            elif kind == "skipped":
                skips[row.reason] += 1
            if kind in ("failed", "review") and len(errors) < ROWS:
                errors.append({"plan_id": row.plan_id, "at": stamp(row.moment), "outcome": kind, "run_id": row.run_id,
                               "campaign": row.campaign, "account_id": row.account_id, "account": row.account,
                               "chat_id": row.chat_id, "title": row.title, "reason": row.reason,
                               "telegram_error": row.telegram_error})
        order = sorted(names["runs"], reverse=True)
        return {
            "updated_at": stamp(now),
            "runs_total": len(order), "runs_test": len(tests),
            "totals": tally(totals), "published_groups": sum(1 for counts in chats.values() if counts["published"]),
            "deleted": sum(1 for row in rows if row.state == "deleted" and not row.dry_run),
            "days": days(by_day, filters, now),
            "hours": [{"hour": hour, **{key: by_hour[hour][key] for key in ATTEMPTS}} for hour in range(24)] if by_hour else [],
            "accounts": ranked(accounts, names["accounts"]), "groups": ranked(chats, names["chats"]),
            "materials": ranked(materials, names["materials"]),
            "failure_reasons": reasons(failures), "skip_reasons": reasons(skips),
            "errors": {"total": totals["failed"] + totals["review"], "rows": errors},
            "runs": [{"id": run_id, **names["runs"][run_id], **tally(runs[run_id])} for run_id in order[:ROWS]],
        }

    @router.get("/stats/dashboard/options")
    async def options(db: DB):
        """Значення фільтрів — лише те, що справді траплялося в запусках."""
        base = publication_query(utc_now()).add_columns(
            MailingRun.profile_id, MailingPublicationMaterial.name.label("material"),
        ).order_by(PublicationPlan.id.desc()).subquery()

        async def choices(identity, name):
            found = {}
            for key, title in await db.execute(select(base.c[identity], base.c[name]).where(base.c[identity].is_not(None))):
                found.setdefault(key, title)
            return sorted(({"id": key, "name": title or str(key)} for key, title in found.items()),
                          key=lambda item: (item["name"].casefold(), str(item["id"])))
        return {"campaigns": await choices("profile_id", "campaign"), "accounts": await choices("account_id", "account"),
                "groups": await choices("chat_id", "title"), "materials": await choices("material_id", "material")}
