"""Форумні групи: вибір гілки для вакансій, читання гілок і адресація публікації (лише підмінний клієнт)."""
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from telethon import errors
from telethon.tl.functions.messages import GetForumTopicsByIDRequest, GetForumTopicsRequest
from telethon.tl.types import Channel, ChatPhotoEmpty, ForumTopic, ForumTopicDeleted, PeerUser

import mailing_topics
from mailing_groups import telegram_failure
from mailing_preparation import describe_entity
from mailing_topics import Topic, forum_reason, suggest_topic, topic_kind
from telegram_service import PublicationNotSent, publish_recruiting_announcement

TARGET = -1000000000042


def channel(forum=True):
    return Channel(id=42, title="Synthetic forum", photo=ChatPhotoEmpty(), date=None, megagroup=True, forum=forum)


def forum_topic(topic_id, title, closed=False):
    return ForumTopic(id=topic_id, date=None, peer=PeerUser(1), title=title, icon_color=0, top_message=1,
                      read_inbox_max_id=0, read_outbox_max_id=0, unread_count=0, unread_mentions_count=0,
                      unread_reactions_count=0, unread_poll_votes_count=0, from_id=PeerUser(1),
                      notify_settings=None, closed=closed)


class FakeClient:
    def __init__(self, entity, topics):
        self.entity, self.topics, self.requests = entity, topics, []
        self.connect, self.disconnect = AsyncMock(), AsyncMock()
        self.is_user_authorized = AsyncMock(return_value=True)
        self.get_entity = AsyncMock(return_value=entity)
        self.send_message = AsyncMock(return_value=SimpleNamespace(id=31))
        self.send_file = AsyncMock(return_value=SimpleNamespace(id=32, message="Synthetic"))
        self.upload_file = AsyncMock()

    async def __call__(self, request):
        self.requests.append(request)
        if isinstance(request, GetForumTopicsByIDRequest):
            return SimpleNamespace(topics=[item for item in self.topics if item.id in request.topics])
        if isinstance(request, GetForumTopicsRequest):
            return SimpleNamespace(topics=self.topics)
        raise AssertionError(f"Unexpected Telegram request {type(request).__name__}")


class TopicSelectionTests(unittest.TestCase):
    def test_job_topics_in_several_languages_are_recognised(self):
        for title in ("Робота", "Вакансії", "Работа", "Praca", "Job offers", "Hiring", "Lowongan kerja", "وظائف"):
            self.assertEqual(topic_kind(title), "job", title)

    def test_off_topic_and_spam_sections_are_never_suggested(self):
        for title in ("Знайомства", "Знакомства", "Продаж авто", "Техніка", "Spam", "Флуд", "Offtop", "Куплю/продам"):
            self.assertEqual(topic_kind(title), "excluded", title)
        topics = [Topic(1, "General"), Topic(2, "Spam"), Topic(3, "Знайомства"), Topic(4, "Авто")]
        self.assertEqual(suggest_topic(topics), (None, "forum_topic_missing"))

    def test_single_job_topic_is_suggested_but_not_confirmed(self):
        topics = [Topic(1, "General"), Topic(5, "Вакансії"), Topic(9, "Spam")]
        self.assertEqual(suggest_topic(topics), (5, None))
        self.assertEqual(forum_reason(True, topics, None), "forum_topic_unconfirmed")
        self.assertIsNone(forum_reason(True, topics, 5))
        self.assertIsNone(forum_reason(False, [], None))

    def test_ambiguity_is_resolved_only_by_group_rules(self):
        topics = [Topic(3, "Робота"), Topic(4, "Job offers")]
        self.assertEqual(suggest_topic(topics), (None, "forum_topic_ambiguous"))
        rules = "Вакансії публікуйте лише в гілці Job offers. Реклама в інших гілках заборонена."
        self.assertEqual(suggest_topic(topics, rules), (4, None))
        # Правила, що називають гілку не в контексті роботи, не розв'язують неоднозначності.
        self.assertEqual(suggest_topic(topics, "Гілка Job offers модерується щодня"), (None, "forum_topic_ambiguous"))

    def test_closed_missing_and_hidden_topics_keep_group_in_reserve(self):
        self.assertEqual(suggest_topic([Topic(5, "Praca", closed=True)]), (5, "forum_topic_closed"))
        self.assertEqual(suggest_topic([Topic(5, "Praca"), Topic(6, "Робота", closed=True)]), (5, None))
        self.assertEqual(suggest_topic([Topic(5, "Praca", closed=True), Topic(6, "Робота", closed=True)]),
                         (None, "forum_topic_ambiguous"))
        self.assertEqual(forum_reason(True, [Topic(5, "Praca", closed=True)], 5), "forum_topic_closed")
        self.assertEqual(forum_reason(True, [Topic(5, "Praca", hidden=True)], 5), "forum_topic_missing")
        self.assertEqual(forum_reason(True, [Topic(6, "Praca")], 5), "forum_topic_missing")
        self.assertEqual(forum_reason(True, [], None), "forum_topics_unknown")

    def test_topic_errors_do_not_reject_group(self):
        self.assertEqual(telegram_failure(errors.TopicDeletedError(request=None)), ("forum_topic_missing", "topic"))
        closed = errors.RPCError(request=None, message="TOPIC_CLOSED", code=400)
        self.assertEqual(telegram_failure(closed), ("forum_topic_closed", "topic"))


