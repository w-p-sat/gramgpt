"""Єдине джерело антиспам-статусів Telegram акаунтів.

Три незалежні показники:
- підключення (telegram_accounts.status і telegram_account_availability);
- антиспам-статус Telegram (telegram_account_antispam: @SpamBot, ручне внесення, відмови Telegram під час публікацій);
- права акаунта в конкретних групах (telegram_account_chats.rights і відмови публікацій у групі).

Підключений акаунт не вважається вільним від обмежень: «без обмежень» показується лише після
підтвердження від @SpamBot або оператора. Нерозпізнана відповідь — «не вдалося перевірити».
SpamBlock не знімається автоматично: лише відповіддю @SpamBot про відсутність обмежень або оператором.
"""

import asyncio
import json
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from itertools import chain
from typing import Annotated, Literal
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, StrictBool
from sqlalchemy import event, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import Session

from models import (
    AccountStatusSettings, AutomationControl, CoordinatorRestriction, TelegramAccount, TelegramAccountAntispam,
    TelegramAccountAntispamEvent, TelegramAccountAvailability, TelegramAccountChat, TelegramAccountFolderMember,
    TelegramChat,
)

logger = logging.getLogger(__name__)

SPAMBOT = "SpamBot"
CHECK_PAUSE = 4.0          # пауза між акаунтами під час масової перевірки
REPLY_POLLS = 6            # скільки разів читати відповідь бота
REPLY_INTERVAL = 2.0
CHECK_TIMEOUT = 40
REPLY_SETTLE = 2.0         # після першої відповіді бота ще стільки чекаємо на продовження (кілька повідомлень)
# Автоматична перевірка (вимкнена за замовчуванням): не частіше одного запиту до @SpamBot на хвилину
# для всього застосунку, кожен акаунт — раз на добу; після відмови Telegram — підтвердження не раніше ніж через годину.
AUTO_PAUSE = 60.0
AUTO_TICK = 15.0
AUTO_INTERVAL = timedelta(hours=24)
AUTO_RETRY = timedelta(hours=6)
CONFIRM_RETRY = timedelta(hours=1)
# Потік статусів (SSE): повідомлення про зміну — одразу після запису в SQLite, контрольний перерахунок — раз на 10 с.
STREAM_RECHECK = 10.0
STREAM_DEBOUNCE = 0.05
GROUP_FAILURE_WINDOW = timedelta(days=14)
BLOCKING = ("spam_block", "banned")
CONFIRMED = ("clear", "spam_block", "banned")
# Обмеження координатора, що означають антиспам-обмеження або блокування акаунта.
RESTRICTION_ANTISPAM = {"spam_block": ("spam_block", "peer_flood"),
                        "account_banned": ("spam_block", "user_banned_in_channel"),
                        "account_frozen": ("banned", "account_frozen")}
REASONS = ("user_reports", "antispam_system", "peer_flood", "user_banned_in_channel", "account_frozen",
           "account_deactivated", "terms_violation", "operator_note")
ATTEMPT_ERRORS = ("flood_wait", "account_unauthorized", "not_connected", "disabled", "unrecognized_reply", "no_reply",
                  "network_error", "spambot_unavailable", "account_restricted")


def utc_now():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def stamp(value):
    return value.replace(tzinfo=timezone.utc).isoformat() if value else None


# ---------------------------------------------------------------- розбір відповіді @SpamBot

def _rx(*parts):
    return re.compile("|".join(parts), re.IGNORECASE | re.UNICODE)


# Заблокований або «заморожений» акаунт.
_BANNED = _rx(
    r"\bfrozen\b", r"\bfreeze\b", r"blocked for violat", r"has been (?:banned|blocked|terminated)",
    r"заморож", r"заблокирован", r"заблоковано", r"заблокований", r"нарушени[ея] (?:условий|правил)",
    r"порушення (?:умов|правил)", r"مجمد", r"تم حظر حسابك", r"تجميد",
    r"congelad", r"gesperrt", r"eingefroren", r"bloqu[ée]", r"congel[ée]", r"bloccat", r"dondurul",
    r"zablokowan", r"zamrożon", r"dibekukan", r"diblokir",
)
# Акаунт обмежено (у тексті «без обмежень» цих форм немає).
_LIMITED = _rx(
    r"\blimited\b", r"\brestricted\b", r"harsh response", r"anti-?spam", r"submit a complaint",
    r"automatically released", r"will be (?:automatically )?(?:lifted|released)",
    r"ограничен\b", r"ограничены\b", r"ограничения будут", r"пока действуют ограничения", r"антиспам",
    r"сурово", r"пожаловал",
    r"обмежено\b", r"обмежений\b", r"обмеження буде", r"поки діють обмеження", r"антиспам", r"скарг",
    r"مقيد", r"سيتم رفع", r"مكافحة الرسائل المزعجة", r"محدود",
    r"limitad[ao]\b", r"restringid[ao]", r"eingeschränkt", r"beschränkt", r"limité", r"restreint",
    r"limitat[oa]\b", r"sınırlan", r"kısıtlan", r"ograniczon", r"dibatasi", r"terbatas", r"cheklangan",
    r"محدود شد", r"perlu dibatasi",
)
# Відсутність обмежень.
_CLEAR = _rx(
    r"good news", r"no limits", r"free as a bird", r"not limited",
    r"свободен от", r"хорошие новости", r"не наложен", r"никаких ограничений", r"свободны как птица",
    r"добрі новини", r"вільний від", r"жодних обмежень", r"не накладено", r"вільні,? як птах",
    r"أخبار جيدة", r"لا توجد (?:أي )?قيود", r"حر طليق",
    r"buenas noticias", r"no hay l[íi]mites", r"gute neuigkeiten", r"keine einschränkungen",
    r"boas not[íi]cias", r"nenhum limite", r"bonne nouvelle", r"aucune limit", r"buone notizie",
    r"nessun limit", r"iyi haber", r"herhangi bir sınırlama", r"dobra wiadomość", r"brak ograniczeń",
    r"kabar baik", r"tidak ada batasan", r"خبر خوب", r"محدودیتی",
)
_REPORTS = _rx(r"annoying", r"reported", r"report", r"пожаловал", r"жалоб", r"скарг", r"إبلاغ", r"denunci",
               r"gemeldet", r"signal", r"dilaporkan", r"melaporkan", r"laporan pengguna")

