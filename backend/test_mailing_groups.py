import asyncio
import csv
import io
import unittest
from datetime import timedelta
from unittest.mock import AsyncMock, patch
from zipfile import ZipFile

from sqlalchemy import select, update
from telethon.errors import ChatSendPlainForbiddenError, ChatWriteForbiddenError, PeerFloodError

from mailing_groups import assign_groups, check_publication, rules_forbid_ads
from mailing_models import MailingAssignment, MailingGroupCategory, MailingSlot
from models import CoordinatorRestriction, PublicationPlan, TelegramAccountChat, TelegramChat
from telegram_service import DialogSyncError
import test_mailing_api as base
from test_mailing_api import CHAT, ROOT

SECOND, THIRD = -10031, -10041


class AssignmentRulesTests(unittest.TestCase):
    def test_each_group_gets_one_account_with_limits_and_reserve(self):
        sources = [(-1, "d1"), (-2, "d1"), (-3, "d1"), (-1, "d2")]
        choices = {-1: [1, 2], -2: [1, 2], -3: [1, 2]}
        assignment, reserve = assign_groups(sources, choices, max_groups=1)
        self.assertEqual(assignment, {-1: 1, -2: 2})
        self.assertEqual(reserve, {-3: "account_group_limit"})
        assignment, reserve = assign_groups(sources, choices, daily_posts=1)
        self.assertEqual(assignment, {-1: 1, -2: 2})
        self.assertEqual(reserve, {-3: "account_daily_limit"})
        assignment, _ = assign_groups(sources, choices, previous={-1: 2, -2: 2})
        self.assertEqual((assignment[-1], assignment[-2]), (2, 2))
        self.assertEqual(assign_groups([(-4, "d1")], {}), ({}, {}))

    def test_rights_loss_separates_group_ban_from_account_restriction(self):
        from types import SimpleNamespace

        from telegram_service import rights_loss_reason

        def rights(**values):
            return SimpleNamespace(**{"send_messages": False, "send_plain": False, "view_messages": False, **values})
        group = SimpleNamespace(chat_type="supergroup", rights={"is_admin": False})
        cases = (
            (SimpleNamespace(default_banned_rights=rights(send_messages=True), banned_rights=None), group,
             "posting_forbidden"),
            (SimpleNamespace(default_banned_rights=rights(), banned_rights=rights(send_messages=True)), group,
             "account_restricted"),
            (SimpleNamespace(default_banned_rights=None, banned_rights=None), group, "access_lost"),
            (SimpleNamespace(), SimpleNamespace(chat_type="channel", rights={}), "admin_required"),
        )
        for entity, dialog, expected in cases:
            self.assertEqual(rights_loss_reason(entity, dialog), expected)

    def test_telegram_refusals_are_classified_by_scope(self):
        from telethon.errors import ChatSendMediaForbiddenError, FloodWaitError, UserBannedInChannelError

        from mailing_groups import telegram_failure
        self.assertEqual(telegram_failure(PeerFloodError(request=None)), ("spam_block", "account"))
        self.assertEqual(telegram_failure(UserBannedInChannelError(request=None)), ("account_banned", "account"))
        self.assertEqual(telegram_failure(ChatSendMediaForbiddenError(request=None)), ("media_forbidden", "group"))
        self.assertEqual(telegram_failure(ChatWriteForbiddenError(request=None)), ("write_forbidden", "ambiguous"))
        self.assertIsNone(telegram_failure(FloodWaitError(request=None, capture=5)))
        self.assertIsNone(telegram_failure(TimeoutError()))
        self.assertIsNone(telegram_failure(OSError("network")))

    def test_ads_prohibition_is_detected_in_group_rules(self):
        for text in ("Реклама заборонена", "Без реклами!", "Реклама запрещена", "No ads please",
                     "Advertising is not allowed", "Zakaz reklam"):
            self.assertTrue(rules_forbid_ads(text), text)
        for text in ("Публікації вакансій дозволені", "", None, "Рекламодавцям — пишіть адміну"):
            self.assertFalse(rules_forbid_ads(text), text)


