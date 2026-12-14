"""Тематичні гілки (Forum Topics) форумних груп для чат-розсилок.

Гілка для вакансій лише пропонується за назвою та правилами групи; публікація можлива тільки в гілку,
яку підтвердив оператор. Розділи знайомств, авто, продажу, техніки, «Spam», флуду тощо не пропонуються
й не можуть бути підтверджені. Неоднозначний вибір, закрита чи відсутня гілка — група лишається в резерві.
"""

import re
from dataclasses import dataclass

from sqlalchemy import delete, select, update
from sqlalchemy.dialects.sqlite import insert

from mailing_models import MailingGroupTopic
from models import RecruitingSourcePolicy, TelegramChat, TelegramChatTopic

GENERAL_TOPIC = 1  # «General»: публікація без адресації гілки
FORUM_REASONS = ("forum_topics_unknown", "forum_topic_missing", "forum_topic_ambiguous", "forum_topic_closed",
                 "forum_topic_unconfirmed")

_JOB = re.compile(
    r"робот|ваканс|працевлашт|підробіт|работ|подработ|трудоустр|praca|pracy|prac[eę]\b|oferty|zatrudn|zarobek"
    r"|\bjobs?\b|vacanc|hiring|employ|career|recruit|\bwork\b|trabajo|empleo|arbeit|stellen|lavoro|emploi"
    r"|i[şs] ilan|\bi[şs]\b|وظائف|وظيفة|عمل|lowongan|kerja|робота",
    re.IGNORECASE)
_EXCLUDED = re.compile(
    r"знайом|знаком|dating|randk|flirt|авто(?!бус)|\bauto|\bcars?\b|машин|samoch|мото|продаж|продам|продаю|куплю"
    r"|купівл|покупк|барахол|\bsale|\bsell|sprzeda|kupi[eę]|sklep|техн|tech|electron|електрон|телефон|spam|спам"
    r"|флуд|flood|off-?top|оф+топ|мем|meme|18\+|nsfw|казино|casino|crypto|крипт",
    re.IGNORECASE)


@dataclass(frozen=True)
class Topic:
    id: int
    title: str
    closed: bool = False
    hidden: bool = False


def topic_kind(title):
    """job — гілка для вакансій чи пошуку роботи; excluded — тематично невідповідна; other — решта."""
    if _EXCLUDED.search(title or ""):
        return "excluded"
    return "job" if _JOB.search(title or "") else "other"


def _mentioned(topics, rules):
    """Гілки, які правила групи прямо називають у реченні про вакансії чи роботу."""
    found = set()
    for sentence in re.split(r"[.!?\n]+", rules or ""):
        lowered = sentence.casefold()
        for topic in topics:
            title = topic.title.casefold()
            # Слово про роботу має бути в реченні окремо від самої назви гілки.
            if len(title) >= 3 and title in lowered and _JOB.search(lowered.replace(title, " ")):
                found.add(topic.id)
    return found


def suggest_topic(topics, rules=None):
    """(id гілки або None, причина резерву або None) для автоматичної пропозиції."""
    visible = [topic for topic in topics if not topic.hidden]
    allowed = [topic for topic in visible if topic_kind(topic.title) != "excluded"]
    jobs = [topic for topic in allowed if topic_kind(topic.title) == "job"]
    # Закрита гілка не приймає публікацій: за наявності відкритої гілки вакансій вона не створює неоднозначності.
    jobs = [topic for topic in jobs if not topic.closed] or jobs
    named = _mentioned(allowed, rules)
    candidates = jobs
    if len(jobs) > 1:
        narrowed = [topic for topic in jobs if topic.id in named]
        candidates = narrowed if len(narrowed) == 1 else jobs
    elif not jobs:
        candidates = [topic for topic in allowed if topic.id in named]
    if not candidates:
        return None, "forum_topic_missing"
    if len(candidates) > 1:
        return None, "forum_topic_ambiguous"
    topic = candidates[0]
    return topic.id, "forum_topic_closed" if topic.closed else None


def forum_reason(forum, topics, confirmed, rules=None):
    """Причина резерву форумної групи або None, якщо публікація в підтверджену гілку можлива."""
    if not forum:
        return None
    if not topics:
        return "forum_topics_unknown"
    if confirmed is not None:
        topic = next((item for item in topics if item.id == confirmed), None)
        if topic is None or topic.hidden:
            return "forum_topic_missing"
        return "forum_topic_closed" if topic.closed else None
    _, reason = suggest_topic(topics, rules)
    return reason or "forum_topic_unconfirmed"


