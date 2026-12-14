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
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Annotated, Literal
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, StrictBool
from sqlalchemy import func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from models import (
    CoordinatorRestriction, TelegramAccount, TelegramAccountAntispam, TelegramAccountAntispamEvent,
    TelegramAccountAvailability, TelegramAccountChat, TelegramAccountFolderMember, TelegramChat,
)

logger = logging.getLogger(__name__)

SPAMBOT = "SpamBot"
CHECK_PAUSE = 4.0          # пауза між акаунтами під час масової перевірки
REPLY_POLLS = 6            # скільки разів читати відповідь бота
REPLY_INTERVAL = 2.0
CHECK_TIMEOUT = 40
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
               r"gemeldet", r"signal")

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
    "يناير": 1, "فبراير": 2, "مارس": 3, "أبريل": 4, "ابريل": 4, "مايو": 5, "يونيو": 6, "يوليو": 7,
    "أغسطس": 8, "اغسطس": 8, "سبتمبر": 9, "أكتوبر": 10, "اكتوبر": 10, "نوفمبر": 11, "ديسمبر": 12,
}
_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹", "01234567890123456789")
_WORD = r"([^\W\d_]{3,}\.?)"
_TIME = r"(?:[,،\s]+(?:в|at|um|à|alle|o|saat|في|pukul)?\s*(\d{1,2}):(\d{2}))?"
_DATE_PATTERNS = (
    re.compile(r"(\d{1,2})\s+" + _WORD + r"\s+(\d{4})" + _TIME, re.UNICODE),            # 25 Dec 2026, 14:00
    re.compile(_WORD + r"\s+(\d{1,2}),?\s+(\d{4})" + _TIME, re.UNICODE),                 # Dec 25, 2026 14:00
    re.compile(r"(\d{1,2})[./](\d{1,2})[./](\d{4})" + _TIME),                             # 25.12.2026 14:00
    re.compile(r"(\d{4})-(\d{2})-(\d{2})(?:[T\s](\d{1,2}):(\d{2}))?"),                    # 2026-12-25 14:00
)


def _month(word):
    word = word.casefold().rstrip(".")
    for size in (4, 3):
        if (value := _MONTHS.get(word[:size])) is not None:
            return value
    return _MONTHS.get(word)


def _clock(hour, minute):
    return (int(hour), int(minute)) if hour is not None else (0, 0)


def parse_until(text):
    """Дата завершення обмеження з відповіді @SpamBot (UTC) або None, якщо дату не вказано чи не розпізнано."""
    text = text.translate(_DIGITS)
    for index, pattern in enumerate(_DATE_PATTERNS):
        for match in pattern.finditer(text):
            groups = match.groups()
            try:
                if index == 0:
                    day, month, year = int(groups[0]), _month(groups[1]), int(groups[2])
                    hour, minute = _clock(groups[3], groups[4])
                elif index == 1:
                    month, day, year = _month(groups[0]), int(groups[1]), int(groups[2])
                    hour, minute = _clock(groups[3], groups[4])
                elif index == 2:
                    day, month, year = int(groups[0]), int(groups[1]), int(groups[2])
                    hour, minute = _clock(groups[3], groups[4])
                else:
                    year, month, day = int(groups[0]), int(groups[1]), int(groups[2])
                    hour, minute = _clock(groups[3], groups[4])
                if month is None:
                    continue
                return datetime(year, month, day, hour, minute)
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

async def record_antispam(db, account_id, state, source, *, until=None, reason=None, now=None):
    """Зберігає підтверджений стан. Подія історії додається лише тоді, коли стан, дата або причина змінилися."""
    now = now or utc_now()
    row = await db.get(TelegramAccountAntispam, account_id)
    changed = row is None or (row.state, row.until, row.reason) != (state, until, reason)
    if row is None:
        row = TelegramAccountAntispam(account_id=account_id, changed_at=now)
        db.add(row)
    if changed:
        row.changed_at = now
        db.add(TelegramAccountAntispamEvent(account_id=account_id, state=state, source=source, until=until,
                                            reason=reason, occurred_at=now))
    row.state, row.source, row.until, row.reason, row.checked_at = state, source, until, reason, now
    row.attempt_at, row.attempt_error = now, None
    if state == "clear":
        # Підтверджена відсутність обмежень знімає лише антиспам-обмеження; втрата авторизації лишається.
        await db.execute(update(CoordinatorRestriction).where(
            CoordinatorRestriction.scope == "account", CoordinatorRestriction.subject_id == account_id,
            CoordinatorRestriction.reason.in_(tuple(RESTRICTION_ANTISPAM)), CoordinatorRestriction.recovered_at.is_(None),
        ).values(recovered_at=now))
    return changed


async def record_attempt_failure(db, account_id, error, *, now=None):
    """Невдала спроба не змінює вже підтверджений стан; без нього акаунт отримує «не вдалося перевірити»."""
    now = now or utc_now()
    row = await db.get(TelegramAccountAntispam, account_id)
    if row is None:
        row = TelegramAccountAntispam(account_id=account_id, state="check_failed", source="spambot", checked_at=now,
                                      changed_at=now)
        db.add(row)
        db.add(TelegramAccountAntispamEvent(account_id=account_id, state="check_failed", source="spambot",
                                            reason=error, occurred_at=now))
    row.attempt_at, row.attempt_error = now, error
    if row.state == "check_failed":
        row.reason, row.checked_at = error, now