_MONTHS = {
    # 4+ символи перевіряються раніше за 3-символьні префікси.
    "juin": 6, "juil": 7, "janv": 1, "févr": 2, "fevr": 2, "avr": 4, "août": 8, "aout": 8, "déc": 12,
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6, "jul": 7, "aug": 8, "sep": 9, "oct": 10,
    "nov": 11, "dec": 12, "ene": 1, "abr": 4, "ago": 8, "dic": 12, "jän": 1, "mär": 3, "mai": 5, "okt": 10,
    "dez": 12, "gen": 1, "mag": 5, "giu": 6, "lug": 7, "set": 9, "ott": 10, "fév": 2,
    "янв": 1, "фев": 2, "мар": 3, "апр": 4, "мая": 5, "май": 5, "июн": 6, "июл": 7, "авг": 8, "сен": 9,
    "окт": 10, "ноя": 11, "дек": 12,
    "січ": 1, "лют": 2, "бер": 3, "кві": 4, "тра": 5, "чер": 6, "лип": 7, "сер": 8, "вер": 9, "жов": 10,
    "лис": 11, "гру": 12,
    "sty": 1, "lut": 2, "kwi": 4, "maj": 5, "cze": 6, "lip": 7, "sie": 8, "wrz": 9, "paź": 10, "paz": 10,
    "lis_pl": 11, "gru_pl": 12, "oca": 1, "şub": 2, "nis": 4, "haz": 6, "tem": 7, "ağu": 8, "eyl": 9,
    "eki": 10, "kas": 11, "ara": 12,
    # Індонезійська: Januari … Desember (решта збігається з англійськими префіксами).
    "mei": 5, "agu": 8, "des": 12,
    "يناير": 1, "فبراير": 2, "مارس": 3, "أبريل": 4, "ابريل": 4, "مايو": 5, "يونيو": 6, "يوليو": 7,
    "أغسطس": 8, "اغسطس": 8, "سبتمبر": 9, "أكتوبر": 10, "اكتوبر": 10, "نوفمبر": 11, "ديسمبر": 12,
}
_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹", "01234567890123456789")
_WORD = r"([^\W\d_]{3,}\.?)"
_YEAR_WORD = r"(?:\s*(?:г\.|года|р\.|року|рік|year))?"
_TIME = (_YEAR_WORD + r"(?:[,،\s]+(?:в|о|at|um|à|alle|o|saat|في|الساعة|pukul|a las|às)?\s*(\d{1,2}):(\d{2})"
         r"(?::\d{2})?\s*([AaPp]\.?[Mm]\.?)?)?")
# Часовий пояс після дати: UTC, GMT, UTC+3, GMT-05:30, МСК/MSK. Без поясу @SpamBot вказує час у UTC.
_ZONE = re.compile(r"^\s*\(?\s*(?:(UTC|GMT|Z\b|МСК|MSK)\s*(?:([+-−])\s*(\d{1,2})(?::?(\d{2}))?)?)", re.IGNORECASE)
_DATE_PATTERNS = (
    re.compile(r"(\d{1,2})\s+" + _WORD + r"\s+(\d{4})" + _TIME, re.UNICODE),            # 25 Dec 2026, 14:00
    re.compile(_WORD + r"\s+(\d{1,2}),?\s+(\d{4})" + _TIME, re.UNICODE),                 # Dec 25, 2026 14:00
    re.compile(r"(\d{1,2})[./](\d{1,2})[./](\d{4})" + _TIME),                             # 25.12.2026 14:00
    re.compile(r"(\d{4})-(\d{2})-(\d{2})(?:[T\s](\d{1,2}):(\d{2})(?::\d{2})?)?"),         # 2026-12-25 14:00
)


def _month(word):
    word = word.casefold().rstrip(".")
    for size in (4, 3):
        if (value := _MONTHS.get(word[:size])) is not None:
            return value
    return _MONTHS.get(word)


def _clock(hour, minute, meridiem=None):
    if hour is None:
        return 0, 0
    hour, minute = int(hour), int(minute)
    if meridiem:
        hour = hour % 12 + (12 if meridiem[0] in "Pp" else 0)
    return hour, minute


def _zone_offset(rest):
    """Зсув часового поясу, вказаного одразу після дати, у хвилинах (UTC+3 -> 180)."""
    match = _ZONE.match(rest)
    if match is None:
        return 0
    name, sign, hours, minutes = match.groups()
    if name.upper() in ("МСК", "MSK"):
        return 180
    if sign is None:
        return 0
    value = int(hours) * 60 + int(minutes or 0)
    return -value if sign in "-−" else value


def parse_until(text):
    """Дата завершення обмеження з відповіді @SpamBot (UTC) або None, якщо дату не вказано чи не розпізнано."""
    text = text.translate(_DIGITS)
    for index, pattern in enumerate(_DATE_PATTERNS):
        for match in pattern.finditer(text):
            groups = match.groups()
            try:
                if index == 0:
                    day, month, year = int(groups[0]), _month(groups[1]), int(groups[2])
                    hour, minute = _clock(groups[3], groups[4], groups[5])
                elif index == 1:
                    month, day, year = _month(groups[0]), int(groups[1]), int(groups[2])
                    hour, minute = _clock(groups[3], groups[4], groups[5])
                elif index == 2:
                    day, month, year = int(groups[0]), int(groups[1]), int(groups[2])
                    hour, minute = _clock(groups[3], groups[4], groups[5])
                else:
                    year, month, day = int(groups[0]), int(groups[1]), int(groups[2])
                    hour, minute = _clock(groups[3], groups[4])
                if month is None:
                    continue
                return datetime(year, month, day, hour, minute) - timedelta(minutes=_zone_offset(text[match.end():]))
            except ValueError:
                continue
    return None


