"""Сценарії @en_SearchBot із підмінним ботом: перший запуск, мова, My, вичерпання та відновлення квоти."""
import unittest
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import FastAPI
from sqlalchemy import event, select
from telethon.tl.functions.messages import GetBotCallbackAnswerRequest
from telethon.tl.types import (
    ButtonTypeDefault, InlineButtonTypeCallback, KeyboardButton, KeyboardButtonRow, ReplyInlineMarkup, ReplyKeyboardMarkup,
)

import parser_web_api as api
import test_classification_queue_api as fixtures
from database import enable_foreign_keys
from group_discovery_models import AUTOMATIC_PRESET, BOT_CHECK, SEARCH_BOT, GroupSearchPreset, GroupSearchRun
from group_discovery_service import GroupDiscovery, now
from models import CoordinatorTask, TelegramAccount
from parser_search_bot import my_quota, russian_choice
from parser_web_search import configure as configure_web, init as init_web

ROOT = "/api/group-search/web"
RUSSIAN_MY = "👤 Мой профиль"
PROMPT, TERMS = "Please choose your language", "Terms of use"


class FakeBot:
    def __init__(self, *, language=None, inline=False, terms=False):
        self.messages, self.sent, self.calls, self.entities = [], [], [], []
        self.language, self.inline, self.terms = language, inline, terms
        self.used, self.silent, self.answer = 1, False, None
        self.clock = now()

    def post(self, text, rows=(), out=False):
        inline = any(isinstance(button.type, InlineButtonTypeCallback) for button in rows)
        markup = (ReplyInlineMarkup if inline else ReplyKeyboardMarkup)([KeyboardButtonRow(list(rows))]) if rows else None
        self.messages.insert(0, SimpleNamespace(
            id=len(self.messages) * 2 + 10, out=out, raw_text=text, reply_markup=markup, buttons=None, date=self.clock,
            get_entities_text=lambda _kind: []))

    def button(self, text):
        return KeyboardButton(text, InlineButtonTypeCallback(text.encode()) if self.inline else ButtonTypeDefault())

    def menu(self):
        self.post("Меню", [KeyboardButton(RUSSIAN_MY, ButtonTypeDefault()), KeyboardButton("❓Help", ButtonTypeDefault())])

    async def is_user_authorized(self):
        return True

    async def get_input_entity(self, name):
        self.entities.append(name)
        return "peer"

    async def get_messages(self, _peer, limit=None, ids=None, min_id=0, offset_id=0):
        if ids is not None:
            return next((message for message in self.messages if message.id == ids), None)
        return [message for message in self.messages
                if message.id > min_id and (not offset_id or message.id < offset_id)][:limit]

    async def send_message(self, _peer, text, parse_mode=None):
        self.sent.append(text)
        self.post(text, out=True)
        message = self.messages[0]
        self.reply(text)
        return message

    async def __call__(self, request):
        assert isinstance(request, GetBotCallbackAnswerRequest)
        self.calls.append(request.data.decode())
        self.reply(request.data.decode())

    def reply(self, text):
        if self.silent:
            return
        if text == "/start" and self.terms:
            self.post(TERMS, [self.button("✅ Accept"), self.button("Decline")])
        elif text == "/start" and self.language is None:
            self.post(PROMPT, [self.button("🇬🇧 English"), self.button("🇷🇺 Русский"), self.button("🇺🇦 Українська")])
        elif text in ("/start", "🇷🇺 Русский"):
            self.language = "ru"
            self.menu()
        elif text == RUSSIAN_MY:
            self.post(self.answer or f"👤 Мой профиль\nПоиски: {self.used}/10\nПросмотры страниц: 5/100\nПодписка: Бесплатная")
        else:
            self.used += 1
            self.post("Ничего не найдено")


