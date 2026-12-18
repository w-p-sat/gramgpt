"""Праймінг: розбір отримувачів, інтервали, робочі години й попередній розклад. Без мережі й бази.

Розклад будується з двох незалежних інтервалів:
- «Пауза між стартами акаунтів» — зсув першого старту кожного наступного відправника;
- «Пауза між діями одного акаунта» — мінімальний проміжок між діями того самого відправника.
Кожен отримувач призначається рівно одному відправнику (по колу), тож у завданні не обробляється двічі.
Дії поза робочим вікном переносяться на початок наступного дозволеного вікна, а не виконуються мовчки.
"""
import heapq
import re
from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

MAX_RECIPIENTS = 100
MAX_SENDERS = 500
MAX_CONCURRENCY = 10
MAX_REAL_CONCURRENCY = 3
REAL_MIN_ACTION_GAP = 60  # секунд: одна реальна перевірка триває близько хвилини
REAL_ACTION_SECONDS = 45  # оцінка тривалості реальної перевірки для розкладу
SIM_ACTION_SECONDS = 2
MAX_HORIZON = timedelta(days=14)

USERNAME = re.compile(r"^[a-z][a-z0-9_]{3,30}[a-z0-9]$")
LINK = re.compile(r"^(?:https?://)?(?:www\.)?(?:t\.me|telegram\.me|telegram\.dog)/(.*)$", re.IGNORECASE)
ERRORS = {
    "invalid": "Некоректний username: 5–32 символи, латиниця, цифри й «_», починається з літери",
    "invite": "Запрошувальні посилання не підтримуються",
    "unsupported": "Непідтримувана адреса: вкажіть @username або посилання t.me/username",
}
WEEKDAYS = ("Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Нд")


def normalize_username(line):
    """(username | None, код помилки | None). Порожній рядок — (None, None)."""
    text = " ".join((line or "").split())
    if not text:
        return None, None
    match = LINK.match(text)
    if match:
        path = match.group(1).split("?")[0].split("#")[0].strip("/")
        if path.startswith("+") or path.lower().startswith("joinchat"):
            return None, "invite"
        parts = [part for part in path.split("/") if part]
        if not parts:
            return None, "unsupported"
        text = parts[0]
    elif "/" in text or text.lower().startswith(("http", "www.")):
        return None, "unsupported"
    text = text.removeprefix("@").lower()
    if not USERNAME.match(text) or "__" in text:
        return None, "invalid"
    return text, None


def parse_recipients(text):
    """Рядки зберігаються для виправлення: некоректні не відкидаються мовчки, дублікати — без урахування регістру."""
    seen, items = set(), []
    for line in (text or "").replace("\ufeff", "").splitlines():
        username, error = normalize_username(line)
        if username is None and error is None:
            continue
        duplicate = username is not None and username in seen
        if username:
            seen.add(username)
        items.append({"line": " ".join(line.split())[:200], "username": username, "error": error,
                      "duplicate": duplicate})
    return {"items": items, "total": len(items), "unique": len(seen),
            "duplicates": sum(item["duplicate"] for item in items),
            "invalid": sum(bool(item["error"]) for item in items),
            "usernames": list(dict.fromkeys(item["username"] for item in items if item["username"])),
            "over_limit": len(seen) > MAX_RECIPIENTS}


def hms_seconds(value):
    """{hours, minutes, seconds} → секунди. Лише цілі в межах 0–23, 0–59, 0–59."""
    hours, minutes, seconds = (value.get(key, 0) for key in ("hours", "minutes", "seconds"))
    for number, limit in ((hours, 23), (minutes, 59), (seconds, 59)):
        if type(number) is not int or not 0 <= number <= limit:
            raise ValueError("Години 0–23, хвилини й секунди 0–59, лише цілі числа")
    return hours * 3600 + minutes * 60 + seconds