@dataclass(frozen=True)
class SpamBotVerdict:
    state: str              # clear | spam_block | banned | unrecognized
    until: datetime | None = None
    reason: str | None = None


def parse_spambot_reply(text: str | None) -> SpamBotVerdict:
    """Класифікує відповідь @SpamBot. Обмеження має пріоритет над ознаками «без обмежень»."""
    if not text or not text.strip():
        return SpamBotVerdict("unrecognized")
    if _BANNED.search(text):
        return SpamBotVerdict("banned", reason="account_frozen" if re.search(
            r"frozen|freeze|заморож|مجمد|تجميد|congel|eingefroren|dondurul|zamrożon|dibekukan", text, re.I,
        ) else "terms_violation")
    if _LIMITED.search(text):
        return SpamBotVerdict("spam_block", parse_until(text),
                              "user_reports" if _REPORTS.search(text) else "antispam_system")
    if _CLEAR.search(text):
        return SpamBotVerdict("clear")
    return SpamBotVerdict("unrecognized")


# ---------------------------------------------------------------- збереження

async def record_antispam(db, account_id, state, source, *, until=None, reason=None, now=None, operation=None,
                          reply=None):
    """Зберігає підтверджений стан. Подія історії додається лише тоді, коли стан, дата або причина змінилися."""
    now = now or utc_now()
    row = await db.get(TelegramAccountAntispam, account_id)
    changed = row is None or (row.state, row.until, row.reason) != (state, until, reason)
    previous = row.state if row is not None else "unchecked"
    if row is None:
        row = TelegramAccountAntispam(account_id=account_id, changed_at=now)
        db.add(row)
    if changed:
        row.changed_at = now
        db.add(TelegramAccountAntispamEvent(account_id=account_id, state=state, source=source, until=until,
                                            reason=reason, occurred_at=now, previous_state=previous,
                                            operation=operation))
    row.state, row.source, row.until, row.reason, row.checked_at = state, source, until, reason, now
    row.attempt_at, row.attempt_error, row.operation = now, None, operation
    if source == "spambot":
        row.flood_until = None
    # Текст відповіді зберігається лише для результату @SpamBot; інше джерело не залишає застарілого тексту.
    row.reply_text = reply.strip()[:1000] if source == "spambot" and reply else None
    if state == "clear":
        # Підтверджена відсутність обмежень знімає лише антиспам-обмеження; втрата авторизації лишається.
        await db.execute(update(CoordinatorRestriction).where(
            CoordinatorRestriction.scope == "account", CoordinatorRestriction.subject_id == account_id,
            CoordinatorRestriction.reason.in_(tuple(RESTRICTION_ANTISPAM)), CoordinatorRestriction.recovered_at.is_(None),
        ).values(recovered_at=now))
    return changed


async def record_attempt_failure(db, account_id, error, *, now=None, flood_until=None, operation=None, reply=None):
    """Невдала спроба не змінює вже підтверджений стан; без нього акаунт отримує «помилка перевірки».

    FloodWait, отриманий під час перевірки, зберігається окремо (flood_until) і показується як FloodWait.
    """
    now = now or utc_now()
    row = await db.get(TelegramAccountAntispam, account_id)
    if row is None:
        row = TelegramAccountAntispam(account_id=account_id, state="check_failed", source="spambot", checked_at=now,
                                      changed_at=now)
        db.add(row)
        db.add(TelegramAccountAntispamEvent(account_id=account_id, state="check_failed", source="spambot",
                                            reason=error, occurred_at=now, previous_state="unchecked",
                                            operation=operation))
    row.attempt_at, row.attempt_error = now, error
    if reply:
        row.reply_text = reply.strip()[:1000]  # нерозпізнана відповідь — для перевірки оператором
    if flood_until is not None:
        row.flood_until = max(flood_until, row.flood_until or flood_until)
    if row.state == "check_failed":
        row.reason, row.checked_at = error, now


async def record_publication_block(db, account_id, category, now=None, operation="publication"):
    """Відмова Telegram під час операції (PEER_FLOOD, USER_BANNED_IN_CHANNEL, FROZEN_*) — підтверджене обмеження.

    Якщо ввімкнено автоматичну перевірку, @SpamBot буде запитано про дату завершення (не частіше разу на годину).
    """
    if (mapped := RESTRICTION_ANTISPAM.get(category)) is None:
        return
    state, reason = mapped
    CONFIRM_REQUESTS.add(account_id)
    row = await db.get(TelegramAccountAntispam, account_id)
    if row is not None and row.state == state and row.reason == reason:
        row.checked_at, row.operation = now or utc_now(), operation
        return
    if row is not None and row.state == "spam_block" and state == "spam_block" and row.source == "spambot":
        # @SpamBot уже назвав дату чи причину: нова відмова підтверджує обмеження, але не стирає ці дані.
        row.checked_at, row.operation = now or utc_now(), operation
        return
    await record_antispam(db, account_id, state, "telegram_error", reason=reason, now=now, operation=operation)


# Акаунти, для яких Telegram щойно відмовив в операції: автоматична перевірка уточнить статус у @SpamBot.
CONFIRM_REQUESTS: set[int] = set()


def antispam_blocked(account_id):
    """Підтверджене антиспам-обмеження або блокування: публікації цього акаунта зупиняються."""
    return select(TelegramAccountAntispam.account_id).where(
        TelegramAccountAntispam.account_id == account_id, TelegramAccountAntispam.state.in_(BLOCKING),
    ).correlate_except(TelegramAccountAntispam).exists()


# ---------------------------------------------------------------- зведений статус

def combine(connection, antispam, flood_until, group_count, now):
    """Один код для значка: найсуттєвіше обмеження. Колір визначає tone."""
    state = antispam["state"]
    if state == "banned":
        return "banned", "red"
    if state == "spam_block":
        return ("spam_block_until" if antispam["until"] else "spam_block"), "red"
    if connection == "unauthorized":
        return "unauthorized", "red"
    if connection == "not_connected":
        return "not_connected", "grey"
    if flood_until:
        return "flood_wait", "orange"
    if group_count:
        return "group_restricted", "orange"
    if state == "clear":
        return "clear", "green"
    return state, "grey"


