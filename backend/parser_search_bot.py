import asyncio
import hashlib
import re
import unicodedata
from contextlib import asynccontextmanager

from telethon.errors import FloodWaitError
from telethon.helpers import add_surrogate, del_surrogate
from telethon.tl.types import InlineButtonTypeCallback, InlineButtonTypeUrl, MessageEntityTextUrl

from parser_web_providers import username
from telegram_service import (
    DialogSyncError, TELEGRAM_API_HASH, TELEGRAM_API_ID, TelegramClient, get_session_path, guarded_telegram_read,
)

BOT = "@en_SearchBot"
BOT_PROVIDER = "en_searchbot_auto"
HISTORY_PROVIDER = "en_searchbot_history"
HISTORY_BATCH = 30
ACTION_DELAY = 5
NEXT_PAGE = {"next", "next page", "далее", "следующая", "следующая страница", "вперёд", "вперед",
             "→", "➡", "➜", "➝", "➔", "⟶", "⟹", "»", "›", "▶", "⏩", "⏭"}
GROUP_BUTTONS = {"👥", "groups", "группы", "групи", "👥 groups", "👥 группы", "👥 групи"}
GROUP_WORD = r"(?:groups?|групп[ыа]|групи)"
NON_GROUP = re.compile(r"(?:^|[·|\[(])\s*(?:channel|канал|bot|бот|profile|профиль)(?=\s*[:·|\])–—-]|\s*$)|(?:📢|🤖)", re.I)
PAGE = re.compile(r"(?im)^\s*(?:(?:page|страница|сторінка)\s+)?(\d{1,5})\s*(?:/|of|из|із)\s*(\d{1,5})\s*$")
EMPTY_RESULTS = re.compile(r"(?im)^\s*(?:no (?:groups|results) found|no results|nothing found|ничего не найдено|нет результатов|группы не найдены)\b")
PUBLIC_LINK = re.compile(r"https?://(?:www\.)?(?:t\.me|telegram\.me)/[A-Za-z0-9_+/]+|(?<![\w/])@[A-Za-z][A-Za-z0-9_]{4,31}\b", re.I)
SERVICE_LIMIT = re.compile(
    r"\s*(?:⚠\ufe0f?\s*)?(?:captcha|premium|payment|rate limit|try again later|капча|подписка|оплата|лимит|слишком много)\b",
    re.I,
)


def buttons(message):
    return [button for row in (message.buttons or []) for button in row]


class BotProtocolError(ValueError):
    pass


async def prepare_dialog(client, peer, state, save, can_continue, *, permitted):
    def has_search_prompt(messages):
        return any(not message.out and (callback(message, GROUP_BUTTONS) is not None or groups_applied(message)
                   or re.search(r"(?i)\b(?:enter (?:a |your )?query|введіть запит|введите запрос)\b",
                                message.raw_text or "")) for message in messages)

    messages = await client.get_messages(peer, limit=10)
    latest = next((message for message in messages if not message.out), None)
    if latest and any(SERVICE_LIMIT.match(line) for line in (latest.raw_text or "").splitlines()[:2]):
        raise BotProtocolError("service_limit")
    if state.get("ready"):
        return
    if has_search_prompt(messages):
        await save({"ready": True})
        return
    if state.get("start_reserved"):
        raise BotProtocolError("bot_start_unconfirmed")
    if messages:
        raise BotProtocolError("bot_manual_action")
    if not permitted:
        raise BotProtocolError("bot_initialization_permission_required")
    from group_discovery_telegram import GroupSearchInterrupted
    await asyncio.sleep(ACTION_DELAY)
    if not await can_continue():
        raise GroupSearchInterrupted()
    await save({"start_reserved": True})
    try:
        await client.send_message(peer, "/start", parse_mode=None)
    except FloodWaitError:
        await save({})
        raise
    for _ in range(3):
        await asyncio.sleep(ACTION_DELAY)
        if not await can_continue():
            raise GroupSearchInterrupted()
        if has_search_prompt(await client.get_messages(peer, limit=10)):
            await save({"ready": True})
            return
    raise BotProtocolError("bot_start_pending")


def label(value):
    return unicodedata.normalize("NFKC", value).translate({0xFE0E: None, 0xFE0F: None, 0x200D: None}).strip().casefold()


def callback(message, labels):
    matches = [button for button in buttons(message) if isinstance(button.button.type, InlineButtonTypeCallback)
               and not button.button.type.requires_password and label(button.text) in labels]
    return matches[0] if len(matches) == 1 else None


def signature(message):
    raw = repr((message.raw_text, [(button.text, button.data, button.url) for button in buttons(message)]))
    return hashlib.sha256(raw.encode()).hexdigest()


def extract(message, *, marked_only=False):
    found = {}
    rejected = set()

    def add(link, title):
        if marked_only and "👥" not in title:
            return
        if name := username("https://t.me/" + link[1:] if link.startswith("@") else link):
            if NON_GROUP.search(title):
                rejected.add(name)
            else:
                found.setdefault(name, {"url": "https://t.me/" + name, "title": title[:320]})

    for line in (message.raw_text or "").splitlines():
        for match in PUBLIC_LINK.finditer(line):
            add(match[0], line)
    for button in buttons(message):
        if isinstance(button.button.type, InlineButtonTypeUrl):
            add(button.url, button.text)
    raw = add_surrogate(message.raw_text or "") if marked_only else ""
    for entity, text in message.get_entities_text(MessageEntityTextUrl):
        if marked_only:
            start = raw.rfind("\n", 0, entity.offset) + 1
            end = raw.find("\n", entity.offset + entity.length)
            text = del_surrogate(raw[start:end if end != -1 else len(raw)])
        add(entity.url, text)
    return [result for name, result in found.items() if name not in rejected]


