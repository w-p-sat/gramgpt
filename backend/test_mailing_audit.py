"""Аудит чат-розсилок після 219bdd7: ліміти, SpamBlock, видалення, перевірки, реклама, підрахунки та масштаб."""

import asyncio
import csv
import io
import time
import unittest
from datetime import timedelta
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from sqlalchemy import func, select, update
from telethon.errors import PeerFloodError

import test_mailing_api as base
from mailing_groups import check_publication, finish_overdue_checks
from mailing_models import MailingAssignment, MailingRun, MailingSlot, MailingSourceApproval
from models import (
    AutomationControl, CoordinatorRestriction, PublicationPlan, RecruitingSourcePolicy, TelegramAccountChat,
    TelegramChat, TelegramSourcePermission,
)
from test_mailing_api import CHAT, ROOT

HELPERS = ("make_queue", "backend", "asyncSetUp", "request", "seed", "aware_now", "approve", "profile_body",
           "profile", "start", "make_due", "await_state", "live")


class MailingAuditTests(unittest.IsolatedAsyncioTestCase):
    locals().update({name: base.MailingAPITests.__dict__[name] for name in HELPERS})

    async def stats(self, client, path, **params):
        return await self.request(client, "GET", "/stats/" + path, params=params)

    async def add_groups(self, identities, accounts, rules="Synthetic permission"):
        now = self.aware_now().replace(tzinfo=None)
        async with self.sessions() as db:
            db.add_all(TelegramChat(telegram_chat_id=chat, title=f"Група {abs(chat)}", username=f"g{abs(chat)}",
                                    chat_type="supergroup", observed_at=now) for chat in identities)
            await db.flush()
            db.add_all(TelegramAccountChat(account_id=account, telegram_chat_id=chat, active=True,
                                           rights={"can_read": True, "can_send_text": True}, last_seen_at=now)
                       for chat in identities for account in accounts)
            db.add_all(RecruitingSourcePolicy(telegram_chat_id=chat, rules=rules, timezone="Europe/Kyiv",
                                              max_posts_per_day=2, updated_at=now) for chat in identities)
            db.add_all(TelegramSourcePermission(telegram_chat_id=chat, operation="recruiting_publication", allowed=True)
                       for chat in identities)
            db.add_all(MailingSourceApproval(chat_id=chat, revision=uuid4().hex, policy_updated_at=now, enabled=True,
                                             allow_photo=False, allow_video=False, min_interval_minutes=60, hours=None)
                       for chat in identities)
            await db.commit()

    # 1. Ліміти обов’язкові для запуску.
    async def test_campaign_cannot_start_without_account_limits(self):
        async with self.backend() as (client, _):
            await self.seed(client)
            for missing in ({"max_groups_per_account": None}, {"daily_posts_per_account": None},
                            {"max_groups_per_account": None, "daily_posts_per_account": None}):
                with self.subTest(missing=missing):
                    profile = await self.profile(client, enabled=True, **missing)
                    preview = await self.request(client, "POST", f"/profiles/{profile['id']}/simulate")
                    self.assertFalse(preview["eligible"])
                    self.assertIn("account_limits_missing", preview["sources"][0]["errors"])
                    await self.start(client, profile, status=409)
                    live = await self.profile(client, enabled=True, dry_run=False, **missing)
                    token = (await self.request(client, "POST", f"/profiles/{live['id']}/simulate"))["approval_token"]
                    await self.start(client, live, status=409, confirm_publish=True, confirm_recruiters=True,
                                     approval_token=token)
            async with self.sessions() as db:
                self.assertEqual(await db.scalar(select(func.count()).select_from(MailingRun)), 0)
            await self.request(client, "POST", "/profiles", 422, json=self.profile_body(max_groups_per_account=0))
            self.sender.assert_not_awaited()

    # 2. SpamBlock знімається лише підтвердженням оператора.
    async def test_spam_block_is_not_recovered_without_operator_confirmation(self):
        from coordinator_service import account_coordinator

        async with self.backend() as (client, _):
            await self.seed(client)
            self.sender.side_effect = PeerFloodError(request=None)
            _, run = await self.live(client, account_ids=[1])
            await self.request(client, "POST", "/coordinator/start", base="/api")
            await self.await_state(client, run, "failed")
            await self.request(client, "POST", "/coordinator/stop", base="/api")
            past = self.aware_now().replace(tzinfo=None) - timedelta(seconds=1)
            async with self.sessions() as db:
                await db.execute(update(CoordinatorRestriction).values(retry_at=past))
                await db.commit()
            check = AsyncMock(return_value={"connected": True})
            with patch("coordinator_service.check_telegram_account", check):
                await account_coordinator.recover_account(self.sessions)
            check.assert_not_awaited()
            async with self.sessions() as db:
                restriction = await db.scalar(select(CoordinatorRestriction))
            self.assertIsNone(restriction.recovered_at)
            account = next(item for item in await self.stats(client, "accounts") if item["account_id"] == 1)
            self.assertEqual((account["state"], account["reason"], account["needs_confirmation"]),
                             ("restricted", "spam_block", True))
            path = "/stats/accounts/1/confirm-recovery"
            await self.request(client, "POST", path, 422, json={})
            await self.request(client, "POST", "/stats/accounts/2/confirm-recovery", 409, json={"confirm": True})
            confirmed = await self.request(client, "POST", path, json={"confirm": True})
            self.assertIsNotNone(confirmed["recovered_at"])
            account = next(item for item in await self.stats(client, "accounts") if item["account_id"] == 1)
            self.assertEqual(account["state"], "active")
            await self.request(client, "POST", path, 409, json={"confirm": True})
            self.sender.assert_awaited_once()

    # Публікація в межах добового ліміту не враховує сама себе: ліміт 1 дозволяє рівно одну публікацію.
    async def test_daily_limit_allows_last_publication_within_limit(self):
        async with self.backend() as (client, _):
            await self.seed(client)
            allowed = []

            async def send(phone, chat_id, text, can_send, **_):
                allowed.append(await can_send())
                return 41 if allowed[-1] else None
            self.sender.side_effect = send
            _, run = await self.live(client, account_ids=[1], max_groups_per_account=1, daily_posts_per_account=1)
            await self.request(client, "POST", "/coordinator/start", base="/api")
            await self.await_state(client, run, "published")
            await self.request(client, "POST", "/coordinator/stop", base="/api")
            self.assertEqual(allowed, [True])
            account = next(item for item in await self.stats(client, "accounts") if item["account_id"] == 1)
            self.assertEqual(account["published_today"], 1)

    async def published_run(self, client, message_id=31):
        self.sender.side_effect = None
        self.sender.return_value = message_id
        _, run = await self.live(client)
        await self.request(client, "POST", "/coordinator/start", base="/api")
        await self.await_state(client, run, "published")
        await self.request(client, "POST", "/coordinator/stop", base="/api")
        return run

    # 3. Відсутнє повідомлення не стає «видаленим» без підтвердження; 4. перевірки завершуються після кампанії.
    async def test_checks_continue_after_campaign_and_never_confirm_deletion_alone(self):
        async with self.backend() as (client, _):
            await self.seed(client)
            run = await self.published_run(client)
            self.assertEqual((await self.request(client, "GET", f"/runs/{run['id']}"))["status"], "completed")
            later = self.aware_now().replace(tzinfo=None) + timedelta(hours=2)
            with patch("telegram_service.recruiting_publication_is_missing", AsyncMock(return_value=True)) as probe:
                for _ in range(4):
                    await check_publication(self.sessions, instant=later)
            self.assertEqual(probe.await_count, 2)
            async with self.sessions() as db:
                slot = await db.scalar(select(MailingSlot))
            self.assertEqual((slot.check_state, slot.check_after, slot.deleted_confirmed_at), ("absent", None, None))
            row = (await self.stats(client, "publications"))["rows"][0]
            self.assertEqual(row["state"], "absent")

    async def test_overdue_checks_finish_without_telegram_when_automation_is_off(self):
        async with self.backend() as (client, _):
            await self.seed(client)
            await self.published_run(client)
            async with self.sessions() as db:
                await db.execute(update(AutomationControl).values(enabled=False))
                await db.commit()
            much_later = self.aware_now().replace(tzinfo=None) + timedelta(hours=80)
            with patch("telegram_service.recruiting_publication_is_missing", AsyncMock()) as probe:
                self.assertFalse(await check_publication(self.sessions, instant=much_later))
            probe.assert_not_awaited()
            async with self.sessions() as db:
                slot = await db.scalar(select(MailingSlot))
            self.assertEqual((slot.check_state, slot.check_after, slot.deleted_confirmed_at), ("unverifiable", None, None))
            async with self.sessions() as db:
                await db.execute(update(MailingSlot).values(check_state="present", check_after=much_later))
                await db.commit()
            await finish_overdue_checks(self.sessions, much_later + timedelta(hours=80))
            async with self.sessions() as db:
                slot = await db.scalar(select(MailingSlot))
            self.assertEqual((slot.check_state, slot.check_after), ("present", None))

    # 5. Заборона реклами в правилах діє і в реальному режимі.
    async def test_ads_prohibition_blocks_live_start_and_live_execution(self):
        async with self.backend() as (client, _):
            await self.seed(client)
            async with self.sessions() as db:
                await db.execute(update(RecruitingSourcePolicy).values(rules="Реклама заборонена"))
                await db.commit()
            live = await self.profile(client, enabled=True, dry_run=False)
            preview = await self.request(client, "POST", f"/profiles/{live['id']}/simulate")
            self.assertIn("ads_forbidden", preview["sources"][0]["errors"])
            await self.start(client, live, status=409, confirm_publish=True, confirm_recruiters=True,
                             approval_token=preview["approval_token"])
            async with self.sessions() as db:
                await db.execute(update(RecruitingSourcePolicy).values(rules="Synthetic permission"))
                await db.commit()
            _, run = await self.live(client)
            async with self.sessions() as db:
                # Правила змінено без зміни редакції: виконання все одно має їх застосувати.
                await db.execute(update(RecruitingSourcePolicy).values(rules="Без реклами"))
                await db.commit()
            await self.request(client, "POST", "/coordinator/start", base="/api")
            await self.await_state(client, run, "failed")
            await self.request(client, "POST", "/coordinator/stop", base="/api")
            row = (await self.stats(client, "publications"))["rows"][0]
            self.assertEqual((row["state"], row["reason"], row["category"]), ("forbidden", "ads_forbidden", "rejected"))
            self.sender.assert_not_awaited()

    # 6. Унікальні групи, відсоток успіху та експорт без дублікатів.
    async def test_unique_groups_success_rate_and_exports_without_duplicates(self):
        async with self.backend() as (client, _):
            await self.seed(client)
            groups = [-30001, -30002, -30003]
            await self.add_groups(groups, (1, 2))
            replies = iter([101, PeerFloodError(request=None), 103])

            async def send(*args, **kwargs):
                value = next(replies)
                if isinstance(value, Exception):
                    raise value
                return value
            self.sender.side_effect = send
            template = self.template
            extra = {"chat_id": CHAT, "vacancy_id": await self.second_vacancy(client), "template_id": template,
                     "scheduled_at": (self.aware_now() + timedelta(minutes=70)).isoformat()}
            profile = await self.profile(client, enabled=True, dry_run=False, account_ids=[1, 2],
                                         chat_ids=[CHAT, *groups], extra_materials=[extra],
                                         max_groups_per_account=2, daily_posts_per_account=10)
            preview = await self.request(client, "POST", f"/profiles/{profile['id']}/simulate")
            self.assertTrue(preview["eligible"], preview)
            reserve = [item["chat_id"] for item in preview["reserve"]]
            self.assertEqual(len(reserve), 0)
            await self.request(client, "PUT", f"/profiles/{profile['id']}", json=self.profile_body(
                enabled=True, dry_run=False, account_ids=[1, 2], chat_ids=[CHAT, *groups], extra_materials=[extra],
                max_groups_per_account=1, daily_posts_per_account=10))
            preview = await self.request(client, "POST", f"/profiles/{profile['id']}/simulate")
            self.assertEqual(len(preview["reserve"]), 2)
            run = await self.start(client, profile, confirm_publish=True, confirm_recruiters=True,
                                   approval_token=preview["approval_token"], approved_materials=[
                                       source["material_token"] for source in preview["sources"]])
            async with self.sessions() as db:
                await db.execute(update(PublicationPlan).where(PublicationPlan.vacancy_id == self.vacancy).values(
                    scheduled_at=self.aware_now().replace(tzinfo=None) - timedelta(seconds=1)))
                await db.commit()
            summary = await self.stats(client, "summary", run_id=run["id"])
            # 4 унікальні групи: 2 закріплені (CHAT має два матеріали) і 2 у резерві.
            self.assertEqual((summary["groups"], summary["states"]["reserve"]), (4, 2))
            blocked_chat = preview["reserve"][0]["chat_id"]
            narrowed = await self.stats(client, "summary", run_id=run["id"], chat_id=blocked_chat)
            self.assertEqual((narrowed["groups"], narrowed["states"]["reserve"]), (1, 1))
            no_reserve = await self.stats(client, "publications", run_id=run["id"], account_id=2, state="reserve")
            self.assertEqual(no_reserve["total"], 0)
            exported = await client.get(ROOT + "/stats/export", params={
                "kind": "all", "format": "csv", "state": "reserve", "chat_id": blocked_chat,
            })
            records = list(csv.DictReader(io.StringIO(exported.text.lstrip("﻿"))))
            self.assertEqual([(row["chat_id"], row["state"]) for row in records], [(str(blocked_chat), "reserve")])
            await self.request(client, "POST", "/coordinator/start", base="/api")
            async with asyncio.timeout(15):
                while (await self.stats(client, "summary", run_id=run["id"]))["attempted"] < 2:
                    await asyncio.sleep(0.05)
            await self.request(client, "POST", "/coordinator/stop", base="/api")
            summary = await self.stats(client, "summary", run_id=run["id"])
            self.assertEqual(summary["groups"], 4)
            self.assertEqual((summary["successful"], summary["attempted"]), (1, 2))
            self.assertEqual(summary["success_rate"], 50.0)
            rows = list(csv.DictReader(io.StringIO((await client.get(ROOT + "/stats/export", params={
                "kind": "all", "format": "csv"})).text.lstrip("﻿"))))
            self.assertEqual(len({row["plan_id"] for row in rows}), len(rows))
            self.assertEqual(len(rows), 3)
            for kind in ("successful", "unchecked"):
                lines = (await client.get(ROOT + "/stats/export", params={"kind": kind, "format": "txt"})).text.split()
                self.assertEqual(len(lines), len(set(lines)), kind)
            selected = (await client.get(ROOT + "/stats/export", params={
                "kind": "selected", "format": "txt", "chat_ids": [CHAT, CHAT, groups[0]]})).text.split()
            self.assertEqual(sorted(selected), sorted(["https://t.me/fixture_group", f"https://t.me/g{abs(groups[0])}"]))

    async def second_vacancy(self, client):
        vacancy = await self.request(client, "POST", "/vacancies", 201, base="/api", json={
            "title": "Welder", "country": "Poland", "description": "Synthetic vacancy",
            "source": "urn:test:chat-mailings:second", "valid_until": "2099-12-31",
        })
        await self.request(client, "POST", f"/vacancies/{vacancy['id']}/verify", base="/api")
        return vacancy["id"]

    # 7. Симуляція: 20 акаунтів і 500 груп (5 кампаній по 100 груп — межа однієї кампанії).
    async def test_twenty_accounts_and_five_hundred_groups(self):
        async with self.backend() as (client, _):
            await self.seed(client, 20)
            groups = [CHAT, *range(-40001, -40500, -1)]
            await self.add_groups(groups[1:], range(1, 21))
            self.assertEqual(len(set(groups)), 500)
            sent = []

            async def send(phone, chat_id, text, can_send, **_):
                self.assertTrue(await can_send())
                sent.append((phone, chat_id))
                return len(sent)
            self.sender.side_effect = send
            runs = []
            for index in range(5):
                chats = groups[index * 100:(index + 1) * 100]
                profile = await self.profile(client, name=f"Кампанія {index + 1}", enabled=True, dry_run=False,
                                             account_ids=list(range(1, 21)), chat_ids=chats,
                                             max_groups_per_account=4, daily_posts_per_account=20)
                started = time.perf_counter()
                preview = await self.request(client, "POST", f"/profiles/{profile['id']}/simulate")
                self.assertLess(time.perf_counter() - started, 30)
                self.assertTrue(preview["eligible"], [s["errors"] for s in preview["sources"] if s["errors"]][:3])
                pinned = [s["assigned_account_id"] for s in preview["sources"] if not s["reserve"]]
                self.assertEqual(len(pinned), 80)
                self.assertEqual({account: pinned.count(account) for account in set(pinned)},
                                 {account: 4 for account in range(1, 21)})
                self.assertEqual(len(preview["reserve"]), 20)
                runs.append(await self.start(client, profile, confirm_publish=True, confirm_recruiters=True,
                                             approval_token=preview["approval_token"]))
            for run in runs:
                await self.make_due(run["id"])
            await self.request(client, "POST", "/coordinator/start", base="/api")
            async with asyncio.timeout(900):
                while len(sent) < 400:
                    await asyncio.sleep(0.5)
                while True:
                    states = (await self.stats(client, "summary"))["states"]
                    if states["planned"] + states["processing"] == 0:
                        break
                    await asyncio.sleep(0.5)
            await self.request(client, "POST", "/coordinator/stop", base="/api")
            self.assertEqual(len(sent), 400)
            self.assertEqual(len({chat for _, chat in sent}), 400)
            async with self.sessions() as db:
                pinned = {(row.run_id, row.chat_id): row.account_id for row in await db.scalars(select(MailingAssignment))}
                plans = list(await db.execute(select(PublicationPlan.chat_id, PublicationPlan.account_id, MailingSlot.run_id)
                                              .join(MailingSlot, MailingSlot.plan_id == PublicationPlan.id)))
            self.assertEqual(len(pinned), 500)
            self.assertEqual(sum(account is None for account in pinned.values()), 100)
            self.assertTrue(all(pinned[(run_id, chat)] == account for chat, account, run_id in plans))
            started = time.perf_counter()
            summary = await self.stats(client, "summary")
            accounts = await self.stats(client, "accounts")
            page = await self.stats(client, "publications", limit=200, sort="account")
            self.assertLess(time.perf_counter() - started, 10)
            self.assertEqual((summary["groups"], summary["successful"], summary["states"]["reserve"]), (500, 400, 100))
            self.assertEqual(summary["success_rate"], 100.0)
            self.assertEqual(summary["accounts"], {"active": 20, "restricted": 0})
            self.assertTrue(all(item["published_today"] == 20 for item in accounts))
            self.assertEqual((page["total"], len(page["rows"])), (400, 200))
            lines = (await client.get(ROOT + "/stats/export", params={"kind": "successful", "format": "txt"})).text.split()
            self.assertEqual((len(lines), len(set(lines))), (400, 400))
            rows = list(csv.DictReader(io.StringIO((await client.get(ROOT + "/stats/export", params={
                "kind": "all", "format": "csv"})).text.lstrip("﻿"))))
            self.assertEqual((len(rows), len({row["plan_id"] for row in rows})), (400, 400))
            reserve = await self.stats(client, "publications", state="reserve", limit=200)
            self.assertEqual(reserve["total"], 100)


if __name__ == "__main__":
    unittest.main()