async def account_statuses(db, ids=None, now=None):
    """account_id -> три показники та зведений статус. Використовується всіма модулями."""
    now = now or utc_now()
    scope = () if ids is None else (TelegramAccount.id.in_(list(ids)),)
    accounts = (await db.execute(select(
        TelegramAccount.id, TelegramAccount.status, TelegramAccount.enabled, TelegramAccountAvailability.state,
        TelegramAccountAvailability.checked_at, TelegramAccountAntispam, TelegramAccountFolderMember.folder_id,
    ).outerjoin(TelegramAccountAvailability).outerjoin(
        TelegramAccountAntispam, TelegramAccountAntispam.account_id == TelegramAccount.id,
    ).outerjoin(TelegramAccountFolderMember, TelegramAccountFolderMember.account_id == TelegramAccount.id
    ).where(*scope))).all()
    if not accounts:
        return {}
    restrictions = {}
    for row in await db.scalars(select(CoordinatorRestriction).where(
        CoordinatorRestriction.scope == "account", CoordinatorRestriction.subject_id.in_([row[0] for row in accounts]),
        or_(CoordinatorRestriction.recovered_at.is_(None), CoordinatorRestriction.retry_at > now),
    )):
        restrictions.setdefault(row.subject_id, []).append(row)
    groups = await group_restrictions(db, [row[0] for row in accounts], now)
    output = {}
    for account_id, status, enabled, availability, availability_at, stored, folder_id in accounts:
        held = restrictions.get(account_id, [])
        if stored is not None:
            antispam = {"state": stored.state, "source": stored.source, "checked_at": stamp(stored.checked_at),
                        "until": stamp(stored.until), "reason": stored.reason, "changed_at": stamp(stored.changed_at),
                        "attempt_at": stamp(stored.attempt_at), "attempt_error": stored.attempt_error,
                        "operation": stored.operation}
        else:
            antispam = {"state": "unchecked", "source": None, "checked_at": None, "until": None, "reason": None,
                        "changed_at": None, "attempt_at": None, "attempt_error": None, "operation": None}
        # Активне обмеження координатора після відмови Telegram показується навіть без запису перевірки.
        derived = next((item for item in held if item.reason in RESTRICTION_ANTISPAM and item.recovered_at is None), None)
        if derived is not None and antispam["state"] not in BLOCKING:
            state, reason = RESTRICTION_ANTISPAM[derived.reason]
            stale = stored is not None and stored.state == "clear" and stored.checked_at >= derived.retry_at
            if not stale:
                antispam.update(state=state, source="telegram_error", reason=reason, until=None)
        unauthorized = availability in ("unauthorized", "session_invalid") or any(
            item.reason == "account_unauthorized" and item.recovered_at is None for item in held)
        connection = ("not_connected" if status != "connected" else "unauthorized" if unauthorized else "connected")
        floods = [item.retry_at for item in held if item.reason == "rate_limit" and item.retry_at > now]
        if stored is not None and stored.flood_until is not None and stored.flood_until > now:
            floods.append(stored.flood_until)
        flood = max(floods, default=None)
        code, tone = combine(connection, antispam, flood, len(groups.get(account_id, ())), now)
        output[account_id] = {
            "id": account_id, "status": code, "tone": tone, "connection": connection, "enabled": enabled,
            "availability_checked_at": stamp(availability_at), "antispam": antispam,
            "flood_until": stamp(flood), "group_restrictions": sorted(groups.get(account_id, ())),
            "publication_blocked": antispam["state"] in BLOCKING, "folder_id": folder_id,
            # Розклад автоматичної перевірки (діє, коли її ввімкнено): не раніше цього часу; None — найближчим часом.
            "next_check_at": stamp(next_at) if (next_at := scheduled_check(account_id, stored)[1]) > datetime.min
            else None,
            "check_scheduled": status == "connected" and bool(enabled),
        }
    return output


async def group_restrictions(db, ids, now):
    """Групи, де акаунт не має права публікувати або Telegram нещодавно відмовив саме в цій групі."""
    from mailing_groups import GROUP_AMBIGUOUS, GROUP_FORBIDDEN
    from mailing_models import MailingSlot
    from models import PublicationPlan
    result = {}
    rows = await db.execute(select(TelegramAccountChat.account_id, TelegramAccountChat.telegram_chat_id).join(
        TelegramChat, TelegramChat.telegram_chat_id == TelegramAccountChat.telegram_chat_id,
    ).where(
        TelegramChat.chat_type.in_(("group", "supergroup")),
        TelegramAccountChat.account_id.in_(ids), TelegramAccountChat.active.is_(True),
        TelegramAccountChat.rights["can_read"].as_boolean().is_(True),
        TelegramAccountChat.rights["can_send_text"].as_boolean().is_(False),
    ))
    for account_id, chat_id in rows:
        result.setdefault(account_id, set()).add(chat_id)
    failed = await db.execute(select(PublicationPlan.account_id, PublicationPlan.chat_id, PublicationPlan.finished_at)
        .join(MailingSlot, MailingSlot.plan_id == PublicationPlan.id).where(
        PublicationPlan.account_id.in_(ids), PublicationPlan.status == "failed",
        MailingSlot.failure_reason.in_(GROUP_FORBIDDEN + GROUP_AMBIGUOUS),
        PublicationPlan.finished_at >= now - GROUP_FAILURE_WINDOW,
    ))
    published = {(account, chat): moment for account, chat, moment in (await db.execute(select(
        PublicationPlan.account_id, PublicationPlan.chat_id, func.max(PublicationPlan.finished_at),
    ).where(PublicationPlan.account_id.in_(ids), PublicationPlan.status == "published").group_by(
        PublicationPlan.account_id, PublicationPlan.chat_id))).all()}
    for account_id, chat_id, finished in failed:
        success = published.get((account_id, chat_id))
        if success is None or finished is None or success < finished:
            result.setdefault(account_id, set()).add(chat_id)
    return result


