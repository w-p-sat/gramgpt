"""Бот перевірки власності отримувачів праймінгу (Telegram Bot API, лише стандартна бібліотека).

Налаштування через змінні середовища, без зберігання токена в базі чи журналі:
- PRIMING_VERIFY_BOT_TOKEN — токен власного бота;
- PRIMING_VERIFY_BOT_USERNAME — username цього бота (для посилання t.me/<бот>?start=<токен>).

Отримувач відкриває разове посилання зі свого акаунта й натискає «Start». Бот читається лише на запит оператора
(кнопка «Перевірити підтвердження»), постійного фонового опитування немає. Боту нічого не надсилається від імені
акаунтів GramGPT.
"""
import asyncio
import json
import os
import urllib.parse
import urllib.request

TIMEOUT = 15


class BotUnavailable(Exception):
    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


def config():
    token = os.getenv("PRIMING_VERIFY_BOT_TOKEN", "").strip()
    username = os.getenv("PRIMING_VERIFY_BOT_USERNAME", "").strip().lstrip("@")
    return {"token": token, "username": username} if token and username else None


def _get_updates(token, offset):
    query = urllib.parse.urlencode({"offset": offset, "timeout": 0, "allowed_updates": json.dumps(["message"])})
    request = urllib.request.Request(f"https://api.telegram.org/bot{token}/getUpdates?{query}")
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT) as response:  # noqa: S310 — фіксований хост Bot API
            body = json.loads(response.read().decode("utf-8"))
    except Exception:  # noqa: BLE001 — токен у тексті помилки не потрапляє в журнал
        raise BotUnavailable("network") from None
    if not body.get("ok"):
        raise BotUnavailable("rejected")
    return body.get("result", [])


async def updates(offset):
    """Повідомлення боту після offset: [{update_id, user_id, username, text}]. Інших даних не зберігаємо."""
    settings = config()
    if settings is None:
        raise BotUnavailable("not_configured")
    rows = []
    for update in await asyncio.to_thread(_get_updates, settings["token"], offset):
        message = update.get("message") or {}
        sender = message.get("from") or {}
        rows.append({"update_id": update.get("update_id", 0), "user_id": sender.get("id"),
                     "username": sender.get("username"), "is_bot": bool(sender.get("is_bot")),
                     "text": message.get("text") or "", "private": (message.get("chat") or {}).get("type") == "private"})
    return rows