def seconds_hms(total):
    total = int(total)
    return {"hours": total // 3600, "minutes": total % 3600 // 60, "seconds": total % 60}


def human_duration(total):
    total = int(round(total))
    days, rest = divmod(total, 86400)
    hours, rest = divmod(rest, 3600)
    minutes, seconds = divmod(rest, 60)
    parts = [f"{days} д" if days else "", f"{hours} год" if hours else "", f"{minutes} хв" if minutes else "",
             f"{seconds} с" if seconds or not (days or hours or minutes) else ""]
    return " ".join(part for part in parts if part)


def parse_clock(value):
    hour, minute = (int(part) for part in value.split(":"))
    return time(hour, minute)


@dataclass(frozen=True)
class Window:
    """Робоче вікно в часовому поясі: дні тижня (0 — понеділок) і години; all_day — цілодобово."""
    zone: ZoneInfo
    days: frozenset
    start: time = time(0, 0)
    end: time = time(0, 0)
    all_day: bool = True

    @classmethod
    def from_config(cls, config):
        try:
            zone = ZoneInfo(config.get("timezone") or "Europe/Kyiv")
        except (ZoneInfoNotFoundError, ValueError):
            raise ValueError("Невідомий часовий пояс") from None
        days = frozenset(config.get("days", range(7)))
        if not days or not days <= set(range(7)):
            raise ValueError("Виберіть хоча б один робочий день")
        all_day = bool(config.get("all_day", True))
        start, end = parse_clock(config.get("work_start", "00:00")), parse_clock(config.get("work_end", "00:00"))
        if not all_day and start == end:
            raise ValueError("Початок і завершення роботи не можуть збігатися")
        return cls(zone, days, start, end, all_day)

    def spans(self, around):
        """Вікна (UTC, naive), що починаються в локальні дні навколо моменту: від учора до +8 днів."""
        local_day = around.replace(tzinfo=timezone.utc).astimezone(self.zone).date()
        for offset in range(-1, 9):
            day = local_day + timedelta(days=offset)
            if day.weekday() not in self.days:
                continue
            if self.all_day:
                begin, finish = datetime.combine(day, time(0)), datetime.combine(day + timedelta(days=1), time(0))
            else:
                begin = datetime.combine(day, self.start)
                finish = datetime.combine(day + timedelta(days=1) if self.end <= self.start else day, self.end)
            yield self._utc(begin), self._utc(finish)

    def _utc(self, local):
        return local.replace(tzinfo=self.zone).astimezone(timezone.utc).replace(tzinfo=None)

    def next_allowed(self, instant):
        """Найраніший момент ≥ instant у дозволеному вікні."""
        best = None
        for begin, finish in self.spans(instant):
            if finish <= instant:
                continue
            candidate = max(begin, instant)
            if best is None or candidate < best:
                best = candidate
        if best is None:
            raise ValueError("У найближчі 8 днів немає дозволеного робочого вікна")
        return best

    def allows(self, instant):
        return self.next_allowed(instant) == instant

    def window_end(self, instant):
        """Кінець вікна, яке містить instant (або найближчого наступного)."""
        start = self.next_allowed(instant)
        ends = [finish for begin, finish in self.spans(start) if begin <= start < finish]
        return max(ends)


def assign(senders, recipients):
    """Отримувачі по колу: i-й отримувач — відправнику i mod n. Кожен отримувач рівно один раз."""
    count = len(senders)
    return {sender: recipients[index::count] for index, sender in enumerate(senders)}


def build_plan(senders, recipients, *, start, start_gap, action_gap, window, concurrency, action_seconds):
    """Попередній розклад: список дій (відправник, отримувач, номер дії, час UTC) і попередження."""
    if start_gap < 0 or action_gap <= 0:
        raise ValueError("Некоректні інтервали")
    plan = assign(senders, recipients)
    heap = [(start + timedelta(seconds=start_gap * position), position, 0)
            for position, sender in enumerate(senders) if plan[sender]]
    heapq.heapify(heap)
    duration = timedelta(seconds=action_seconds)
    slots, actions = [], []
    while heap:
        candidate, position, index = heapq.heappop(heap)
        at = window.next_allowed(candidate)
        while True:
            busy = [finish for begin, finish in slots if begin <= at < finish]
            if len(busy) < concurrency:
                break
            at = window.next_allowed(min(busy))
        slots.append((at, at + duration))
        sender = senders[position]
        actions.append({"sender": sender, "recipient": plan[sender][index], "index": index, "at": at,
                        "delayed": at > candidate})
        if index + 1 < len(plan[sender]):
            heapq.heappush(heap, (at + timedelta(seconds=action_gap), position, index + 1))
    actions.sort(key=lambda row: (row["at"], senders.index(row["sender"])))
    warnings = []
    if actions:
        first_end = window.window_end(actions[0]["at"])
        if actions[-1]["at"] >= first_end:
            warnings.append("window_overflow")
        if any(row["delayed"] for row in actions):
            warnings.append("shifted")
        if actions[-1]["at"] + duration - actions[0]["at"] > MAX_HORIZON:
            warnings.append("too_long")
    unused = [sender for sender in senders if not plan[sender]]
    return {"actions": actions, "warnings": warnings, "unused": unused,
            "start": actions[0]["at"] if actions else None,
            "end": actions[-1]["at"] + duration if actions else None}


WARNINGS = {
    "window_overflow": "Розклад не вміщується в одне робоче вікно: частину дій перенесено на наступні робочі години.",
    "shifted": "Частину дій зсунуто через робочі години або ліміт одночасних операцій.",
    "too_long": "Розклад триває понад 14 днів — зменште паузи або кількість отримувачів.",
}


def plan_view(plan, names):
    """Зведення для інтерфейсу: рядок на відправника з першим стартом, наступними діями й завершенням."""
    per = {}
    for row in plan["actions"]:
        per.setdefault(row["sender"], []).append(row)
    iso = lambda value: value.replace(tzinfo=timezone.utc).isoformat() if value else None
    rows = []
    for sender, actions in per.items():
        rows.append({"sender_id": sender, "sender": names.get(sender, f"#{sender}"),
                     "actions": [{"at": iso(row["at"]), "recipient": row["recipient"]} for row in actions],
                     "count": len(actions), "end": iso(actions[-1]["at"])})
    rows.sort(key=lambda row: row["actions"][0]["at"])
    duration = (plan["end"] - plan["start"]).total_seconds() if plan["start"] else 0
    return {"rows": rows, "unused": [{"sender_id": sender, "sender": names.get(sender, f"#{sender}")}
                                     for sender in plan["unused"]],
            "operations": len(plan["actions"]), "start": iso(plan["start"]), "end": iso(plan["end"]),
            "duration_seconds": duration, "duration": human_duration(duration),
            "warnings": [{"code": code, "text": WARNINGS[code]} for code in plan["warnings"]]}