# ---------------------------------------------------------------- перевірка через @SpamBot

async def ask_spambot(phone: str) -> str | None:
    """Надсилає /start офіційному @SpamBot і повертає текст відповіді. Кнопки апеляції не натискаються."""
    from mailing_preparation import telegram_client
    from telegram_service import DialogSyncError, guarded_telegram_read

    @guarded_telegram_read
    async def run(phone):
        client = telegram_client(phone)
        try:
            await client.connect()
            if not await client.is_user_authorized():
                raise DialogSyncError("unauthorized")
            bot = await client.get_input_entity(SPAMBOT)
            sent = await client.send_message(bot, "/start")
            return await collect_reply(client, bot, sent.id)
        finally:
            await client.disconnect()

    return await run(phone)


async def collect_reply(client, bot, after_id):
    """Усі повідомлення бота після /start у хронологічному порядку, одним текстом.

    Бот може відповісти кількома повідомленнями (статус і окремо пояснення), тому після першої відповіді
    ще REPLY_SETTLE секунд чекаємо продовження. None — бот не відповів.
    """
    texts, settled = {}, None
    for _ in range(REPLY_POLLS):
        await asyncio.sleep(settled is not None and REPLY_SETTLE or REPLY_INTERVAL)
        before = len(texts)
        async for message in client.iter_messages(bot, limit=10, min_id=after_id):
            if not message.out and message.message:
                texts[message.id] = message.message
        if texts and len(texts) == before and settled is not None:
            break
        if texts:
            settled = True
    return "\n".join(texts[key] for key in sorted(texts)) if texts else None


def classify_error(error):
    """Помилка Telegram під час перевірки -> (стан, причина) для підтвердженого стану або (None, помилка спроби)."""
    from telethon import errors
    from telegram_service import DialogSyncError
    if isinstance(error, DialogSyncError):
        return None, {"rate_limit": "flood_wait", "unauthorized": "account_unauthorized"}.get(error.category,
                                                                                              "network_error")
    if isinstance(error, errors.FloodWaitError):
        return None, "flood_wait"
    if isinstance(error, errors.UserDeactivatedBanError):
        return ("banned", "account_deactivated"), None
    if isinstance(error, (errors.AuthKeyUnregisteredError, errors.SessionRevokedError, errors.UserDeactivatedError)):
        return None, "account_unauthorized"
    if isinstance(error, errors.PeerFloodError):
        return ("spam_block", "peer_flood"), None
    if isinstance(error, (errors.FrozenMethodInvalidError, errors.FrozenParticipantMissingError)) or (
            isinstance(error, errors.RPCError) and str(getattr(error, "message", "")).startswith("FROZEN_")):
        return ("banned", "account_frozen"), None
    if isinstance(error, (errors.UsernameNotOccupiedError, errors.UsernameInvalidError, errors.YouBlockedUserError)):
        return None, "spambot_unavailable"
    return None, "network_error"


@dataclass
class CheckJob:
    account_ids: list
    id: str = field(default_factory=lambda: uuid4().hex)
    status: str = "running"
    current: int | None = None
    done: int = 0
    results: dict = field(default_factory=dict)
    started_at: datetime = field(default_factory=utc_now)
    finished_at: datetime | None = None
    stop: asyncio.Event = field(default_factory=asyncio.Event)

    def view(self):
        summary = {}
        for value in self.results.values():
            summary[value] = summary.get(value, 0) + 1
        return {"id": self.id, "status": self.status, "total": len(self.account_ids), "done": self.done,
                "current": self.current, "results": {str(key): value for key, value in self.results.items()},
                "summary": summary, "started_at": stamp(self.started_at), "finished_at": stamp(self.finished_at)}


async def check_account(sessions, account_id, *, ask=None, operation="manual_check"):
    """Одна перевірка акаунта через @SpamBot. Повертає підсумковий код для прогресу.

    Результат одразу записується в SQLite; після запису шина статусів передає зміну всім відкритим сторінкам.
    """
    from telegram_service import DialogSyncError, telegram_read_retry_after
    ask = ask or ask_spambot
    async with sessions() as db:
        account = await db.get(TelegramAccount, account_id)
        if account is None:
            return "missing"
        flood_until = await db.scalar(select(func.max(CoordinatorRestriction.retry_at)).where(
            CoordinatorRestriction.scope == "account", CoordinatorRestriction.subject_id == account_id,
            CoordinatorRestriction.reason == "rate_limit", CoordinatorRestriction.retry_at > utc_now(),
        ))
        phone, connected, enabled = account.phone, account.status == "connected", account.enabled
    wait = telegram_read_retry_after(phone)
    flood = utc_now() + timedelta(seconds=wait) if wait else None
    error = ("disabled" if not enabled else "not_connected" if not connected
             else "flood_wait" if flood_until is not None or wait else None)
    verdict = confirmed = reply = None
    if error is None:
        try:
            async with asyncio.timeout(CHECK_TIMEOUT):
                verdict = parse_spambot_reply(reply := await ask(phone))
            if reply is None:
                error = "no_reply"
            elif verdict.state == "unrecognized":
                error = "unrecognized_reply"
                logger.warning("Нерозпізнана відповідь @SpamBot для акаунта %s (%d символів)", account_id, len(reply))
        except asyncio.CancelledError:
            raise
        except TimeoutError:
            error = "no_reply"
        except Exception as failure:  # noqa: BLE001 - класифікуємо будь-яку відмову Telegram
            confirmed, error = classify_error(failure)
            if error == "flood_wait":
                seconds = getattr(failure, "retry_after", None) or getattr(failure, "seconds", None) or 1
                flood = utc_now() + timedelta(seconds=seconds)
    async with sessions() as db:
        now = utc_now()
        if confirmed is not None:
            state, reason = confirmed
            await record_antispam(db, account_id, state, "telegram_error", reason=reason, now=now, operation=operation)
            result = state
        elif error is None:
            await record_antispam(db, account_id, verdict.state, "spambot", until=verdict.until,
                                  reason=verdict.reason, now=now, operation=operation, reply=reply)
            result = verdict.state
        else:
            await record_attempt_failure(db, account_id, error, now=now, flood_until=flood, operation=operation,
                                         reply=reply if error == "unrecognized_reply" else None)
            if error == "account_unauthorized":
                # Telegram відхилив сесію під час перевірки: показуємо втрату авторизації в усіх модулях.
                availability = await db.get(TelegramAccountAvailability, account_id)
                if availability is None:
                    db.add(TelegramAccountAvailability(account_id=account_id, state="unauthorized", checked_at=now))
                else:
                    availability.state, availability.checked_at = "unauthorized", now
            result = error
        await db.commit()
    CONFIRM_REQUESTS.discard(account_id)
    return result


