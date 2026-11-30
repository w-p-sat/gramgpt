import asyncio
import hashlib
import re
from contextlib import asynccontextmanager

from telethon.errors import FloodWaitError
from telethon.tl.types import InlineButtonTypeCallback, InlineButtonTypeUrl, MessageEntityTextUrl

from parser_web_providers import username
from telegram_service import (
    DialogSyncError, TELEGRAM_API_HASH, TELEGRAM_API_ID, TelegramClient, get_session_path, guarded_telegram_read,
)

BOT = "@en_SearchBot"
BOT_PROVIDER = "en_searchbot_auto"
ACTION_DELAY = 5
NEXT_PAGE = {"next", "next page", "далее", "следующая", "следующая страница", "вперёд", "вперед", "→", "»", "▶"}
PUBLIC_LINK = re.compile(r"https?://(?:www\.)?(?:t\.me|telegram\.me)/[A-Za-z0-9_+/]+|(?<![\w/])@[A-Za-z][A-Za-z0-9_]{4,31}\b", re.I)


def buttons(message):
    return [button for row in (message.buttons or []) for button in row]


def next_button(message):
    matches = [button for button in buttons(message) if isinstance(button.button.type, InlineButtonTypeCallback)
               and not button.button.type.requires_password and button.text.strip().casefold().rstrip("\ufe0f") in NEXT_PAGE]
    return matches[0] if len(matches) == 1 else None


def signature(message):
    raw = repr((message.raw_text, [(button.text, button.data, button.url) for button in buttons(message)]))
    return hashlib.sha256(raw.encode()).hexdigest()


def extract(message):
    found = {}
    for line in (message.raw_text or "").splitlines():
        if re.search(r"\b(?:channel|канал|bot|бот|profile|профиль)\s*[:·|]", line, re.I):
            continue
        for match in PUBLIC_LINK.finditer(line):
            link = match[0]
            name = username("https://t.me/" + link[1:] if link.startswith("@") else link)
            if name:
                found[name] = {"url": "https://t.me/" + name, "title": line[:320]}
    for button in buttons(message):
        if isinstance(button.button.type, InlineButtonTypeUrl) and (name := username(button.url)):
            found.setdefault(name, {"url": "https://t.me/" + name, "title": button.text[:320]})
    for entity, text in message.get_entities_text(MessageEntityTextUrl):
        if name := username(entity.url):
            found.setdefault(name, {"url": "https://t.me/" + name, "title": text[:320]})
    return list(found.values())


@asynccontextmanager
async def connected_client(phone):
    client = TelegramClient(str(get_session_path(phone)), TELEGRAM_API_ID, TELEGRAM_API_HASH,
                            receive_updates=False, flood_sleep_threshold=0, request_retries=0)
    try:
        await client.connect()
        yield client
    finally:
        await client.disconnect()


@guarded_telegram_read
async def search_page(phone, keyword, cursor, reserve, can_continue):
    from group_discovery_telegram import GroupSearchInterrupted

    if cursor.get("inflight"):
        raise ValueError("Попередня дія бота не підтверджена")
    async with connected_client(phone) as client:
        if not await client.is_user_authorized():
            raise DialogSyncError("unauthorized")
        peer = await client.get_input_entity(BOT)
        pages = cursor.get("pages", 0)
        seen = cursor.get("seen", [])
        if pages:
            previous = await client.get_messages(peer, ids=cursor["message"])
            if not previous or signature(previous) != cursor["signature"]:
                raise ValueError("Попередню сторінку бота змінено")
            button = next_button(previous)
            if button is None:
                return [], {**cursor, "done": True}
        await asyncio.sleep(ACTION_DELAY)
        if not await can_continue():
            raise GroupSearchInterrupted
        await reserve({**cursor, "inflight": True})
        try:
            if pages:
                await button.click()
                threshold = previous.id
            else:
                sent = await client.send_message(peer, keyword, parse_mode=None)
                threshold = sent.id
        except FloodWaitError:
            await reserve(cursor)
            raise
        async with asyncio.timeout(20):
            while True:
                if not await can_continue():
                    raise GroupSearchInterrupted
                for incoming in await client.get_messages(peer, limit=5):
                    if incoming.out or incoming.id < threshold:
                        continue
                    digest = signature(incoming)
                    if incoming.id == threshold and (not pages or digest == cursor["signature"]):
                        continue
                    if digest in seen:
                        return [], {**cursor, "done": True}
                    text = (incoming.raw_text or "").casefold()
                    if re.search(r"\b(?:captcha|premium|subscribe|payment|rate limit|try again later|капча|подписка|оплата|лимит|слишком много)\b", text):
                        raise ValueError("Бот повідомив про обмеження або платний доступ")
                    links = extract(incoming)
                    if not links and not re.search(r"no results|nothing found|ничего не найдено|нет результатов", text):
                        raise ValueError("Невідомий формат відповіді бота")
                    return links, {"pages": pages + 1, "message": incoming.id, "signature": digest,
                                   "seen": [*seen, digest], "done": next_button(incoming) is None}
                await asyncio.sleep(2)