HELPERS = ("make_queue", "backend", "asyncSetUp", "request", "seed", "aware_now", "approve", "profile_body",
           "profile", "start", "make_due", "await_state", "live")


class MailingGroupsAPITests(unittest.IsolatedAsyncioTestCase):
    locals().update({name: base.MailingAPITests.__dict__[name] for name in HELPERS})

    async def add_chat(self, client, chat_id, username, accounts=(1, 2), rules="Synthetic permission"):
        async with self.sessions() as db:
            db.add(TelegramChat(telegram_chat_id=chat_id, title=f"Group {chat_id}", username=username,
                                chat_type="supergroup", observed_at=self.aware_now().replace(tzinfo=None)))
            await db.flush()
            db.add_all(TelegramAccountChat(account_id=account, telegram_chat_id=chat_id, active=True,
                                           rights={"can_read": True, "can_send_text": True},
                                           last_seen_at=self.aware_now().replace(tzinfo=None)) for account in accounts)
            await db.commit()
        policy = await self.request(client, "PUT", f"/publication-sources/{chat_id}", base="/api",
                                    json={**self.policy_data, "rules": rules})
        await self.request(client, "PUT", f"/sources/{chat_id}/approval", json={
            "enabled": True, "rules_reviewed_at": policy["updated_at"],
        })

    async def stats(self, client, path, **params):
        return await self.request(client, "GET", "/stats/" + path, params=params)

    async def wait_plans(self, predicate):
        try:
            return await self._wait_plans(predicate)
        except TimeoutError:
            from models import CoordinatorTask
            async with self.sessions() as db:
                print("PLANS", [(p.id, p.chat_id, p.status, p.account_id, p.scheduled_at) for p in await db.scalars(select(PublicationPlan))])
                print("TASKS", [(x.id, x.chat_id, x.status, x.account_id, x.last_error, x.available_at) for x in await db.scalars(select(CoordinatorTask))])
                print("ASSIGN", [(x.run_id, x.chat_id, x.account_id) for x in await db.scalars(select(MailingAssignment))])
            raise

    async def _wait_plans(self, predicate):
        async with asyncio.timeout(10):
            while True:
                async with self.sessions() as db:
                    plans = list(await db.scalars(select(PublicationPlan).order_by(PublicationPlan.chat_id)))
                if predicate(plans):
                    return plans
                await asyncio.sleep(0.05)

    async def test_groups_are_pinned_to_accounts_with_reserve_and_daily_limit(self):
        async with self.backend() as (client, _):
            await self.seed(client)
            await self.add_chat(client, SECOND, "second_group")
            await self.add_chat(client, THIRD, "third_group")
            profile = await self.profile(client, account_ids=[1, 2], chat_ids=[CHAT, SECOND, THIRD],
                                         max_groups_per_account=1, daily_posts_per_account=5, enabled=True)
            self.assertEqual(profile["max_groups_per_account"], 1)
            preview = await self.request(client, "POST", f"/profiles/{profile['id']}/simulate")
            self.assertTrue(preview["eligible"], preview)
            pinned = {item["chat_id"]: (item["assigned_account_id"], item["reserve"]) for item in preview["sources"]}
            self.assertEqual(pinned, {CHAT: (1, None), SECOND: (2, None), THIRD: (None, "account_group_limit")})
            run = await self.start(client, profile)
            async with self.sessions() as db:
                rows = {row.chat_id: (row.account_id, row.reserve_reason)
                        for row in await db.scalars(select(MailingAssignment).where(MailingAssignment.run_id == run["id"]))}
                planned = set(await db.scalars(select(PublicationPlan.chat_id)))
            self.assertEqual(rows, pinned)
            self.assertEqual(planned, {CHAT, SECOND})
            summary = await self.stats(client, "summary", run_id=run["id"])
            self.assertEqual((summary["groups"], summary["states"]["reserve"]), (3, 1))  # унікальні групи разом із резервом
            reserve = await self.stats(client, "publications", state="reserve", run_id=run["id"])
            self.assertEqual([(row["chat_id"], row["reason"]) for row in reserve["rows"]], [(THIRD, "account_group_limit")])
            self.sender.assert_not_awaited()

    async def test_live_publications_use_pinned_account_and_are_verified_later(self):
        sent = {}

        async def send(phone, chat_id, text, can_send, **_):
            self.assertTrue(await can_send())
            sent[chat_id] = phone
            return 500 + len(sent)

        async with self.backend() as (client, _):
            await self.seed(client)
            await self.add_chat(client, SECOND, "second_group")
            self.sender.side_effect = send
            _, run = await self.live(client, account_ids=[1, 2], chat_ids=[CHAT, SECOND])
            await self.request(client, "POST", "/coordinator/start", base="/api")
            plans = await self.wait_plans(lambda rows: all(row.status == "published" for row in rows))
            self.assertEqual(sent, {CHAT: "0000001", SECOND: "0000002"})
            self.assertEqual({plan.chat_id: plan.account_id for plan in plans}, {CHAT: 1, SECOND: 2})
            await self.request(client, "POST", "/coordinator/stop", base="/api")
            async with self.sessions() as db:
                slots = list(await db.scalars(select(MailingSlot)))
            self.assertTrue(all(slot.check_state == "pending" and slot.check_after for slot in slots))
            summary = await self.stats(client, "summary")
            self.assertEqual((summary["states"]["sent"], summary["success_rate"]), (2, 100.0))

            later = self.aware_now().replace(tzinfo=None) + timedelta(hours=30)
            missing = AsyncMock(side_effect=[False, True, True, True, True])
            with patch("telegram_service.recruiting_publication_is_missing", missing):
                self.assertTrue(await check_publication(self.sessions, instant=later))  # CHAT is present
                self.assertTrue(await check_publication(self.sessions, instant=later))  # SECOND not visible
                rows = (await self.stats(client, "publications", sort="title", order="asc"))["rows"]
                self.assertEqual({row["chat_id"]: row["state"] for row in rows}, {CHAT: "published", SECOND: "moderation"})
                groups = {row["chat_id"]: row["category"] for row in (await self.stats(client, "groups"))["rows"]}
                self.assertEqual((groups[CHAT], groups[SECOND]), ("verified", "moderation"))
                self.assertTrue(await check_publication(self.sessions, instant=later))
                self.assertTrue(await check_publication(self.sessions, instant=later))
            rows = (await self.stats(client, "publications", sort="title", order="asc"))["rows"]
            states = {row["chat_id"]: row["state"] for row in rows}
            # Дві відсутності поспіль не є підтвердженим видаленням.
            self.assertEqual(states, {CHAT: "moderation", SECOND: "absent"})
            counts = (await self.request(client, "GET", f"/runs/{run['id']}"))["counts"]
            self.assertNotIn("confirmed_deleted", counts)
            summary = await self.stats(client, "summary")
            self.assertEqual((summary["states"]["deleted"], summary["states"]["absent"]), (0, 1))
            group = next(row for row in (await self.stats(client, "groups"))["rows"] if row["chat_id"] == SECOND)
            self.assertEqual((group["category"], group["reason"]), ("manual_review", "message_not_found"))
            async with self.sessions() as db:
                plan_id = await db.scalar(select(PublicationPlan.id).where(PublicationPlan.chat_id == SECOND))
            with patch("mailing_api.recruiting_publication_is_missing", AsyncMock(return_value=True)) as confirm:
                await self.request(client, "POST", f"/plans/{plan_id}/verify-deletion", json={"confirm": True})
            confirm.assert_awaited_once()
            rows = (await self.stats(client, "publications", sort="title", order="asc"))["rows"]
            deleted = next(row for row in rows if row["chat_id"] == SECOND)
            self.assertEqual((deleted["state"], deleted["telegram_message_id"], deleted["account"]),
                             ("deleted", 502, "Recruiter 2"))
            counts = (await self.request(client, "GET", f"/runs/{run['id']}"))["counts"]
            self.assertEqual(counts["confirmed_deleted"], 1)
            group = next(row for row in (await self.stats(client, "groups"))["rows"] if row["chat_id"] == SECOND)
            self.assertEqual((group["category"], group["reason"]), ("manual_review", "message_deleted"))
            self.assertEqual(self.sender.await_count, 2)

    async def test_unverifiable_check_is_not_reported_as_deletion(self):
        async with self.backend() as (client, _):
            await self.seed(client)
            self.sender.side_effect = None
            self.sender.return_value = 77
            _, run = await self.live(client)
            await self.request(client, "POST", "/coordinator/start", base="/api")
            await self.await_state(client, run, "published")
            await self.request(client, "POST", "/coordinator/stop", base="/api")
            later = self.aware_now().replace(tzinfo=None) + timedelta(days=2)
            with patch("telegram_service.recruiting_publication_is_missing",
                       AsyncMock(side_effect=DialogSyncError("unavailable"))):
                for _ in range(3):
                    self.assertTrue(await check_publication(self.sessions, instant=later))
                self.assertFalse(await check_publication(self.sessions, instant=later))
            row = (await self.stats(client, "publications"))["rows"][0]
            self.assertEqual(row["state"], "unverifiable")
            async with self.sessions() as db:
                slot = await db.scalar(select(MailingSlot))
            self.assertIsNone(slot.deleted_confirmed_at)
            self.assertEqual((await self.stats(client, "summary"))["states"]["deleted"], 0)

    async def test_spam_block_stops_account_without_rerouting_or_rejecting_group(self):
        async with self.backend() as (client, _):
            await self.seed(client)
            await self.add_chat(client, SECOND, "second_group", accounts=(1,))
            self.sender.side_effect = PeerFloodError(request=None)
            membership = update(TelegramAccountChat).where(TelegramAccountChat.account_id == 2,
                                                           TelegramAccountChat.telegram_chat_id == CHAT)
            async with self.sessions() as db:
                await db.execute(membership.values(active=False))
                await db.commit()
            _, run = await self.live(client, account_ids=[1, 2], chat_ids=[SECOND, CHAT])
            async with self.sessions() as db:
                # Акаунт 2 знову може писати в CHAT, але група закріплена за акаунтом 1.
                await db.execute(membership.values(active=True))
                await db.commit()
            await self.request(client, "POST", "/coordinator/start", base="/api")
            plans = await self.wait_plans(lambda rows: any(row.status == "failed" for row in rows))
            await asyncio.sleep(0.3)
            await self.request(client, "POST", "/coordinator/stop", base="/api")
            async with self.sessions() as db:
                restriction = await db.scalar(select(CoordinatorRestriction))
                plans = {plan.chat_id: (plan.status, plan.account_id) for plan in await db.scalars(select(PublicationPlan))}
                categories = list(await db.scalars(select(MailingGroupCategory)))
            self.assertEqual((restriction.scope, restriction.subject_id, restriction.reason), ("account", 1, "spam_block"))
            self.assertEqual(plans[SECOND], ("failed", 1))
            self.assertEqual(plans[CHAT][0], "planned")
            self.assertEqual(categories, [])
            self.sender.assert_awaited_once()
            accounts = {row["account_id"]: row for row in await self.stats(client, "accounts")}
            self.assertEqual((accounts[1]["state"], accounts[1]["reason"]), ("restricted", "spam_block"))
            self.assertEqual(accounts[2]["state"], "active")
            row = next(item for item in (await self.stats(client, "publications"))["rows"] if item["chat_id"] == SECOND)
            self.assertEqual((row["state"], row["reason"]), ("failed", "spam_block"))
            summary = await self.stats(client, "summary")
            self.assertEqual(summary["accounts"], {"active": 1, "restricted": 1})

    async def test_group_wide_prohibition_rejects_group_and_ambiguous_needs_review(self):
        for error, category, state in ((ChatSendPlainForbiddenError(request=None), "rejected", "forbidden"),
                                       (ChatWriteForbiddenError(request=None), "manual_review", "failed")):
            with self.subTest(error=type(error).__name__):
                await self.check_group_error(error, category, state)

    async def check_group_error(self, error, category, state):
        self.sender.reset_mock()
        async with self.backend() as (client, _):
            await self.seed(client)
            self.sender.side_effect = error
            profile, run = await self.live(client)
            await self.request(client, "POST", "/coordinator/start", base="/api")
            await self.await_state(client, run, "failed")
            await self.request(client, "POST", "/coordinator/stop", base="/api")
            row = (await self.stats(client, "publications"))["rows"][0]
            self.assertEqual((row["state"], row["category"]), (state, category))
            async with self.sessions() as db:
                self.assertIsNone(await db.scalar(select(CoordinatorRestriction)))
            preview = await self.request(client, "POST", f"/profiles/{profile['id']}/simulate")
            if category == "rejected":
                self.assertIn("source_rejected", preview["sources"][0]["errors"])
            else:
                self.assertNotIn("source_rejected", preview["sources"][0]["errors"])
            self.assertEqual(self.sender.await_count, 1)
        async with self.engine.begin() as db:
            from database import Base
            await db.run_sync(Base.metadata.drop_all)

    async def test_ads_rules_block_group_until_manual_verification(self):
        async with self.backend() as (client, _):
            await self.seed(client)
            await self.add_chat(client, SECOND, "ads_group", rules="Реклама заборонена")
            profile = await self.profile(client, chat_ids=[SECOND], account_ids=[1, 2])
            preview = await self.request(client, "POST", f"/profiles/{profile['id']}/simulate")
            self.assertIn("ads_forbidden", preview["sources"][0]["errors"])
            await self.request(client, "PUT", f"/stats/groups/{SECOND}/category", json={"category": "verified"})
            preview = await self.request(client, "POST", f"/profiles/{profile['id']}/simulate")
            self.assertTrue(preview["eligible"], preview)

    async def test_manual_categories_blacklist_and_auto_updates_do_not_override(self):
        async with self.backend() as (client, _):
            await self.seed(client)
            await self.add_chat(client, SECOND, "second_group")
            path = f"/stats/groups/{CHAT}/category"
            await self.request(client, "PUT", path, json={"category": "rejected", "reason": "ads_forbidden"})
            async with self.sessions() as db:
                from mailing_groups import set_category
                await set_category(db, CHAT, "verified", None)
                await db.commit()
            groups = {row["chat_id"]: row for row in (await self.stats(client, "groups"))["rows"]}
            self.assertEqual((groups[CHAT]["category"], groups[CHAT]["manual"]), ("rejected", True))
            self.assertEqual(groups[SECOND]["category"], "unchecked")
            await self.request(client, "PUT", path, json={"category": "blacklist"})
            exclusions = await self.request(client, "GET", "/exclusions")
            self.assertEqual([row["chat_id"] for row in exclusions], [CHAT])
            filtered = await self.stats(client, "groups", category="blacklist")
            self.assertEqual([row["chat_id"] for row in filtered["rows"]], [CHAT])
            await self.request(client, "PUT", path, json={"category": "verified"})
            self.assertEqual(await self.request(client, "GET", "/exclusions"), [])
            ids = await self.stats(client, "groups/ids", category="verified")
            self.assertEqual(ids, {"chat_ids": [CHAT], "total": 1})
            reset = await self.request(client, "DELETE", path)
            self.assertEqual(reset["category"], "unchecked")
            await self.request(client, "PUT", "/stats/groups/23/category", 404, json={"category": "verified"})
            await self.request(client, "PUT", path, 422, json={"category": "unknown"})

    async def test_exports_cover_categories_selection_and_full_statistics(self):
        async with self.backend() as (client, _):
            await self.seed(client)
            await self.add_chat(client, SECOND, "second_group")
            self.sender.side_effect = None
            self.sender.return_value = 91
            _, run = await self.live(client, account_ids=[1, 2], chat_ids=[CHAT])
            await self.request(client, "POST", "/coordinator/start", base="/api")
            await self.await_state(client, run, "published")
            await self.request(client, "POST", "/coordinator/stop", base="/api")
            await self.request(client, "PUT", f"/stats/groups/{SECOND}/category", json={"category": "rejected"})

            async def export(**params):
                response = await client.get(ROOT + "/stats/export", params=params)
                self.assertEqual(response.status_code, 200, response.text)
                return response

            self.assertEqual((await export(kind="successful", format="txt")).text, "https://t.me/fixture_group\n")
            self.assertEqual((await export(kind="rejected", format="txt")).text, "https://t.me/second_group\n")
            unchecked = (await export(kind="unchecked", format="txt")).text
            self.assertNotIn("second_group", unchecked)
            self.assertEqual((await export(kind="blacklist", format="txt")).text, "")
            rows = list(csv.DictReader(io.StringIO((await export(kind="all", format="csv")).text.lstrip("﻿"))))
            self.assertEqual([(row["chat_id"], row["state"], row["telegram_message_id"], row["account"]) for row in rows],
                             [(str(CHAT), "sent", "91", "Recruiter 1")])
            selected = (await export(kind="selected", format="csv", chat_ids=[SECOND, CHAT])).text.lstrip("﻿")
            self.assertEqual(sorted(row["chat_id"] for row in csv.DictReader(io.StringIO(selected))),
                             sorted([str(CHAT), str(SECOND)]))
            workbook = ZipFile(io.BytesIO((await export(kind="successful", format="xlsx")).content))
            self.assertIn(b"fixture_group", workbook.read("xl/worksheets/sheet1.xml"))
            response = await client.get(ROOT + "/stats/export", params={"kind": "selected", "format": "txt"})
            self.assertEqual(response.status_code, 422)

    async def test_statistics_filters_sort_and_survive_restart(self):
        async with self.backend() as (client, _):
            await self.seed(client)
            await self.add_chat(client, SECOND, "second_group")
            profile = await self.profile(client, account_ids=[1, 2], chat_ids=[CHAT, SECOND], enabled=True)
            run = await self.start(client, profile)
            await self.make_due(run["id"])
            await self.request(client, "POST", "/coordinator/start", base="/api")
            await self.await_state(client, run, "simulated")
            await self.wait_plans(lambda rows: all(row.status == "simulated" for row in rows))
            await self.request(client, "POST", "/coordinator/stop", base="/api")
            first = await self.stats(client, "publications", sort="title", order="desc")
            self.assertEqual([row["chat_id"] for row in first["rows"]], [SECOND, CHAT])
            self.assertEqual(first["total"], 2)
            found = await self.stats(client, "publications", q="second")
            self.assertEqual([row["chat_id"] for row in found["rows"]], [SECOND])
            by_account = await self.stats(client, "publications", account_id=2)
            self.assertTrue(all(row["account_id"] == 2 for row in by_account["rows"]))
            empty = await self.stats(client, "publications", date_from="2099-01-01T00:00:00+00:00")
            self.assertEqual(empty["total"], 0)
            summary = await self.stats(client, "summary", profile_id=profile["id"])
            self.assertEqual((summary["states"]["simulated"], summary["attempted"], summary["success_rate"]), (2, 0, None))
        async with self.backend() as (client, _):
            again = await self.stats(client, "publications", sort="title", order="desc")
            self.assertEqual(again["rows"], first["rows"])
        self.sender.assert_not_awaited()

    async def test_interrupted_publication_is_not_repeated_after_restart(self):
        async with self.backend() as (client, _):
            await self.seed(client)
            _, run = await self.live(client)
            async with self.sessions() as db:
                await db.execute(update(PublicationPlan).values(status="processing", account_id=2,
                                                                started_at=self.aware_now().replace(tzinfo=None)))
                await db.commit()
        async with self.backend() as (client, _):
            await self.request(client, "POST", "/coordinator/start", base="/api")
            await asyncio.sleep(0.5)
            await self.request(client, "POST", "/coordinator/stop", base="/api")
            row = (await self.stats(client, "publications"))["rows"][0]
            self.assertIn(row["state"], ("review", "processing"))
        self.sender.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
