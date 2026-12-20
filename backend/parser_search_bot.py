import asyncio
import hashlib
import re
import sqlite3
import unicodedata
from contextlib import asynccontextmanager, closing

from telethon.errors import BotResponseTimeoutError, FloodWaitError
from telethon.helpers import add_surrogate, del_surrogate
from telethon.tl.functions.messages import GetBotCallbackAnswerRequest, GetCustomEmojiDocumentsRequest
from telethon.tl.types import (
    ButtonTypeDefault, DocumentAttributeCustomEmoji, InlineButtonTypeCallback, InlineButtonTypeUrl, MessageEntityTextUrl,
    ReplyInlineMarkup, ReplyKeyboardHide, ReplyKeyboardMarkup,
)

from parser_web_providers import username
from parser_telegram_load import pooled_parser_client
from telegram_service import (
    DialogSyncError, TELEGRAM_API_HASH, TELEGRAM_API_ID, TelegramClient, get_session_path, guarded_telegram_read,
)

BOT = "@en_SearchBot"
BOT_PROVIDER = "en_searchbot_auto"
HISTORY_PROVIDER = "en_searchbot_history"
HISTORY_BATCH = 30
KEYBOARD_LOOKBACK = 100


def session_authorizations(phone):
    session = get_session_path(phone).with_suffix(".session")
    if not session.is_file():
        return set()
    with closing(sqlite3.connect(session.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        return {hashlib.sha256(key).digest() for (key,) in db.execute(
            "SELECT auth_key FROM sessions WHERE auth_key IS NOT NULL") if key}


ACTION_DELAY = 5
# Each poll of the dialog waits for its shared parser request slot (a few seconds per running
# parser task), so 20 s expired after one or two polls although the bot had already replied.
REPLY_TIMEOUT = 60
REPLY_POLL_INTERVAL = 3
NEXT_PAGE = {"next", "next page", "далее", "следующая", "следующая страница", "вперёд", "вперед",
             "→", "➡", "➜", "➝", "➔", "⟶", "⟹", "»", "›", "▶", "⏩", "⏭"}
GROUP_BUTTONS = {"👥", "groups", "группы", "групи", "👥 groups", "👥 группы", "👥 групи"}
CHANNEL_BUTTONS = {"📣", "📢", "channels", "каналы", "канали"}
GROUP_WORD = r"(?:groups?|групп[ыа]|групи)"
NON_GROUP = re.compile(r"(?:^|[·|\[(])\s*(?:channel|канал|bot|бот|profile|профиль)(?=\s*[:·|\])–—-]|\s*$)|[📢📣🤖]", re.I)
PAGE = re.compile(r"(?im)^\s*(?:(?:page|страница|сторінка)\s+)?(\d{1,5})\s*(?:/|of|из|із)\s*(\d{1,5})\s*$")
EMPTY_RESULTS = re.compile(r"(?im)^\s*(?:no (?:groups|results) found|no results|nothing found|ничего не найдено|нет результатов|группы не найдены)\b")
PUBLIC_LINK = re.compile(r"https?://(?:www\.)?(?:t\.me|telegram\.me)/[A-Za-z0-9_+/]+|(?<![\w/])@[A-Za-z][A-Za-z0-9_]{4,31}\b", re.I)
SERVICE_LIMIT = re.compile(
    r"\s*(?:⚠\ufe0f?\s*)?(?:captcha|premium|payment|rate limit|try again later|капча|подписка|оплата|лимит|слишком много)\b",
    re.I,
)
MY_NAMES = {"my", "мой", "мои", "моё", "мое", "моя", "мой профиль", "мой аккаунт", "моя квота"}
MY_BUTTONS = MY_NAMES | {"👤" + name for name in MY_NAMES}
RUSSIAN_NAMES = {"русский", "русский язык", "russian", "російська", "ru", "rus", "рус"}
LANGUAGE_NAMES = {"english", "en", "eng", "українська", "ukrainian", "uk", "español", "spanish", "es", "deutsch", "german",
                  "français", "french", "italiano", "português", "türkçe", "polski", "فارسی", "persian", "العربية",
                  "arabic", "中文", "chinese", "हिन्दी", "bahasa indonesia", "oʻzbekcha", "қазақша"}
FLAG = re.compile("[\U0001F1E6-\U0001F1FF]{2}")
LANGUAGE_QUESTION = re.compile(r"(?i)\b(?:language|язык|мов[ауи])\b")
TERMS_BUTTON = re.compile(r"(?i)^\W*(?:i\s+)?(?:accept|agree|принять|принимаю|соглас\w*)\b")
SERVICE_COMMANDS = {"/start", "/more", "🔏privacy and terms", "❓help"}
QUOTA_COUNTER = re.compile(r"(?im)^[^\w\n]*(?:(?:daily|дневн\w+|ежедневн\w+)[ \t]+)?"
                           r"(searches|pages viewed|поиск(?:и|ов|овы[ех] запрос(?:ы|ов))?|запрос(?:ы|ов)"
                           r"|(?:просмотр(?:ы|ов|ено)|просмотренн\w+)(?: страниц\w*)?|страниц просмотрено)"
                           r"\s*:\s*(\d{1,4})\s*/\s*(\d{1,4})\s*$")
SUBSCRIPTION = re.compile(r"(?im)^[^\w\n]*(?:subscription(?: status)?|plan|(?:статус )?подписк[аи]|тариф|план)\s*:\s*([^\r\n]{1,60})$")


def my_quota(message):
    if message.out:
        return None
    fields = QUOTA_COUNTER.findall(message.raw_text or "")
    counts = {"searches" if name.casefold().startswith(("search", "поиск", "запрос")) else "pages viewed":
              (int(used), int(limit)) for name, used, limit in fields}
    if len(fields) != 2 or counts.keys() != {"searches", "pages viewed"}:
        return None
    if any(not 0 <= used <= limit or limit == 0 for used, limit in counts.values()):
        return None
    observation = {"message_id": message.id, "searches": list(counts["searches"]),
                   "pages_viewed": list(counts["pages viewed"])}
    if received := getattr(message, "date", None):
        observation["received_at"] = received.isoformat()
    if subscription := SUBSCRIPTION.search(message.raw_text or ""):
        observation["subscription"] = subscription[1].strip()
    return observation


def service_limited(message):
    return not message.out and any(SERVICE_LIMIT.match(line) for line in (message.raw_text or "").splitlines()[:2])


def pressable(message):
    if message.out or not (getattr(message, "buttons", None) or isinstance(
            getattr(message, "reply_markup", None), (ReplyInlineMarkup, ReplyKeyboardMarkup))):
        return []
    return [button for button in buttons(message)
            if isinstance(kind := button_type(button), ButtonTypeDefault)
            or isinstance(kind, InlineButtonTypeCallback) and not kind.requires_password and isinstance(kind.data, bytes)]


def language_name(text):
    return re.sub(r"[^\w\s]", "", label(text)).strip()


def russian_choice(message):
    """The Russian button of a language question, or None for any other message."""
    options = pressable(message) if message else []
    if any(is_my(button.text) for button in options):
        return None
    russian = [button for button in options if language_name(button.text) in RUSSIAN_NAMES or "🇷🇺" in button.text]
    if len(russian) != 1 or re.search(r"[✅✓✔☑]", russian[0].text):
        return None
    others = any(button is not russian[0] and (language_name(button.text) in LANGUAGE_NAMES or FLAG.search(button.text))
                 for button in options)
    return russian[0] if others or LANGUAGE_QUESTION.search(message.raw_text or "") else None


async def choose_russian(client, peer, message, button, can_continue):
    from group_discovery_telegram import GroupSearchInterrupted

    await asyncio.sleep(ACTION_DELAY)
    if not await can_continue():
        raise GroupSearchInterrupted()
    if isinstance(kind := button_type(button), InlineButtonTypeCallback):
        try:
            await client(GetBotCallbackAnswerRequest(peer=peer, msg_id=message.id, data=kind.data))
        except BotResponseTimeoutError:
            pass
    else:
        await client.send_message(peer, button.text, parse_mode=None)


def require_no_terms(message):
    # Accepting terms of use is the account owner's decision; the parser never presses these buttons.
    if message and any(TERMS_BUTTON.match(button.text) for button in pressable(message)):
        raise BotProtocolError("bot_terms_required")


def reply_keyboard_state(message):
    markup = getattr(message, "reply_markup", None)
    if message.out or not isinstance(markup, (ReplyKeyboardMarkup, ReplyKeyboardHide)):
        return None
    if isinstance(markup, ReplyKeyboardHide):
        return {"message_id": message.id, "my": None}
    options = [button.text for button in buttons(message) if isinstance(button_type(button), ButtonTypeDefault)]
    # In a translated menu My keeps its icon even when its wording is not known in advance.
    labels = [text for text in options if is_my(text)] or [
        text for text in options if label(text).startswith("👤") and re.search("[а-яё]", label(text))]
    return {"message_id": message.id, "my": labels[0] if len(labels) == 1 else None}


async def sync_reply_keyboard(client, peer, messages, cached):
    through = max(message.id for message in messages)
    boundary = cached.get("through", 0)
    batch = messages
    while batch:
        for message in batch:
            if message.id <= boundary:
                break
            if state := reply_keyboard_state(message):
                return {**state, "through": through}
        oldest = min(message.id for message in batch)
        if oldest <= boundary or len(batch) < KEYBOARD_LOOKBACK:
            break
        older = await client.get_messages(peer, limit=KEYBOARD_LOOKBACK, offset_id=oldest)
        batch = [message for message in older if message.id < oldest]
    if cached.get("message_id"):
        source = await client.get_messages(peer, ids=cached["message_id"])
        state = reply_keyboard_state(source) if source else None
        return {**(state or {"message_id": cached["message_id"], "my": None}), "through": through}
    return {"through": through, "my": None}


async def restore_reply_menu(client, peer, messages, reserve, can_continue, pending_after):
    from group_discovery_telegram import GroupSearchInterrupted

    checkpoint = pending_after
    if checkpoint is None:
        checkpoint = max(message.id for message in messages)
        if not await can_continue():
            raise GroupSearchInterrupted()
        if await reserve(checkpoint):
            try:
                await client.send_message(peer, "/start", parse_mode=None)
            except FloodWaitError:
                await reserve(checkpoint, rejected=True)
                raise
    answered = set()
    async with asyncio.timeout(REPLY_TIMEOUT):
        while await can_continue():
            messages = await client.get_messages(peer, limit=KEYBOARD_LOOKBACK)
            for message in messages:
                if message.id <= checkpoint:
                    continue
                require_no_terms(message)
                if choice := russian_choice(message):
                    if message.id not in answered:
                        answered.add(message.id)
                        await choose_russian(client, peer, message, choice, can_continue)
                    break
                if service_limited(message):
                    raise BotProtocolError("service_limit")
                if state := reply_keyboard_state(message):
                    if not state["my"]:
                        raise BotProtocolError("bot_quota_keyboard_missing")
                    return messages, {**state, "through": max(item.id for item in messages)}
            await asyncio.sleep(REPLY_POLL_INTERVAL)
    raise GroupSearchInterrupted()


async def refresh_quota(client, peer, reserve, can_continue, *, pending_after=None, keyboard_state=None,
                        save_keyboard=None, restore_menu=None, menu_pending_after=None, newer_than=0,
                        language_chosen=False):
    from group_discovery_telegram import GroupSearchInterrupted

    messages = await client.get_messages(peer, limit=KEYBOARD_LOOKBACK)
    if not messages:
        raise BotProtocolError("bot_quota_refresh_required")
    incoming = next((message for message in messages if not message.out), None)
    if incoming and not my_quota(incoming) and service_limited(incoming):
        raise BotProtocolError("service_limit")
    require_no_terms(incoming)
    if not language_chosen and (choice := russian_choice(incoming)):
        await choose_russian(client, peer, incoming, choice, can_continue)
        await asyncio.sleep(ACTION_DELAY)
        if pending_after is not None:
            await reserve(pending_after, rejected=True)
        return await refresh_quota(client, peer, reserve, can_continue, keyboard_state=keyboard_state,
                                   save_keyboard=save_keyboard, restore_menu=restore_menu,
                                   menu_pending_after=menu_pending_after, newer_than=newer_than, language_chosen=True)
    # A reply may have arrived after the caller inspected the dialog or while
    # another worker was waiting for My.
    if messages[0].id > max(newer_than, pending_after or 0) and (observation := my_quota(messages[0])):
        return observation
    checkpoint = pending_after
    if checkpoint is None:
        keyboard = await sync_reply_keyboard(client, peer, messages, keyboard_state or {})
        label = keyboard.get("my")
        inline = [button for button in buttons(incoming) if is_my(button.text)
                  and isinstance(kind := button_type(button), InlineButtonTypeCallback)
                  and not kind.requires_password and isinstance(kind.data, bytes)
                  ] if incoming and not label and isinstance(getattr(incoming, "reply_markup", None), ReplyInlineMarkup) else []
        if save_keyboard:
            await save_keyboard(keyboard)
        if restore_menu and (menu_pending_after is not None or not label and len(inline) != 1):
            try:
                messages, keyboard = await restore_reply_menu(client, peer, messages, restore_menu, can_continue,
                                                               menu_pending_after)
            except TimeoutError as error:
                raise BotProtocolError("bot_quota_keyboard_missing") from error
            label, inline = keyboard["my"], []
            if save_keyboard:
                await save_keyboard(keyboard)
        if label or len(inline) == 1:
            if not await can_continue():
                raise GroupSearchInterrupted()
            checkpoint = max(message.id for message in messages)
            if await reserve(checkpoint):
                try:
                    if label:
                        await client.send_message(peer, label, parse_mode=None)
                    else:
                        await client(GetBotCallbackAnswerRequest(peer=peer, msg_id=incoming.id,
                                                                 data=button_type(inline[0]).data))
                except BotResponseTimeoutError:
                    pass
                except FloodWaitError:
                    # The reserved command has an explicit rejection and did not execute.
                    await reserve(checkpoint, rejected=True)
                    raise
    if checkpoint is None:
        raise BotProtocolError("bot_quota_keyboard_missing")
    unrecognized = language_asked = False
    try:
        async with asyncio.timeout(REPLY_TIMEOUT):
            while True:
                if not await can_continue():
                    raise GroupSearchInterrupted()
                latest = await client.get_messages(peer, limit=10)
                for message in latest:
                    if message.id <= checkpoint:
                        continue
                    if observation := my_quota(message):
                        return observation
                    if (message.out and not is_service_command(message.raw_text or "")) or (
                            not message.out and page_numbers(message)[0]):
                        raise BotProtocolError("bot_quota_refresh_required")
                    if service_limited(message):
                        raise BotProtocolError("service_limit")
                    require_no_terms(message)
                    unrecognized = unrecognized or not message.out
                    if not language_chosen and russian_choice(message):
                        language_asked = True
                        break
                if language_asked:
                    break
                await asyncio.sleep(REPLY_POLL_INTERVAL)
    except TimeoutError:
        pass
    if language_asked:
        # The bot asked for a language instead of answering My: answer it, then ask My once more.
        return await refresh_quota(client, peer, reserve, can_continue, pending_after=checkpoint,
                                   keyboard_state=keyboard_state, save_keyboard=save_keyboard,
                                   restore_menu=restore_menu, newer_than=newer_than)
    raise BotProtocolError("bot_reply_unrecognized" if unrecognized else "bot_quota_refresh_required")


def buttons(message):
    markup = getattr(message, "reply_markup", None)
    if isinstance(markup, (ReplyInlineMarkup, ReplyKeyboardMarkup)):
        return [button for row in markup.rows for button in row.buttons]
    return [button for row in (message.buttons or []) for button in row]


def button_type(button):
    return getattr(button, "button", button).type


def button_icon(button):
    return getattr(getattr(getattr(button, "button", button), "style", None), "icon", None)


async def emoji_labels(client, message):
    ids = sorted({icon for button in buttons(message) if (icon := button_icon(button))})
    if not ids:
        return {}
    documents = await client(GetCustomEmojiDocumentsRequest(document_id=ids))
    return {document.id: attribute.alt for document in documents
            for attribute in getattr(document, "attributes", ()) if isinstance(attribute, DocumentAttributeCustomEmoji)}


class BotProtocolError(ValueError):
    pass


async def prepare_dialog(client, peer, state, save, can_continue, *, permitted, authorize_action=None):
    async def has_search_prompt(messages):
        for message in messages:
            if not message.out and isinstance(getattr(message, "reply_markup", None), ReplyKeyboardMarkup):
                if (reply_keyboard_state(message) or {}).get("my"):
                    return True
            if not message.out and (groups_applied(message) or re.search(
                    r"(?i)\b(?:enter (?:a |your )?query|введіть запит|введите запрос)\b", message.raw_text or "")
                    or navigation_button(message, GROUP_BUTTONS, await emoji_labels(client, message))):
                return True
        return False

    messages = await client.get_messages(peer, limit=KEYBOARD_LOOKBACK)
    latest = next((message for message in messages if not message.out), None)
    if latest and not my_quota(latest) and service_limited(latest):
        raise BotProtocolError("service_limit")
    require_no_terms(latest)
    choice = russian_choice(latest)
    # A deleted chat has no menu any more, so a saved "ready" mark needs a new Start.
    if state.get("ready") and not choice and (messages or not permitted):
        return
    if choice:
        if not permitted:
            raise BotProtocolError("bot_initialization_permission_required")
        await choose_russian(client, peer, latest, choice, can_continue)
        await asyncio.sleep(ACTION_DELAY)
        messages = await client.get_messages(peer, limit=KEYBOARD_LOOKBACK)
    if await has_search_prompt(messages):
        await save({"ready": True})
        return
    if state.get("start_reserved"):
        raise BotProtocolError("bot_start_unconfirmed")
    if messages and not permitted:
        raise BotProtocolError("bot_manual_action")
    if not permitted:
        raise BotProtocolError("bot_initialization_permission_required")
    if authorize_action:
        await authorize_action(client, peer, "start")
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
    attempts, answered = 3, False
    while attempts:
        attempts -= 1
        await asyncio.sleep(ACTION_DELAY)
        if not await can_continue():
            raise GroupSearchInterrupted()
        messages = await client.get_messages(peer, limit=10)
        latest = next((message for message in messages if not message.out), None)
        require_no_terms(latest)
        if not answered and (choice := russian_choice(latest)):
            answered, attempts = True, 3
            await choose_russian(client, peer, latest, choice, can_continue)
            continue
        if await has_search_prompt(messages):
            await save({"ready": True})
            return
    raise BotProtocolError("bot_start_pending")


def label(value):
    value = unicodedata.normalize("NFKC", value)
    return "".join(char for char in value if unicodedata.category(char) != "Cf"
                   and not 0xFE00 <= ord(char) <= 0xFE0F and not 0xE0100 <= ord(char) <= 0xE01EF).strip().casefold()


def is_my(text):
    normalized = label(text)
    if normalized.startswith("👤"):
        normalized = "👤" + normalized[1:].lstrip()
    return normalized in MY_BUTTONS


def is_service_command(text):
    return (is_my(text) or label(text) in SERVICE_COMMANDS or label(text).startswith("👤"))


def callback_matches(message, labels, icons=None):
    icons = icons or {}
    return [button for button in buttons(message) if isinstance(kind := button_type(button), InlineButtonTypeCallback)
            and not kind.requires_password and isinstance(kind.data, bytes)
            and (label(button.text) in labels or label(icons.get(button_icon(button), "")) in labels)]


def callback(message, labels, icons=None):
    matches = callback_matches(message, labels, icons)
    return matches[0] if len(matches) == 1 else None


def navigation_matches(message, labels, icons=None):
    if isinstance(getattr(message, "reply_markup", None), ReplyKeyboardMarkup):
        return [button for button in buttons(message) if isinstance(button_type(button), ButtonTypeDefault)
                and label(button.text) in labels]
    return callback_matches(message, labels, icons)


def navigation_button(message, labels, icons=None):
    matches = navigation_matches(message, labels, icons)
    return matches[0] if len(matches) == 1 else None


def signature(message, *, include_icons=True):
    def fields(button):
        kind = button_type(button)
        values = (button.text, getattr(kind, "data", None), getattr(kind, "url", None))
        return (*values, icon) if include_icons and (icon := button_icon(button)) else values

    raw = repr((message.raw_text, [fields(button) for button in buttons(message)]))
    return hashlib.sha256(raw.encode()).hexdigest()


def extract(message, *, marked_only=False):
    found = {}
    rejected = set()

    def add(link, title):
        normalized = label(title)
        if normalized.startswith("[ad]") or (marked_only and not normalized.startswith("👥")):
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
        if isinstance(kind := button_type(button), InlineButtonTypeUrl):
            add(kind.url, button.text)
    raw = add_surrogate(message.raw_text or "")
    for entity, _ in message.get_entities_text(MessageEntityTextUrl):
        start = raw.rfind("\n", 0, entity.offset) + 1
        end = raw.find("\n", entity.offset + entity.length)
        line = del_surrogate(raw[start:end if end != -1 else len(raw)])
        add(entity.url, line)
    return [result for name, result in found.items() if name not in rejected]


def groups_applied(message, icons=None):
    heading = (message.raw_text or "").splitlines()[:3]
    icons = icons or {}
    if page_numbers(message)[0] and callback(message, {"all"}, icons):
        marked = {item["url"] for item in extract(message, marked_only=True)}
        if marked and marked == {item["url"] for item in extract(message)}:
            return True
    return any(not re.search(r"\b(?:channels?|канал[ыи]?)\b", line, re.I)
               and re.match(rf"^(?:👥\s*|(?:filter|фильтр|фільтр)\s*:\s*)?{GROUP_WORD}\b", label(line))
               for line in heading) or any(
        re.search(r"[✅✓✔☑]", button.text)
        and (label(re.sub(r"[✅✓✔☑]", "", button.text)) in GROUP_BUTTONS
             or label(icons.get(button_icon(button), "")) in GROUP_BUTTONS) for button in buttons(message)
    )


def page_numbers(message):
    pages = {(int(current), int(total))
             for text in [message.raw_text or "", *(button.text for button in buttons(message))]
             for current, total in PAGE.findall(label(text)) if 1 <= int(current) <= int(total)}
    return next(iter(pages)) if len(pages) == 1 else (None, None)


@asynccontextmanager
async def connected_client(phone):
    # The account's pooled parser connection: a fresh one per bot step cost three Telegram
    # bookkeeping requests and dropped the connection candidate verification was using.
    factory = lambda: TelegramClient(  # noqa: E731
        str(get_session_path(phone)), TELEGRAM_API_ID, TELEGRAM_API_HASH,
        receive_updates=False, flood_sleep_threshold=0, request_retries=0,
    )
    async with pooled_parser_client(phone, factory) as client:
        yield client


@guarded_telegram_read
async def check_quota(phone, prepare, request):
    """Opens the bot dialog, starts it when needed and asks My. Never sends a search phrase."""
    async with connected_client(phone) as client:
        if not await client.is_user_authorized():
            raise DialogSyncError("unauthorized")
        peer = await client.get_input_entity(BOT)
        await prepare(client, peer)
        return await request(client, peer)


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
async def search_page(phone, keyword, cursor, reserve, can_continue, *, prepare=None, authorize_action=None, observe_quota=None):
    from group_discovery_telegram import GroupSearchInterrupted

    pending = cursor.get("pending")
    if cursor.get("inflight") and not resumable(cursor):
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
            await asyncio.sleep(ACTION_DELAY)
            if not await can_continue():
                raise GroupSearchInterrupted
            previous = None
            if action != "query":
                previous = await client.get_messages(peer, ids=cursor["message"])
                later = await client.get_messages(peer, limit=51, min_id=cursor["message"])
                edited = previous and cursor["signature"] not in (signature(previous), signature(previous, include_icons=False))
                same_page_chain = (action == "next" and edited and cursor.get("total_pages")
                                   and page_numbers(previous) == (cursor.get("page", pages) + 1, cursor["total_pages"]))
                if len(later) >= 51 or (not same_page_chain and any(
                        message.out and not is_service_command(message.raw_text or "") for message in later)):
                    raise BotProtocolError("ambiguous_reply")
                if edited or any(not message.out and page_numbers(message)[0] for message in later):
                    baseline = signature(previous) if previous and not edited else cursor["signature"]
                    pending = {"action": action, "threshold": cursor["message"], "signature": baseline}
                    await reserve({**cursor, "inflight": True, "pending": pending})
                elif not previous:
                    raise BotProtocolError("message_changed")
        if not pending:
            if previous:
                button = navigation_button(previous, GROUP_BUTTONS if action == "filter" else NEXT_PAGE,
                                           await emoji_labels(client, previous))
                if button is None:
                    raise BotProtocolError("group_filter_missing" if action == "filter" else "pagination_changed")
            pending = {"action": action}
            if previous and isinstance(button_type(button), ButtonTypeDefault):
                latest = await client.get_messages(peer, limit=1)
                pending.update(after=max((message.id for message in latest), default=0), reply_text=button.text)
            elif previous:
                pending["threshold"] = previous.id
                pending["signature"] = signature(previous)
            else:
                latest = await client.get_messages(peer, limit=1)
                pending["after"] = max((message.id for message in latest), default=0)
            if authorize_action:
                operation = "query" if action == "query" else f"inline_{action}" if "signature" in pending else None
                await authorize_action(client, peer, action, quota_operation=operation)
            if not await can_continue():
                raise GroupSearchInterrupted
            await reserve({**cursor, "inflight": True, "pending": pending})
            try:
                if previous and "reply_text" not in pending:
                    try:
                        await client(GetBotCallbackAnswerRequest(peer=peer, msg_id=previous.id,
                                                                 data=button_type(button).data))
                    except BotResponseTimeoutError:
                        # The callback may have executed. Reconcile history against the reservation.
                        pass
                else:
                    sent = await client.send_message(peer, pending.get("reply_text", keyword), parse_mode=None)
                    pending = {**pending, "threshold": sent.id}
                    await reserve({**cursor, "inflight": True, "pending": pending})
            except FloodWaitError:
                await reserve(cursor)
                raise
        action = pending["action"]
        threshold = pending.get("threshold")
        lower_bound = threshold - 1 if threshold else pending["after"]
        previous_diagnostic = cursor.get("response")
        async with asyncio.timeout(REPLY_TIMEOUT) as reply_timeout:
            while True:
                if not await can_continue():
                    raise GroupSearchInterrupted
                window = sorted((message for message in await client.get_messages(peer, limit=51, min_id=lower_bound)
                                 if message.id > lower_bound), key=lambda message: message.id)
                outgoing = [message for message in window if message.out
                            and not is_service_command(message.raw_text or "")]
                if threshold is None and len(outgoing) == 1 and outgoing[0].raw_text == pending.get("reply_text", keyword):
                    threshold = outgoing[0].id
                    pending = {**pending, "threshold": threshold}
                    await reserve({**cursor, "inflight": True, "pending": pending})
                if len(window) >= 51 or any(message.id != threshold for message in outgoing):
                    same_edit = next((message for message in window if message.id == threshold and not message.out
                                      and action == "next" and cursor.get("total_pages")
                                      and page_numbers(message) == (cursor.get("page", pages) + 1, cursor["total_pages"])
                                      and signature(message) != pending.get("signature")), None)
                    if same_edit and len(window) < 51:
                        window = [same_edit]
                    else:
                        await reserve({**cursor, "inflight": True, "pending": pending,
                                       "response": {"messages": len(window), "outgoing": len(outgoing)}})
                        raise BotProtocolError("ambiguous_reply")
                candidates = []
                group_chain = []
                response = None
                error = None
                for incoming in window:
                    if not threshold or incoming.out or incoming.id < threshold:
                        continue
                    quota = my_quota(incoming)
                    if quota:
                        if observe_quota:
                            await observe_quota(quota)
                        continue
                    digest = signature(incoming)
                    if incoming.id == threshold and (action == "query" or
                            digest == (pending.get("signature") or cursor.get("signature")) or
                            (not pending.get("signature") and signature(incoming, include_icons=False) == cursor.get("signature"))):
                        continue
                    text = (incoming.raw_text or "").casefold()
                    if any(SERVICE_LIMIT.match(line) for line in text.splitlines()[:2]):
                        if not group_chain or candidates:
                            raise BotProtocolError("service_limit")
                        group_chain[-1][1].update(blocked=True, done=False, error="service_limit")
                        break
                    icons = await emoji_labels(client, incoming)
                    group_buttons = navigation_matches(incoming, GROUP_BUTTONS, icons)
                    current, reported_total = page_numbers(incoming)
                    confirmed = groups_applied(incoming, icons)
                    if not (current or group_buttons or confirmed or EMPTY_RESULTS.search(text)
                            or action == "filter" and incoming.id == threshold):
                        continue
                    response = {"id": incoming.id, "buttons": len(buttons(incoming)),
                                "group_buttons": len(group_buttons),
                                "channel_buttons": len(navigation_matches(incoming, CHANNEL_BUTTONS, icons)),
                                "page": current, "edited": incoming.id == threshold}
                    if action == "query" and not confirmed:
                        error = None
                        if len(group_buttons) == 1:
                            candidates.append(([], {"phase": "filter", "pages": 0, "message": incoming.id, "signature": digest}))
                        elif EMPTY_RESULTS.search(text) and not extract(incoming):
                            candidates.append(([], {"pages": 0, "total_pages": 0, "done": True,
                                                    "message": incoming.id, "signature": digest}))
                        else:
                            error = "group_filter_missing"
                        continue
                    empty = bool((action == "filter" and EMPTY_RESULTS.search(text)
                                  or re.search(r"(?im)^\s*no groups found\b", text)) and not extract(incoming))
                    if empty:
                        candidates.append(([], {"pages": pages, "total_pages": pages, "done": True,
                                                "message": incoming.id, "signature": digest}))
                        continue
                    links = extract(incoming, marked_only=not confirmed)
                    only_marked = current and links and {link["url"] for link in links} == {
                        link["url"] for link in extract(incoming)}
                    if not (confirmed or only_marked):
                        error = "group_filter_unconfirmed"
                        continue
                    prior = group_chain[-1][1] if group_chain else cursor
                    expected = prior.get("page", pages) + 1
                    if (current and current != expected) or digest in seen or (
                        group_chain and (not current or reported_total != prior.get("total_pages"))
                    ):
                        raise BotProtocolError("ambiguous_reply")
                    error = None
                    total = reported_total or prior.get("total_pages")
                    more = (not reported_total or current < reported_total) and navigation_button(
                        incoming, NEXT_PAGE, icons) is not None
                    blocked = not more and bool(total and (current or pages + 1) < total)
                    page_count = pages + len(group_chain) + 1
                    group_chain.append((links, {"phase": "groups", "pages": page_count, "page": current or expected,
                                              "message": incoming.id, "signature": digest, "total_pages": total,
                                              "seen": [*prior.get("seen", seen), digest], "done": not more and not blocked,
                                              **({"blocked": True, "error": "pagination_missing"} if blocked else {})}))
                if group_chain and not candidates and error is None:
                    recovered = {link["url"]: link for page_links, _ in group_chain for link in page_links}
                    return list(recovered.values()), group_chain[-1][1]
                if len(candidates) == 1 and not group_chain and error is None:
                    return candidates[0]
                if response:
                    diagnostic = {**response, "candidates": len(candidates)}
                    if diagnostic != previous_diagnostic:
                        await reserve({**cursor, "inflight": True, "pending": pending, "response": diagnostic})
                        previous_diagnostic = diagnostic
                    if (not candidates and not group_chain
                            and (action == "query" and error == "group_filter_missing"
                                 or action == "filter" and error == "group_filter_unconfirmed")
                            and reply_timeout.when() - asyncio.get_running_loop().time() > REPLY_POLL_INTERVAL):
                        await asyncio.sleep(REPLY_POLL_INTERVAL)
                        continue
                    raise BotProtocolError("ambiguous_reply" if candidates else error)
                await asyncio.sleep(REPLY_POLL_INTERVAL)


def resumable(cursor):
    pending = cursor.get("pending") or {}
    return bool(pending.get("threshold") or (
        "after" in pending and (pending.get("action") == "query" or pending.get("reply_text"))
    ))