async def run_checks(sessions, job, *, ask=None, pause=None):
    pause = CHECK_PAUSE if pause is None else pause
    try:
        for index, account_id in enumerate(job.account_ids):
            if job.stop.is_set():
                break
            if index:
                try:
                    await asyncio.wait_for(job.stop.wait(), pause)
                    break
                except TimeoutError:
                    pass
            job.current = account_id
            STATUS_BUS.bump()
            job.results[account_id] = await check_account(sessions, account_id, ask=ask)
            job.done += 1
        job.status = "stopped" if job.stop.is_set() else "finished"
    except asyncio.CancelledError:
        job.status = "stopped"
        raise
    except Exception:
        logger.exception("Помилка перевірки антиспам-статусів")
        job.status = "failed"
    finally:
        job.current = None
        job.finished_at = utc_now()
        STATUS_BUS.bump()


# ---------------------------------------------------------------- шина змін статусів

class StatusBus:
    """Сигнал «статуси акаунтів змінилися». Підіймається після коміту SQLite, що змінив пов'язані таблиці.

    Працює в межах одного процесу backend (GramGPT запускає один процес uvicorn).
    """

    def __init__(self):
        self.version = 0
        self.closed = False
        self._waiters = set()

    def bump(self):
        self.version += 1
        waiters, self._waiters = self._waiters, set()
        for waiter in waiters:
            loop = waiter.get_loop()
            if not loop.is_closed():
                loop.call_soon_threadsafe(_resolve, waiter)

    def close(self):
        self.closed = True
        self.bump()

    def reopen(self):
        self.closed = False

    async def wait(self, version, timeout):
        """Чекає на зміну після version або timeout. True — зміна була."""
        if self.version != version or self.closed:
            return True
        waiter = asyncio.get_running_loop().create_future()
        self._waiters.add(waiter)
        try:
            await asyncio.wait({waiter}, timeout=timeout)
        finally:
            self._waiters.discard(waiter)
        return self.version != version


def _resolve(waiter):
    if not waiter.done():
        waiter.set_result(None)


STATUS_BUS = StatusBus()
# Таблиці, від яких залежить статус акаунта в будь-якому модулі.
WATCHED_TABLES = frozenset({
    "telegram_accounts", "telegram_account_availability", "telegram_account_antispam", "coordinator_restrictions",
    "telegram_account_folders", "telegram_account_folder_members", "telegram_account_chats", "publication_plans",
    "mailing_slots", "account_status_settings", "automation_control",
})
_DIRTY = "account_status_dirty"


@event.listens_for(Session, "before_flush")
def _track_flush(session, _context, _instances):
    if any(getattr(item, "__tablename__", None) in WATCHED_TABLES
           for item in chain(session.new, session.dirty, session.deleted)):
        session.info[_DIRTY] = True


@event.listens_for(Session, "do_orm_execute")
def _track_statement(state):
    if state.is_insert or state.is_update or state.is_delete:
        table = getattr(state.statement, "table", None)
        if getattr(table, "name", None) in WATCHED_TABLES:
            state.session.info[_DIRTY] = True


@event.listens_for(Session, "after_commit")
def _publish_commit(session):
    if session.info.pop(_DIRTY, False):
        STATUS_BUS.bump()


@event.listens_for(Session, "after_rollback")
def _forget_rollback(session):
    session.info.pop(_DIRTY, None)


# ---------------------------------------------------------------- автоматична перевірка

async def auto_settings(db):
    row = await db.get(AccountStatusSettings, 1)
    return {"auto_check": bool(row and row.auto_check), "updated_at": stamp(row.updated_at) if row else None}


def scheduled_check(account_id, row):
    """(пріоритет, не раніше якого часу) автоматичної перевірки акаунта; той самий розклад показує інтерфейс.

    Пріоритет: 0 — відмова Telegram без уточнення в @SpamBot (повтор не частіше разу на годину; ознака береться
    з бази, тож переживає перезапуск), 1 — SpamBlock з датою завершення, 2 — ніколи не перевірені або невдала
    спроба (повтор через 6 год), 3 — щоденна перевірка. FloodWait відкладає перевірку до свого завершення.
    """
    attempt = row.attempt_at if row is not None else None
    confirm = account_id in CONFIRM_REQUESTS or (
        row is not None and row.source == "telegram_error" and row.state in BLOCKING)
    if confirm:
        # Після невдалої спроби уточнення (без нової відмови Telegram) — звичайна пауза 6 год.
        retry = CONFIRM_RETRY if account_id in CONFIRM_REQUESTS or row is None or row.attempt_error is None else AUTO_RETRY
        priority, at = 0, (attempt + retry if attempt else datetime.min)
    else:
        if row is None or row.state in ("unchecked", "check_failed"):
            priority, at = 2, datetime.min
        elif row.state == "spam_block" and row.until is not None:
            priority, at = 1, min(row.until, row.checked_at + AUTO_INTERVAL)
        else:
            priority, at = 3, row.checked_at + AUTO_INTERVAL
        if attempt is not None:
            at = max(at, attempt + AUTO_RETRY)
    if row is not None and row.flood_until is not None:
        at = max(at, row.flood_until)
    return priority, at