def groups_applied(message):
    heading = (message.raw_text or "").splitlines()[:3]
    return any(not re.search(r"\b(?:channels?|канал[ыи]?)\b", line, re.I)
               and re.match(rf"^(?:👥\s*|(?:filter|фильтр|фільтр)\s*:\s*)?{GROUP_WORD}\b", label(line))
               for line in heading) or any(
        re.search(r"[✅✓✔☑]", button.text)
        and label(re.sub(r"[✅✓✔☑]", "", button.text)) in GROUP_BUTTONS for button in buttons(message)
    )


def page_total(message):
    for text in [message.raw_text or "", *(button.text for button in buttons(message))]:
        if match := PAGE.search(text):
            current, total = map(int, match.groups())
            if 1 <= current <= total:
                return total
    return None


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
async def read_history_batch(phone, cursor, can_continue):
    from group_discovery_telegram import GroupSearchInterrupted

    await asyncio.sleep(ACTION_DELAY)
    if not await can_continue():
        raise GroupSearchInterrupted()
    after = cursor.get("after", 0)
    async with asyncio.timeout(30):
        async with connected_client(phone) as client:
            peer = await client.get_input_entity(BOT)
            messages = await client.get_messages(peer, limit=HISTORY_BATCH, offset_id=after, reverse=True)
    links = [
        item for message in messages if not message.out
        for item in extract(message, marked_only=not groups_applied(message))
    ]
    return links, {
        "after": max((message.id for message in messages), default=after),
        "pages": (cursor.get("pages", 0) if "after" in cursor else 0) + bool(messages),
        "messages": (cursor.get("messages", 0) if "after" in cursor else 0) + len(messages),
        "done": len(messages) < HISTORY_BATCH,
    }


@guarded_telegram_read
async def search_page(phone, keyword, cursor, reserve, can_continue, *, prepare=None):
    from group_discovery_telegram import GroupSearchInterrupted

    pending = cursor.get("pending")
    if cursor.get("inflight") and not (pending and pending.get("threshold")):
        raise BotProtocolError("unconfirmed_action")
    if cursor.get("pages") and not cursor.get("phase"):
        raise BotProtocolError("legacy_unfiltered_page")
    async with connected_client(phone) as client:
        if not await client.is_user_authorized():
            raise DialogSyncError("unauthorized")
        peer = await client.get_input_entity(BOT)
        if prepare and not pending and not cursor.get("phase"):
            await prepare(client, peer)
        pages = cursor.get("pages", 0)
        seen = cursor.get("seen", [])
        if not pending:
            action = {"filter": "filter", "groups": "next"}.get(cursor.get("phase"), "query")
            previous = None
            if action != "query":
                previous = await client.get_messages(peer, ids=cursor["message"])
                if not previous or signature(previous) != cursor["signature"]:
                    raise BotProtocolError("message_changed")
                button = callback(previous, GROUP_BUTTONS if action == "filter" else NEXT_PAGE)
                if button is None:
                    raise BotProtocolError("group_filter_missing" if action == "filter" else "pagination_changed")
            await asyncio.sleep(ACTION_DELAY)
            if not await can_continue():
                raise GroupSearchInterrupted
            await reserve({**cursor, "inflight": True, "pending": {"action": action}})
            try:
                if previous:
                    await button.click()
                    threshold = previous.id
                else:
                    sent = await client.send_message(peer, keyword, parse_mode=None)
                    threshold = sent.id
            except FloodWaitError:
                await reserve(cursor)
                raise
            pending = {"action": action, "threshold": threshold}
            await reserve({**cursor, "inflight": True, "pending": pending})
        action, threshold = pending["action"], pending["threshold"]
        async with asyncio.timeout(20):
            while True:
                if not await can_continue():
                    raise GroupSearchInterrupted
                for incoming in await client.get_messages(peer, limit=5):
                    if incoming.out or incoming.id < threshold:
                        continue
                    digest = signature(incoming)
                    if incoming.id == threshold and (action == "query" or digest == cursor.get("signature")):
                        continue
                    text = (incoming.raw_text or "").casefold()
                    if any(SERVICE_LIMIT.match(line) for line in text.splitlines()[:2]):
                        raise BotProtocolError("service_limit")
                    if action == "query":
                        if callback(incoming, GROUP_BUTTONS) is not None:
                            return [], {"phase": "filter", "pages": 0, "message": incoming.id, "signature": digest}
                        if EMPTY_RESULTS.search(text) and not extract(incoming):
                            return [], {"pages": 0, "total_pages": 0, "done": True}
                        await reserve({**cursor, "inflight": True, "pending": pending,
                                       "response": {"id": incoming.id, "buttons": len(buttons(incoming)),
                                                    "group_buttons": sum(label(button.text) in GROUP_BUTTONS
                                                                         for button in buttons(incoming))}})
                        raise BotProtocolError("group_filter_missing")
                    if action == "filter" and not (groups_applied(incoming) or (
                            re.search(r"(?im)^\s*no groups found\b", text) and not extract(incoming))):
                        raise BotProtocolError("group_filter_unconfirmed")
                    if digest in seen:
                        return [], {"phase": "groups", "pages": pages, "done": True,
                                    "total_pages": cursor.get("total_pages")}
                    links = extract(incoming)
                    total = page_total(incoming) or cursor.get("total_pages")
                    more = callback(incoming, NEXT_PAGE) is not None
                    blocked = not more and bool(total and pages + 1 < total)
                    return links, {"phase": "groups", "pages": pages + 1, "message": incoming.id, "signature": digest,
                                   "total_pages": total, "seen": [*seen, digest], "done": not more and not blocked,
                                   **({"blocked": True, "error": "pagination_missing"} if blocked else {})}
                await asyncio.sleep(2)