class ForumTelegramTests(unittest.IsolatedAsyncioTestCase):
    async def test_forum_flag_and_topics_are_read(self):
        entity = channel()
        self.assertTrue(describe_entity(entity).forum)
        self.assertFalse(describe_entity(channel(forum=False)).forum)
        fake = FakeClient(entity, [forum_topic(1, "General"), forum_topic(7, "Вакансії", closed=True),
                                   ForumTopicDeleted(id=9)])
        topics = await mailing_topics.read_forum_topics(fake, entity)
        self.assertEqual(topics, (Topic(1, "General"), Topic(7, "Вакансії", closed=True)))
        self.assertIsNone(await mailing_topics.read_forum_topics(fake, channel(forum=False)))

    async def publish(self, fake, **options):
        allowed = AsyncMock(return_value=True)
        with patch("telegram_service.TelegramClient", return_value=fake):
            return await publish_recruiting_announcement("fixture", TARGET, "Synthetic", allowed, **options)

    async def test_publication_is_addressed_to_confirmed_topic(self):
        fake = FakeClient(channel(), [forum_topic(1, "General"), forum_topic(7, "Вакансії")])
        self.assertEqual(await self.publish(fake, topic_id=7), 31)
        self.assertEqual(fake.send_message.await_args.kwargs.get("reply_to"), 7)
        self.assertEqual(await self.publish(fake, topic_id=7, attachment="fixture.jpg", media_kind="photo"), 32)
        self.assertEqual(fake.send_file.await_args.kwargs.get("reply_to"), 7)
        # «General» (ID 1) адресується без reply_to.
        await self.publish(fake, topic_id=1)
        self.assertIsNone(fake.send_message.await_args.kwargs.get("reply_to"))

    async def test_regular_group_keeps_plain_publication(self):
        fake = FakeClient(channel(forum=False), [])
        self.assertEqual(await self.publish(fake), 31)
        self.assertIsNone(fake.send_message.await_args.kwargs.get("reply_to"))
        self.assertEqual(fake.requests, [])

    async def test_forum_without_open_confirmed_topic_sends_nothing(self):
        cases = ((None, [forum_topic(7, "Вакансії")], "forum_topic_required"),
                 (8, [forum_topic(7, "Вакансії")], "forum_topic_missing"),
                 (7, [forum_topic(7, "Вакансії", closed=True)], "forum_topic_closed"))
        for topic_id, topics, reason in cases:
            fake = FakeClient(channel(), topics)
            with self.subTest(reason=reason), self.assertRaises(PublicationNotSent) as raised:
                await self.publish(fake, topic_id=topic_id)
            self.assertEqual(raised.exception.source_reason, reason)
            fake.send_message.assert_not_awaited()
        # Група перестала бути форумом: підтверджена гілка більше не діє.
        fake = FakeClient(channel(forum=False), [])
        with self.assertRaises(PublicationNotSent) as raised:
            await self.publish(fake, topic_id=7)
        self.assertEqual(raised.exception.source_reason, "forum_topic_missing")
        fake.send_message.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
