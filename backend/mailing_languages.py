"""Локальне визначення мови для чат-розсилок."""

import re
from collections import Counter
from typing import Literal

from sqlalchemy import case, func, or_, select

from mailing_models import MailingGroupLanguage
from parser_models import ParserMessage, ParserRunMessage
from parser_service import allowed_source
from vacancy_api import utc_now


GroupLanguage = Literal["uk", "ru", "pl", "mixed", "other", "unknown"]
PublicationLanguage = Literal["uk", "ru", "pl", "mixed", "other", "unknown", "universal"]
MaterialLanguage = Literal["auto", "uk", "ru", "pl", "mixed", "other", "unknown", "universal"]
MixedLanguage = Literal["uk", "ru", "pl", "other"]

WORDS = {
    "uk": set("українська робота роботу вакансія шукаємо працівників робочий пропонуємо шукаю праця якщо тільки потрібно будь ласка доброго сьогодні завтра також цього новий безкоштовно зателефонуйте працюємо влаштування працевлаштування дуже всім щодня графік".split()),
    "ru": set("русский работа работу вакансия ищем работника сотрудников рабочий предлагаем ищу если только нужно пожалуйста доброго сегодня завтра также этого новый бесплатно позвоните работаем трудоустройство очень всем ежедневно график зарплата приглашаем требуется".split()),
    "pl": set("polska polski praca pracy pracę pracowników szukamy szukam poszukujemy zatrudnimy oferujemy wymagania wynagrodzenie dzisiaj jutro proszę dzień dobry dla oraz jesteśmy można zapraszamy kontakt bezpłatnie".split()),
}
MARKERS = {"uk": set("іїєґ"), "ru": set("ыэъё"), "pl": set("ąćęłńóśźż")}
COMMON = {"uk": {"і", "та", "це", "від", "до", "що", "ми"},
          "ru": {"и", "это", "от", "что", "мы", "для"},
          "pl": {"i", "jest", "się", "oraz", "dla", "nie"}}
OTHER_WORDS = set("the and are you for with work job hiring looking hello merci bonjour travail und arbeit danke".split())


def detect_language(text):
    text = re.sub(r"https?://\S+|@[\w]+", " ", text.casefold())
    words = re.findall(r"[^\W\d_]+", text)
    if not words:
        return "unknown"
    scores = {}
    for language, vocabulary in WORDS.items():
        scores[language] = sum(
            3 if word in vocabulary else 2 if MARKERS[language].intersection(word) else int(word in COMMON[language])
            for word in words
        )
    primary, secondary, _ = sorted(scores, key=scores.get, reverse=True)
    if scores[primary] >= 3:
        if scores[secondary] >= 3 and scores[secondary] >= scores[primary] * .6:
            return "mixed"
        return primary
    letters = "".join(words)
    if len(letters) >= 8 and (sum(word in OTHER_WORDS for word in words) >= 2
                             or any(ord(char) > 0x370 and not 0x400 <= ord(char) <= 0x52F for char in letters)):
        return "other"
    return "unknown"


def material_language(choice, text, media_id=None):
    if choice != "auto":
        return choice
    if media_id and not text.strip():
        return "universal"
    return detect_language(text)


def group_language_expression():
    # Результат парсера діє, поки є дозвіл на читання; результат з історії погодженої групи — завжди.
    return func.coalesce(
        MailingGroupLanguage.manual,
        case((or_(allowed_source(MailingGroupLanguage.chat_id), MailingGroupLanguage.method == "telegram_history"),
              MailingGroupLanguage.detected)),
        "unknown",
    )


def vote_language(texts):
    """Мова групи за повідомленнями: (мова, кількість повідомлень із визначеною мовою)."""
    votes = Counter(detect_language(text) for text in texts)
    votes.pop("unknown", None)
    samples = votes.total()
    if samples < 2:
        return "unknown", samples
    language, count = votes.most_common(1)[0]
    return (language if count / samples >= .75 else "mixed"), samples


async def analyze_group(db, chat_id):
    live_result = select(ParserRunMessage.run_id).where(
        ParserRunMessage.record_id == ParserMessage.id,
        ParserRunMessage.expires_at > utc_now(),
    ).exists()
    texts = await db.scalars(select(func.substr(ParserMessage.content, 1, 1500)).where(
        ParserMessage.chat_id == chat_id, allowed_source(ParserMessage.chat_id), live_result,
    ).order_by(ParserMessage.published_at.desc(), ParserMessage.id.desc()).limit(100))
    return vote_language(texts)