class MessageTests(unittest.TestCase):
    def test_quota_is_read_in_both_languages_and_stays_strict(self):
        def read(text):
            return my_quota(SimpleNamespace(id=5, out=False, raw_text=text, date=None))

        for text in ("Daily searches: 3/10\nPages viewed: 12/100", "🔎 Поиски: 3/10\n📄 Просмотры страниц: 12/100",
                     "Поисковые запросы: 3/10\nПросмотрено страниц: 12/100"):
            result = read(text)
            self.assertEqual((result["searches"], result["pages_viewed"]), ([3, 10], [12, 100]), text)
        for text in ("Поиски: 3/10", "Поиски: 3/10\nПросмотры: много", "Поиски: 11/10\nПросмотры: 1/100"):
            self.assertIsNone(read(text), text)

    def test_language_question_is_not_confused_with_menus_or_results(self):
        bot = FakeBot()
        bot.reply("/start")
        self.assertEqual(russian_choice(bot.messages[0]).text, "🇷🇺 Русский")
        bot.menu()
        self.assertIsNone(russian_choice(bot.messages[0]))
        bot.post("Page 1/5", [bot.button("Русский"), bot.button("Next")])
        self.assertIsNone(russian_choice(bot.messages[0]))


class FlowTests(unittest.IsolatedAsyncioTestCase):
    make_queue = fixtures.ClassificationQueueAPITests.make_queue
    backend = fixtures.ClassificationQueueAPITests.backend

    async def asyncSetUp(self):
        await fixtures.ClassificationQueueAPITests.asyncSetUp(self)
        event.listen(self.engine.sync_engine, "connect", enable_foreign_keys)
        self.web = Path(self.enterContext(TemporaryDirectory())) / "web.db"
        init_web(self.web)
        self.offset = timedelta()
        for name, value in {"parser_search_bot.ACTION_DELAY": 0, "parser_search_bot.REPLY_POLL_INTERVAL": .01,
                            "parser_search_bot.REPLY_TIMEOUT": .1}.items():
            self.enterContext(patch(name, value))
        self.enterContext(patch("parser_web_api.now", lambda: now() + self.offset))

    @asynccontextmanager
    async def ready(self, bot, *, interval=None, confirmed=True):
        self.bot = bot

        @asynccontextmanager
        async def connected(_phone):
            bot.clock = now() + self.offset
            yield bot

        app = FastAPI()
        app.include_router(api.router(self.web, self.sessions, dispatch_ready=lambda: True))
        async with self.backend(), fixtures.AsyncClient(
                transport=fixtures.ASGITransport(app=app), base_url="http://test") as self.client:
            async with self.sessions() as db:
                db.add(TelegramAccount(id=1, name="Fixture", phone="000001", status="connected"))
                preset = GroupSearchPreset(name="Bot", interval_minutes=interval, options={})
                db.add(preset)
                await db.commit()
                self.preset = preset.id
            configure_web({"queries": ["astronomy", "stars"], "target": {"keywords": ["astronomy", "stars"]},
                                     "preset_id": self.preset, "bot_accounts": [1]}, self.web)
            api.bot_cursor(self.web, api.bot_settings_key(self.preset, 1),
                           {"user_confirmed": confirmed, "pages": 1, "grant": None})
            with patch("parser_search_bot.connected_client", connected):
                yield

    async def call(self, method, path, status=200, **kwargs):
        response = await self.client.request(method, ROOT + path, **kwargs)
        self.assertEqual(response.status_code, status, response.text)
        return response.json()

    async def start(self):
        payload = {"authorized": True, "check_permissions": True, "pages": 1}
        return (await self.call("POST", "/bot/start", json=payload))["id"]

    async def step(self):
        """One coordinator tick: dispatch the task, run the bot step, store its outcome."""
        coordinator = fixtures.main.account_coordinator
        discovery, settings = GroupDiscovery(coordinator), coordinator.get_settings()
        async with self.sessions() as db:
            await discovery.prepare(db, settings, 1)
        async with self.sessions() as db:
            run = await db.scalar(select(GroupSearchRun).where(GroupSearchRun.task_id.is_not(None),
                                                               GroupSearchRun.status == "running"))
            if run is None:
                return None
            task = await coordinator.claim_task(db, ("group_search",), settings=settings)
            if task is None:
                # The spacing between tasks is not what these scenarios check.
                task = await db.get(CoordinatorTask, run.task_id)
                task.status, task.attempts = "running", task.attempts + 1
                await db.commit()
            await db.refresh(run)
            task_id, attempt = task.id, task.attempts
            failure = None
            try:
                await api.run_bot_page(db, task_id, run, "000001", None, {}, path=self.web,
                                       catalog=self.web.with_name("catalog.db"))
            except Exception as error:
                failure = error
            await db.rollback()
            if failure:
                await coordinator.fail_task(db, task_id, attempt=attempt, error=failure)
            else:
                await coordinator.finish_task(db, task_id, attempt=attempt, success=True)
        async with self.sessions() as db:
            await discovery.prepare(db, {**settings, "task_queue_limit": 250}, 0)
        return str(failure) if failure else "ok"

    async def settle(self):
        async with self.sessions() as db:
            await GroupDiscovery(fixtures.main.account_coordinator).prepare(
                db, fixtures.main.account_coordinator.get_settings(), 1)

    async def run_row(self, identifier):
        async with self.sessions() as db:
            return await db.get(GroupSearchRun, identifier)

    def quota(self):
        return api.bot_cursor(self.web, "bot-quota:1")

    async def test_first_launch_starts_chooses_russian_reads_quota_and_searches(self):
        bot = FakeBot(inline=True)
        async with self.ready(bot):
            await self.start()
            self.assertEqual(await self.step(), "ok")
            self.assertEqual(bot.entities[0], "@en_SearchBot")
            self.assertEqual((bot.sent, bot.calls), (["/start", RUSSIAN_MY, "astronomy"], ["🇷🇺 Русский"]))
            self.assertEqual(self.quota()["observation"]["searches"], [1, 10])
            self.assertEqual(self.quota()["observation"]["subscription"], "Бесплатная")
            self.assertTrue(self.quota()["checked_at"])
            # The next phrase reuses the prepared dialog: no second Start or language question.
            self.assertEqual(await self.step(), "ok")
            self.assertEqual(bot.sent[3:], [RUSSIAN_MY, "stars"])

    async def test_reply_keyboard_language_and_deleted_dialog_are_prepared_again(self):
        bot = FakeBot()
        async with self.ready(bot):
            api.bot_cursor(self.web, "bot-dialog:1", {"ready": True})
            await self.start()
            self.assertEqual(await self.step(), "ok")
            self.assertEqual(bot.sent, ["/start", "🇷🇺 Русский", RUSSIAN_MY, "astronomy"])

    async def test_exhausted_quota_pauses_and_resumes_after_my_is_asked_again(self):
        bot = FakeBot(language="ru")
        bot.used = 10
        async with self.ready(bot):
            run_id = await self.start()
            self.assertEqual(await self.step(), "bot_quota_exhausted")
            await self.settle()
            self.assertEqual((await self.run_row(run_id)).status, "paused")
            state = await self.call("GET", "/bot?account_id=1")
            self.assertEqual((state["error"], state["state"]), ("bot_quota_exhausted", "paused"))
            self.assertTrue(state["next_cycle_at"])
            await api.schedule_bot_run(self.sessions, self.web)
            self.assertEqual((await self.run_row(run_id)).status, "paused")
            self.assertNotIn("astronomy", bot.sent)
            bot.used, self.offset = 0, timedelta(minutes=61)
            await api.schedule_bot_run(self.sessions, self.web)
            self.assertEqual((await self.run_row(run_id)).status, "running")
            self.assertEqual(await self.step(), "ok")
            self.assertEqual(bot.sent, ["/start", RUSSIAN_MY, RUSSIAN_MY, "astronomy"])
            row = await self.run_row(run_id)
            self.assertEqual((row.id, row.position), (run_id, 1))

    async def test_manual_pause_is_never_resumed(self):
        bot = FakeBot(language="ru")
        bot.used = 10
        async with self.ready(bot):
            run_id = await self.start()
            await self.step()
            await self.settle()
            await self.call("POST", "/bot/pause")
            self.offset = timedelta(hours=30)
            await api.schedule_bot_run(self.sessions, self.web)
            self.assertEqual((await self.run_row(run_id)).status, "paused")
            self.assertIsNone((await self.call("GET", "/bot?account_id=1"))["next_cycle_at"])

    async def test_unanswered_my_is_unknown_and_asked_again_later(self):
        bot = FakeBot(language="ru")
        async with self.ready(bot):
            bot.menu()
            api.bot_cursor(self.web, "bot-dialog:1", {"ready": True})
            # The live state of the broken accounts: a reservation without a time, never released.
            api.bot_cursor(self.web, "bot-quota:1", {"refresh_after": 4})
            bot.silent = True
            run_id = await self.start()
            self.assertEqual(await self.step(), "bot_quota_refresh_required")
            self.assertEqual(bot.sent, [RUSSIAN_MY])
            await self.settle()
            bot.silent, self.offset = False, timedelta(minutes=61)
            await api.schedule_bot_run(self.sessions, self.web)
            self.assertEqual(await self.step(), "ok")
            self.assertEqual(bot.sent, [RUSSIAN_MY, RUSSIAN_MY, "astronomy"])
            self.assertEqual((await self.run_row(run_id)).position, 1)

    async def test_unrecognized_answer_is_not_reported_as_exhausted(self):
        bot = FakeBot(language="ru")
        bot.answer = "Новый формат профиля"
        async with self.ready(bot):
            await self.start()
            self.assertEqual(await self.step(), "bot_reply_unrecognized")
            self.assertIsNone((await self.call("GET", "/bot?account_id=1"))["quota"])

    async def test_terms_are_left_to_the_user(self):
        bot = FakeBot(terms=True)
        async with self.ready(bot):
            run_id = await self.start()
            self.assertEqual(await self.step(), "bot_terms_required")
            self.assertEqual((bot.sent, bot.calls), (["/start"], []))
            await self.settle()
            self.offset = timedelta(hours=30)
            await api.schedule_bot_run(self.sessions, self.web)
            self.assertEqual((await self.run_row(run_id)).status, "paused")

    async def test_refresh_button_asks_my_without_searching(self):
        bot = FakeBot()
        async with self.ready(bot):
            self.assertEqual((await self.call("POST", "/bot/refresh"))["accounts"], [{"account_id": 1, "state": "queued"}])
            self.assertEqual((await self.call("POST", "/bot/refresh"))["accounts"], [{"account_id": 1, "state": "queued"}])
            self.assertEqual(await self.step(), "ok")
            self.assertEqual(bot.sent, ["/start", "🇷🇺 Русский", RUSSIAN_MY])
            state = await self.call("GET", "/bot?account_id=1")
            self.assertEqual((state["id"], state["quota"]["searches"]), (None, [1, 10]))
            self.assertEqual((await self.call("POST", "/bot/refresh"))["accounts"][0]["state"], "fresh")
            bot.used, self.offset = 4, timedelta(minutes=5)
            await self.call("POST", "/bot/refresh")
            self.assertEqual(await self.step(), "ok")
            self.assertEqual((await self.call("GET", "/bot?account_id=1"))["quota"]["searches"], [4, 10])
            async with self.sessions() as db:
                rows = list(await db.scalars(select(GroupSearchRun)))
            self.assertTrue(all(row.filters[BOT_CHECK] and row.filters[SEARCH_BOT] == 1 and row.status == "completed"
                                and row.filters[AUTOMATIC_PRESET] == self.preset for row in rows))

    async def test_refresh_reports_a_restored_quota_and_search_continues_at_once(self):
        bot = FakeBot(language="ru")
        bot.used = 10
        async with self.ready(bot):
            run_id = await self.start()
            await self.step()
            await self.settle()
            bot.used, self.offset = 0, timedelta(minutes=5)
            await self.call("POST", "/bot/refresh")
            self.assertEqual(await self.step(), "ok")
            await api.schedule_bot_run(self.sessions, self.web)
            self.assertEqual((await self.run_row(run_id)).status, "running")

    async def test_refresh_needs_the_saved_permission(self):
        bot = FakeBot()
        async with self.ready(bot, confirmed=False):
            row = (await self.call("POST", "/bot/refresh"))["accounts"][0]
            self.assertEqual(row["state"], "error")
            self.assertIn("підтвердження", row["detail"])
            self.assertIsNone(await self.step())
            self.assertEqual(bot.sent, [])