async def schedule(db):
    """account_id -> (пріоритет, час) для підключених увімкнених акаунтів."""
    rows = (await db.execute(select(TelegramAccount.id, TelegramAccountAntispam).outerjoin(
        TelegramAccountAntispam, TelegramAccountAntispam.account_id == TelegramAccount.id,
    ).where(TelegramAccount.enabled.is_(True), TelegramAccount.status == "connected"
    ).order_by(TelegramAccount.id))).all()
    return {account_id: scheduled_check(account_id, row) for account_id, row in rows}


async def due_account(db, now):
    """Наступний акаунт для автоматичної перевірки або None (див. scheduled_check)."""
    ranked = [(priority, account_id) for account_id, (priority, at) in (await schedule(db)).items() if at <= now]
    return min(ranked)[1] if ranked else None


async def upcoming(db, last_at):
    """Найближча автоматична перевірка: акаунт і час «не раніше» з урахуванням паузи між запитами.

    Час, що вже минув, означає «найближчим часом». Поточний час не враховується, щоб значення не змінювалося
    без зміни стану (потік статусів передає лише фактичні зміни).
    """
    plan = await schedule(db)
    if not plan:
        return None, None
    pause = last_at + timedelta(seconds=AUTO_PAUSE) if last_at else datetime.min
    account_id, (_, at) = min(plan.items(), key=lambda item: (item[1][1], item[1][0], item[0]))
    at = max(at, pause)
    return account_id, at if at > datetime.min else None


class AutoChecker:
    """Фонова перевірка: один запит до @SpamBot не частіше ніж раз на AUTO_PAUSE секунд.

    Працює лише тоді, коли оператор увімкнув її, автоматизацію GramGPT увімкнено і аварійну зупинку не активовано.
    Ручна перевірка має пріоритет: під час неї автоматична чекає.
    """

    def __init__(self, state, ask=None):
        self.state, self.ask = state, ask
        self.task = None
        self.last_at = None
        self.last_account = None
        self.last_result = None
        self.blocked = None

    def view(self):
        return {"last_at": stamp(self.last_at), "last_account": self.last_account, "last_result": self.last_result,
                "blocked": self.blocked}

    async def payload(self, db):
        """Налаштування, останній запит і найближча запланована перевірка (лише коли автоматичну ввімкнено)."""
        settings = await auto_settings(db)
        account_id, at = await upcoming(db, self.last_at) if settings["auto_check"] else (None, None)
        return {**settings, **self.view(), "next_account": account_id, "next_at": stamp(at)}

    def start(self, sessions):
        if self.task is None or self.task.done():
            self.task = asyncio.create_task(self.run(sessions))

    async def stop(self):
        if self.task is not None and not self.task.done():
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
        self.task = None

    async def tick(self, sessions, now=None):
        """Одна спроба. Повертає id перевіреного акаунта або None."""
        now = now or utc_now()
        async with sessions() as db:
            settings = await auto_settings(db)
            control = await db.get(AutomationControl, 1)
            blocked = ("disabled" if not settings["auto_check"]
                       else "automation_disabled" if control is None or not control.enabled
                       else "emergency_stop" if control.emergency_stopped
                       else "manual_check" if self.state["job"] is not None and self.state["job"].status == "running"
                       else None)
            if blocked != self.blocked:
                self.blocked = blocked
                STATUS_BUS.bump()
            if blocked is not None:
                return None
            if self.last_at is not None and (now - self.last_at).total_seconds() < AUTO_PAUSE:
                return None
            account_id = await due_account(db, now)
        if account_id is None:
            return None
        self.last_at, self.last_account = now, account_id
        self.last_result = await check_account(sessions, account_id, ask=self.ask, operation="auto_check")
        STATUS_BUS.bump()
        return account_id

    async def run(self, sessions):
        while True:
            try:
                await self.tick(sessions)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Помилка автоматичної перевірки антиспам-статусів")
            await asyncio.sleep(AUTO_TICK)


async def backfill_restrictions(sessions):
    """Активні обмеження координатора після відмов Telegram, записані до появи журналу статусів,
    переносяться в історію антиспам-статусу. Час виявлення — початок обмеження."""
    from mailing_groups import ACCOUNT_BLOCKS
    async with sessions() as db:
        rows = await db.scalars(select(CoordinatorRestriction).where(
            CoordinatorRestriction.scope == "account", CoordinatorRestriction.recovered_at.is_(None),
            CoordinatorRestriction.reason.in_(tuple(RESTRICTION_ANTISPAM)),
            ~select(TelegramAccountAntispam.account_id).where(
                TelegramAccountAntispam.account_id == CoordinatorRestriction.subject_id).exists(),
            select(TelegramAccount.id).where(TelegramAccount.id == CoordinatorRestriction.subject_id).exists(),
        ))
        added = 0
        for row in rows:
            state, reason = RESTRICTION_ANTISPAM[row.reason]
            detected = row.retry_at - ACCOUNT_BLOCKS.get(row.reason, timedelta(0))
            await record_antispam(db, row.subject_id, state, "telegram_error", reason=reason, now=detected,
                                  operation="publication")
            added += 1
        await db.commit()
        return added


# ---------------------------------------------------------------- API

class CheckInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    account_ids: list[int] | None = Field(None, max_length=500)
    all: StrictBool = False


class ManualInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    state: Literal["clear", "spam_block", "banned"]
    until: datetime | None = None
    reason: Literal[REASONS] | None = None  # type: ignore[valid-type]


class SettingsInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    auto_check: StrictBool


def sse(name, payload):
    return f"event: {name}\ndata: {json.dumps(payload, ensure_ascii=False, separators=(',', ':'))}\n\n"


