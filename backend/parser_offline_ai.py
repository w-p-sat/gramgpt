from functools import partial

from ai_service import JobRequestClassification
from classification_queue import ClassificationQueue
from classification_service import classify_and_store

FIXTURE_CHAT_ID = -1


def make_parser_fixture_queue(sessions, fake_classifier):
    """Exercise the shared AI queue against synthetic text and memory-only SQLite."""
    url = sessions.kw["bind"].url
    if url.drivername != "sqlite+aiosqlite" or url.database != ":memory:" or not callable(fake_classifier):
        raise ValueError("Parsers AI fixtures require in-memory SQLite and an explicit substitute")

    def classify(text, **options):
        result = fake_classifier(text, **options)
        return JobRequestClassification.model_validate(result, from_attributes=True)

    return ClassificationQueue(
        (FIXTURE_CHAT_ID,), sessions=sessions, concurrency=1, poll_interval=0.01,
        classify=partial(classify_and_store, operation=classify),
    )