async def record_publication_block(db, account_id, category, now=None):
    """Відмова Telegram під час публікації (PEER_FLOOD, USER_BANNED_IN_CHANNEL, FROZEN_*) — підтверджене обмеження."""
    if (mapped := RESTRICTION_ANTISPAM.get(category)) is None:
        return
    state, reason = mapped
    row = await db.get(TelegramAccountAntispam, account_id)
    if row is not None and row.state == state and row.until is None and row.reason == reason:
        row.checked_at = now or utc_now()
        return
    await record_antispam(db, account_id, state, "telegram_error", reason=reason, now=now)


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
                        "attempt_at": stamp(stored.attempt_at), "attempt_error": stored.attempt_error}
        else:
            antispam = {"state": "unchecked", "source": None, "checked_at": None, "until": None, "reason": None,
                        "changed_at": None, "attempt_at": None, "attempt_error": None}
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
        flood = max((item.retry_at for item in held if item.reason == "rate_limit" and item.retry_at > now), default=None)
        code, tone = combine(connection, antispam, flood, len(groups.get(account_id, ())), now)
        output[account_id] = {
            "id": account_id, "status": code, "tone": tone, "connection": connection, "enabled": enabled,
            "availability_checked_at": stamp(availability_at), "antispam": antispam,
            "flood_until": stamp(flood), "group_restrictions": sorted(groups.get(account_id, ())),
            "publication_blocked": antispam["state"] in BLOCKING, "folder_id": folder_id,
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
            for _ in range(REPLY_POLLS):
                await asyncio.sleep(REPLY_INTERVAL)
                async for message in client.iter_messages(bot, limit=3, min_id=sent.id):
                    if not message.out and message.message:
                        return message.message
            return None
        finally:
            await client.disconnect()

    return await run(phone)


def classify_error(error):
    """Помилка Telegram під час перевірки -> (стан, причина) для підтвердженого стану або (None, помилка спроби)."""
    from telethon import errors
    from telegram_service import DialogSyncError
    if isinstance(error, DialogSyncError):
        return None, {"rate_limit": "flood_wait", "unauthorized": "account_unauthorized"}.get(error.category,
                                                                                              "network_error")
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


async def check_account(sessions, account_id, *, ask=None):
    """Одна перевірка акаунта. Повертає підсумковий код для прогресу."""
    from telegram_service import telegram_read_retry_after
    ask = ask or ask_spambot
    async with sessions() as db:
        account = await db.get(TelegramAccount, account_id)
        if account is None:
            return "missing"
        flood = await db.scalar(select(CoordinatorRestriction.subject_id).where(
            CoordinatorRestriction.scope == "account", CoordinatorRestriction.subject_id == account_id,
            CoordinatorRestriction.reason == "rate_limit", CoordinatorRestriction.retry_at > utc_now(),
        ))
        phone, connected, enabled = account.phone, account.status == "connected", account.enabled
    error = ("disabled" if not enabled else "not_connected" if not connected
             else "flood_wait" if flood is not None or telegram_read_retry_after(phone) else None)
    verdict = confirmed = None
    if error is None:
        try:
            async with asyncio.timeout(CHECK_TIMEOUT):
                verdict = parse_spambot_reply(reply := await ask(phone))
            if reply is None:
                error = "no_reply"
            elif verdict.state == "unrecognized":
                error = "unrecognized_reply"
        except asyncio.CancelledError:
            raise
        except TimeoutError:
            error = "no_reply"
        except Exception as failure:  # noqa: BLE001 - класифікуємо будь-яку відмову Telegram
            confirmed, error = classify_error(failure)
    async with sessions() as db:
        now = utc_now()
        if confirmed is not None:
            state, reason = confirmed
            await record_antispam(db, account_id, state, "telegram_error", reason=reason, now=now)
            result = state
        elif error is None:
            await record_antispam(db, account_id, verdict.state, "spambot", until=verdict.until,
                                  reason=verdict.reason, now=now)
            result = verdict.state
        else:
            await record_attempt_failure(db, account_id, error, now=now)
            result = error
        await db.commit()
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


def account_status_router(get_db, *, ask=None):
    router = APIRouter(prefix="/api/account-status")
    DB = Annotated[AsyncSession, Depends(get_db)]
    state = {"job": None, "task": None}

    @router.get("")
    async def statuses(db: DB):
        rows = await account_statuses(db)
        return {"accounts": list(rows.values()), "job": state["job"].view() if state["job"] else None}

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
        return job.view()

    @router.post("/check/stop")
    async def stop():
        if state["job"] is None or state["job"].status != "running":
            raise HTTPException(409, "Перевірка не виконується")
        state["job"].stop.set()
        return state["job"].view()

    @router.put("/{account_id}")
    async def manual(account_id: int, data: ManualInput, db: DB):
        if await db.get(TelegramAccount, account_id) is None:
            raise HTTPException(404, "Акаунт не знайдено")
        if data.state != "spam_block" and data.until is not None:
            raise HTTPException(422, "Дату завершення можна вказати лише для SpamBlock")
        until = data.until.astimezone(timezone.utc).replace(tzinfo=None) if data.until and data.until.tzinfo else data.until
        await record_antispam(db, account_id, data.state, "manual", until=until, reason=data.reason)
        await db.commit()
        return (await account_statuses(db, [account_id]))[account_id]

    @router.get("/{account_id}/history")
    async def history(account_id: int, db: DB):
        rows = await db.scalars(select(TelegramAccountAntispamEvent).where(
            TelegramAccountAntispamEvent.account_id == account_id,
        ).order_by(TelegramAccountAntispamEvent.id.desc()).limit(50))
        return [{"state": row.state, "source": row.source, "until": stamp(row.until), "reason": row.reason,
                 "occurred_at": stamp(row.occurred_at)} for row in rows]

    async def shutdown():
        if state["job"] is not None:
            state["job"].stop.set()
        if state["task"] is not None and not state["task"].done():
            state["task"].cancel()
    router.shutdown = shutdown
    return router