async def load_topics(db, chat_ids):
    result = {}
    for row in await db.scalars(select(TelegramChatTopic).where(TelegramChatTopic.chat_id.in_(list(chat_ids)))
                                .order_by(TelegramChatTopic.chat_id, TelegramChatTopic.topic_id)):
        result.setdefault(row.chat_id, []).append(Topic(row.topic_id, row.title, row.closed, row.hidden))
    return result


async def forum_reasons(db, chat_ids):
    """chat_id -> причина резерву для форумних груп (лише ті, що потребують уваги)."""
    chat_ids = list(chat_ids)
    if not chat_ids:
        return {}
    rows = (await db.execute(select(TelegramChat.telegram_chat_id, TelegramChat.forum, RecruitingSourcePolicy.rules,
                                    MailingGroupTopic.topic_id).outerjoin(
        RecruitingSourcePolicy, RecruitingSourcePolicy.telegram_chat_id == TelegramChat.telegram_chat_id,
    ).outerjoin(MailingGroupTopic, MailingGroupTopic.chat_id == TelegramChat.telegram_chat_id).where(
        TelegramChat.telegram_chat_id.in_(chat_ids), TelegramChat.forum.is_(True)))).all()
    if not rows:
        return {}
    topics = await load_topics(db, [row[0] for row in rows])
    result = {}
    for chat_id, _, rules, confirmed in rows:
        if reason := forum_reason(True, topics.get(chat_id, []), confirmed, rules):
            result[chat_id] = reason
    return result


async def store_topics(db, chat_id, forum, topics, now):
    """Записує ознаку форуму й актуальний перелік гілок. Гілки, яких більше немає, видаляються."""
    await db.execute(update(TelegramChat).where(TelegramChat.telegram_chat_id == chat_id).values(forum=forum))
    if topics is None:
        return
    ids = [topic.id for topic in topics]
    await db.execute(delete(TelegramChatTopic).where(
        TelegramChatTopic.chat_id == chat_id, TelegramChatTopic.topic_id.not_in(ids)))
    for topic in topics:
        statement = insert(TelegramChatTopic).values(chat_id=chat_id, topic_id=topic.id, title=topic.title[:128],
                                                     closed=topic.closed, hidden=topic.hidden, observed_at=now)
        await db.execute(statement.on_conflict_do_update(
            index_elements=[TelegramChatTopic.chat_id, TelegramChatTopic.topic_id],
            set_={"title": topic.title[:128], "closed": topic.closed, "hidden": topic.hidden, "observed_at": now}))


async def read_forum_topics(client, entity, limit=100):
    """Перелік гілок форумної групи (одне читання Telegram). None — група не форумна."""
    from telethon.tl.functions.messages import GetForumTopicsRequest
    from telethon.tl.types import ForumTopic
    if not getattr(entity, "forum", False):
        return None
    result = await client(GetForumTopicsRequest(peer=entity, offset_date=None, offset_id=0, offset_topic=0,
                                                limit=limit))
    return tuple(Topic(item.id, item.title, bool(item.closed), bool(item.hidden))
                 for item in result.topics if isinstance(item, ForumTopic))


TOPIC_FAILURES = ("forum_topic_required", "forum_topic_missing", "forum_topic_closed")


async def confirmed_topic(db, chat_id):
    return await db.scalar(select(MailingGroupTopic.topic_id).where(MailingGroupTopic.chat_id == chat_id))


async def note_topic_failure(db, chat_id, topic_id, reason, now):
    """Відмова гілки під час публікації: група далі лишається в резерві до повторної перевірки оператором."""
    if reason == "forum_topic_required":
        await db.execute(update(TelegramChat).where(TelegramChat.telegram_chat_id == chat_id).values(forum=True))
    elif topic_id is not None and reason == "forum_topic_closed":
        await db.execute(update(TelegramChatTopic).where(
            TelegramChatTopic.chat_id == chat_id, TelegramChatTopic.topic_id == topic_id,
        ).values(closed=True, observed_at=now))
    elif topic_id is not None and reason == "forum_topic_missing":
        await db.execute(delete(TelegramChatTopic).where(
            TelegramChatTopic.chat_id == chat_id, TelegramChatTopic.topic_id == topic_id))