def account_status_router(get_db, *, ask=None):
    router = APIRouter(prefix="/api/account-status")
    DB = Annotated[AsyncSession, Depends(get_db)]
    state = {"job": None, "task": None}
    auto = AutoChecker(state, ask)
    STATUS_BUS.reopen()

    async def overview(db):
        from account_folders import folder_list
        rows = await account_statuses(db)
        return {"accounts": list(rows.values()), "job": state["job"].view() if state["job"] else None,
                "auto": await auto.payload(db), "folders": await folder_list(db),
                "sent_at": stamp(utc_now())}

    @router.get("")
    async def statuses(db: DB):
        return await overview(db)

    @router.get("/stream")
    async def stream(request: Request, db: DB):
        """SSE: повний стан при підключенні, далі лише змінені акаунти одразу після запису в SQLite.

        Після розриву браузер перепідключається (retry 1 с) і знову отримує повний стан.
        """
        sessions = async_sessionmaker(db.bind, expire_on_commit=False)
        await db.close()

        async def load():
            async with sessions() as session:
                return await overview(session)

        async def events():
            yield "retry: 1000\n\n"
            previous = None
            while not STATUS_BUS.closed:
                version = STATUS_BUS.version
                # Закриття вкладки під час читання не перериває сесію SQLite посередині запиту.
                current = await asyncio.shield(asyncio.ensure_future(load()))
                if previous is None:
                    yield sse("snapshot", {**current, "version": version})
                else:
                    old = {row["id"]: row for row in previous["accounts"]}
                    changed = [row for row in current["accounts"] if old.get(row["id"]) != row]
                    ids = {row["id"] for row in current["accounts"]}
                    removed = [key for key in old if key not in ids]
                    extra = {key: current[key] for key in ("job", "auto", "folders") if current[key] != previous[key]}
                    if changed or removed or extra:
                        yield sse("update", {"accounts": changed, "removed": removed, **extra,
                                             "sent_at": current["sent_at"], "version": version})
                previous = current
                if await request.is_disconnected():
                    break
                if not await STATUS_BUS.wait(version, STREAM_RECHECK):
                    yield ": ping\n\n"
                await asyncio.sleep(STREAM_DEBOUNCE)

        return StreamingResponse(events(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    @router.get("/check")
    async def check_status():
        return state["job"].view() if state["job"] else None

    @router.post("/check")
    async def check(data: CheckInput, db: DB):
        if state["job"] is not None and state["job"].status == "running":
            raise HTTPException(409, "Перевірка вже виконується")
        if data.all == (data.account_ids is not None):
            raise HTTPException(422, "Вкажіть акаунти або перевірку всіх акаунтів")
        query = select(TelegramAccount.id).order_by(TelegramAccount.id)
        if not data.all:
            query = query.where(TelegramAccount.id.in_(data.account_ids))
        ids = list(await db.scalars(query))
        if not ids:
            raise HTTPException(422, "Акаунтів для перевірки не знайдено")
        job = CheckJob(ids)
        state["job"] = job
        sessions = async_sessionmaker(db.bind, expire_on_commit=False)
        state["task"] = asyncio.create_task(run_checks(sessions, job, ask=ask))
        STATUS_BUS.bump()
        return job.view()

    @router.post("/check/stop")
    async def stop():
        if state["job"] is None or state["job"].status != "running":
            raise HTTPException(409, "Перевірка не виконується")
        state["job"].stop.set()
        STATUS_BUS.bump()
        return state["job"].view()

    @router.get("/settings")
    async def settings(db: DB):
        return await auto.payload(db)

    @router.put("/settings")
    async def save_settings(data: SettingsInput, db: DB):
        row = await db.get(AccountStatusSettings, 1)
        if row is None:
            row = AccountStatusSettings(id=1)
            db.add(row)
        row.auto_check, row.updated_at = data.auto_check, utc_now()
        await db.commit()
        return await auto.payload(db)

    @router.put("/{account_id}")
    async def manual(account_id: int, data: ManualInput, db: DB):
        if await db.get(TelegramAccount, account_id) is None:
            raise HTTPException(404, "Акаунт не знайдено")
        if data.state != "spam_block" and data.until is not None:
            raise HTTPException(422, "Дату завершення можна вказати лише для SpamBlock")
        until = data.until.astimezone(timezone.utc).replace(tzinfo=None) if data.until and data.until.tzinfo else data.until
        await record_antispam(db, account_id, data.state, "manual", until=until, reason=data.reason,
                              operation="manual_entry")
        await db.commit()
        return (await account_statuses(db, [account_id]))[account_id]

    @router.get("/{account_id}/history")
    async def history(account_id: int, db: DB):
        rows = await db.scalars(select(TelegramAccountAntispamEvent).where(
            TelegramAccountAntispamEvent.account_id == account_id,
        ).order_by(TelegramAccountAntispamEvent.id.desc()).limit(50))
        return [{"state": row.state, "previous_state": row.previous_state, "source": row.source,
                 "until": stamp(row.until), "reason": row.reason, "operation": row.operation,
                 "occurred_at": stamp(row.occurred_at)} for row in rows]

    @router.get("/{account_id}/reply")
    async def last_reply(account_id: int, db: DB):
        """Текст останньої відповіді @SpamBot, на якій ґрунтується поточний статус."""
        row = await db.get(TelegramAccountAntispam, account_id)
        if row is None:
            return {"text": None, "checked_at": None, "attempt_at": None}
        return {"text": row.reply_text, "checked_at": stamp(row.checked_at), "attempt_at": stamp(row.attempt_at)}

    async def startup(sessions):
        STATUS_BUS.reopen()
        try:
            added = await backfill_restrictions(sessions)
            if added:
                logger.info("Перенесено в історію антиспам-статусів обмежень: %s", added)
        except Exception:
            logger.exception("Не вдалося перенести обмеження в історію антиспам-статусів")
        auto.start(sessions)

    async def shutdown():
        STATUS_BUS.close()
        await auto.stop()
        if state["job"] is not None:
            state["job"].stop.set()
        if state["task"] is not None and not state["task"].done():
            state["task"].cancel()
    router.startup, router.shutdown, router.auto = startup, shutdown, auto
    return router
