"""Темп кампанії: загальні та індивідуальні налаштування акаунтів, інтервали в годинах/хвилинах/секундах.

Усі сценарії використовують тимчасову SQLite та підмінний клієнт Telegram; реальних публікацій немає.
"""
import asyncio
import unittest
from datetime import datetime, timedelta
from uuid import uuid4

from sqlalchemy import select, update

import test_mailing_api as base
from mailing_groups import account_daily_allowed
from mailing_models import MailingSourceApproval
from mailing_preparation import plan_joins
from mailing_rules import snapshot_pace
from models import (
    PublicationPlan, RecruitingSourcePolicy, TelegramAccountChat, TelegramChat, TelegramSourcePermission,
)

CHAT = base.CHAT
A, B, C = -40001, -40002, -40003
HELPERS = ("make_queue", "backend", "request", "seed", "aware_now", "approve", "profile_body",
           "profile", "start", "make_due", "await_state", "live")


def full_day(weekday):
    # Два вікна покривають усю добу: звичайне та нічне до 00:00 наступного дня.
    return [{"weekday": weekday, "start": "00:00", "end": "23:59"},
            {"weekday": weekday, "start": "23:59", "end": "00:00"}]


class MailingPaceTests(unittest.IsolatedAsyncioTestCase):
    locals().update({name: base.MailingAPITests.__dict__[name] for name in HELPERS})

    async def asyncSetUp(self):
        await base.MailingAPITests.asyncSetUp(self)

    def now(self):
        return self.aware_now().replace(tzinfo=None)

    async def add_groups(self, members):
        """members — chat_id -> акаунти з членством і правом публікації."""
        now = self.now()
        async with self.sessions() as db:
            db.add_all(TelegramChat(telegram_chat_id=chat, title=f"Група {abs(chat)}", chat_type="supergroup",
                                    observed_at=now) for chat in members)
            await db.flush()
            db.add_all(TelegramAccountChat(account_id=account, telegram_chat_id=chat, active=True,
                                           rights={"can_read": True, "can_send_text": True}, last_seen_at=now)
                       for chat, accounts in members.items() for account in accounts)
            db.add_all(RecruitingSourcePolicy(telegram_chat_id=chat, rules="Synthetic permission", timezone="Europe/Kyiv",
                                              max_posts_per_day=2, updated_at=now) for chat in members)
            db.add_all(TelegramSourcePermission(telegram_chat_id=chat, operation="recruiting_publication", allowed=True)
                       for chat in members)
            db.add_all(MailingSourceApproval(chat_id=chat, revision=uuid4().hex, policy_updated_at=now, enabled=True,
                                             allow_photo=False, allow_video=False, min_interval_minutes=1, hours=None)
                       for chat in members)
            await db.commit()

    async def simulate(self, client, **changes):
        profile = await self.profile(client, **changes)
        preview = await self.request(client, "POST", f"/profiles/{profile['id']}/simulate")
        return profile, preview, {item["chat_id"]: item for item in preview["sources"]}

    async def test_interval_units_legacy_minutes_and_account_pace_round_trip(self):
        async with self.backend() as (client, _):
            await self.seed(client)
            legacy = await self.profile(client, min_interval_minutes=18, account_min_interval_minutes=4)
            self.assertEqual((legacy["min_interval_seconds"], legacy["account_min_interval_seconds"]), (1080, 240))
            self.assertEqual(legacy["account_pace"], {})
            hours = {"timezone": "Europe/Kyiv", "windows": [{"weekday": 0, "start": "09:00", "end": "18:00"}]}
            parts = await self.profile(client, account_ids=[1, 2],
                                       min_interval_seconds={"hours": 1, "minutes": 5, "seconds": 30},
                                       account_min_interval_seconds={"minutes": 1, "seconds": 30},
                                       account_pace={"2": {"interval_seconds": {"minutes": 90}, "hours": hours,
                                                           "max_groups": 3, "daily_posts": 4},
                                                     "1": {"max_groups": None}})
            self.assertEqual((parts["min_interval_seconds"], parts["min_interval_minutes"]), (3930, 66))
            self.assertEqual((parts["account_min_interval_seconds"], parts["account_min_interval_minutes"]), (90, 2))
            # Порожній запис акаунта 1 не зберігається: акаунт використовує загальні налаштування.
            self.assertEqual(parts["account_pace"], {"2": {"interval_seconds": 5400, "hours": hours,
                                                           "max_groups": 3, "daily_posts": 4}})
            stored = await self.request(client, "GET", f"/profiles/{parts['id']}")
            self.assertEqual(stored["account_pace"], parts["account_pace"])
            # Секунди мають пріоритет над застарілими хвилинами з того самого запиту.
            path = f"/profiles/{parts['id']}"
            updated = await self.request(client, "PUT", path, params={"revision": parts["revision"]},
                                         json=self.profile_body(account_ids=[1, 2], min_interval_minutes=500,
                                                                min_interval_seconds=75, account_pace={}))
            self.assertEqual((updated["min_interval_seconds"], updated["min_interval_minutes"]), (75, 2))
            self.assertEqual(updated["account_pace"], {})
            for invalid in ({"min_interval_seconds": 59}, {"account_min_interval_seconds": {"days": 1}},
                            {"account_min_interval_seconds": {"hours": -1}},
                            {"account_min_interval_seconds": 10080 * 60 + 1},
                            {"account_pace": {"9": {"max_groups": 1}}},
                            {"account_pace": {"2": {"daily_posts": 101}}}):
                with self.subTest(invalid=invalid):
                    await self.request(client, "POST", "/profiles", 422, json=self.profile_body(**invalid))
            self.sender.assert_not_awaited()

    async def test_account_limits_override_campaign_assignment(self):
        async with self.backend() as (client, _):
            await self.seed(client)
            await self.add_groups({A: (1, 2), B: (1, 2), C: (1, 2)})
            scope = {"account_ids": [1, 2], "chat_ids": [A, B, C]}
            _, preview, _ = await self.simulate(client, **scope, max_groups_per_account=1)
            self.assertEqual([item["reason"] for item in preview["reserve"]], ["account_group_limit"])
            _, preview, sources = await self.simulate(client, **scope, max_groups_per_account=1,
                                                      account_pace={"2": {"max_groups": 2}})
            self.assertEqual(preview["reserve"], [])
            self.assertEqual(sorted(item["assigned_account_id"] for item in sources.values()), [1, 2, 2])
            _, preview, _ = await self.simulate(client, **scope, daily_posts_per_account=1)
            self.assertEqual([item["reason"] for item in preview["reserve"]], ["account_daily_limit"])
            _, preview, _ = await self.simulate(client, **scope, daily_posts_per_account=1,
                                                account_pace={"1": {"daily_posts": 2}})
            self.assertEqual(preview["reserve"], [])
            self.assertTrue(preview["eligible"], preview)
            self.sender.assert_not_awaited()

    async def test_account_hours_replace_campaign_hours_without_bypassing_reserve(self):
        async with self.backend() as (client, _):
            await self.seed(client)
            await self.add_groups({A: (1, 2), B: (2,)})
            at = self.aware_now() + timedelta(minutes=10)
            covering = {"timezone": "UTC", "windows": full_day(at.weekday())}
            closed = {"timezone": "UTC", "windows": full_day((at.weekday() + 3) % 7)}
            scope = {"account_ids": [1, 2], "chat_ids": [A, B], "scheduled_at": at.isoformat()}
            _, preview, sources = await self.simulate(client, **scope, hours=covering,
                                                      account_pace={"2": {"hours": closed}})
            self.assertEqual(sources[A]["assigned_account_id"], 1)
            self.assertEqual({item["chat_id"]: item["reason"] for item in preview["reserve"]}, {B: "account_hours"})
            self.assertTrue(preview["eligible"], preview)
            _, preview, sources = await self.simulate(client, **scope, hours=closed,
                                                      account_pace={"1": {"hours": covering}})
            self.assertEqual(sources[A]["assigned_account_id"], 1)
            self.assertNotIn("outside_campaign_hours", sources[A]["errors"])
            self.assertEqual({item["chat_id"]: item["reason"] for item in preview["reserve"]}, {B: "account_hours"})
            # Без власних графіків закритий графік кампанії, як і раніше, блокує запуск.
            _, preview, sources = await self.simulate(client, **scope, hours=closed)
            self.assertIn("outside_campaign_hours", sources[A]["errors"])
            self.assertFalse(preview["eligible"])
            self.sender.assert_not_awaited()

    async def test_account_interval_override_in_simulation(self):
        async with self.backend() as (client, _):
            await self.seed(client)
            await self.add_groups({A: (2,), B: (2,)})
            first = self.aware_now() + timedelta(minutes=10)
            for gap, eligible in ((timedelta(minutes=4, seconds=59), False), (timedelta(minutes=5), True)):
                with self.subTest(gap=gap):
                    _, preview, sources = await self.simulate(
                        client, chat_ids=[A, B], scheduled_at=first.isoformat(), account_min_interval_seconds=0,
                        group_schedule={str(A): first.isoformat(), str(B): (first + gap).isoformat()},
                        account_pace={"2": {"interval_seconds": {"minutes": 5}}},
                    )
                    self.assertEqual(preview["eligible"], eligible, preview)
                    self.assertEqual("account_minimum_interval" in sources[B]["errors"], not eligible)
            # Спільний час старту: друга група акаунта отримує час із власним інтервалом акаунта.
            _, preview, sources = await self.simulate(
                client, chat_ids=[A, B], scheduled_at=first.isoformat(), account_min_interval_seconds=0,
                account_pace={"2": {"interval_seconds": {"minutes": 5}}},
            )
            self.assertTrue(preview["eligible"], preview)
            times = sorted(datetime.fromisoformat(sources[chat]["scheduled_at"]) for chat in (A, B))
            self.assertEqual(times, [first, first + timedelta(minutes=5)])
            self.sender.assert_not_awaited()

    async def test_coordinator_and_daily_limit_use_account_pace_from_run_snapshot(self):
        async with self.backend() as (client, _):
            await self.seed(client)
            await self.add_groups({A: (2,)})
            self.sender.side_effect = None
            self.sender.return_value = 42
            first = self.aware_now() + timedelta(minutes=10)
            runs = []
            for chat_id, when, pace in ((CHAT, first, {"interval_seconds": 300, "daily_posts": 1}),
                                        (A, first + timedelta(minutes=6), {"interval_seconds": 300})):
                profile = await self.profile(client, chat_ids=[chat_id], account_min_interval_seconds=0,
                                             account_pace={"2": pace}, enabled=True, dry_run=False,
                                             scheduled_at=when.isoformat())
                preview = await self.request(client, "POST", f"/profiles/{profile['id']}/simulate")
                self.assertTrue(preview["eligible"], preview)
                runs.append(await self.start(client, profile, confirm_publish=True, confirm_recruiters=True,
                                             approval_token=preview["approval_token"]))
            await self.make_due(runs[0]["id"])
            await self.request(client, "POST", "/coordinator/start", base="/api")
            await self.await_state(client, runs[0], "published")
            await self.make_due(runs[1]["id"])
            await asyncio.sleep(0.35)
            # Власний інтервал акаунта 5 хв ще не минув — координатор чекає, а не передає групу іншому акаунту.
            waiting = await self.request(client, "GET", f"/runs/{runs[1]['id']}")
            self.assertEqual(waiting["counts"], {"planned": 1})
            self.sender.assert_awaited_once()
            async with self.sessions() as db:
                now = self.now()
                # Добовий ліміт першого запуску для акаунта 2 — одна публікація, вона вже виконана.
                self.assertFalse(await db.scalar(select(account_daily_allowed(runs[0]["id"], 2, now))))
                self.assertTrue(await db.scalar(select(account_daily_allowed(runs[0]["id"], 1, now))))
                self.assertTrue(await db.scalar(select(account_daily_allowed(runs[1]["id"], 2, now))))
                await db.execute(update(PublicationPlan).where(PublicationPlan.chat_id == CHAT).values(
                    finished_at=now - timedelta(minutes=6),
                ))
                await db.commit()
            await self.await_state(client, runs[1], "published")
            self.assertEqual(self.sender.await_count, 2)

    def test_snapshot_pace_supports_legacy_and_individual_values(self):
        legacy = {"min_interval_minutes": 3, "account_min_interval_minutes": 4, "hours": None}
        self.assertEqual(snapshot_pace(legacy, 2), {"interval_seconds": 240, "group_interval_seconds": 180, "hours": None})
        hours = {"timezone": "UTC", "windows": full_day(0)}
        current = {"min_interval_seconds": 90, "account_min_interval_seconds": 30, "hours": None,
                   "account_pace": {"2": {"interval_seconds": 0, "hours": hours, "max_groups": None, "daily_posts": 2}}}
        self.assertEqual(snapshot_pace(current, 2), {"interval_seconds": 0, "group_interval_seconds": 90, "hours": hours})
        self.assertEqual(snapshot_pace(current, 1), {"interval_seconds": 30, "group_interval_seconds": 90, "hours": None})

    def test_join_plan_uses_individual_group_limit(self):
        def group(chat_id, members=()):
            return {"chat_id": chat_id, "status": "not_member", "approved": True, "username": f"g{abs(chat_id)}",
                    "source_reason": None,
                    "accounts": [{"account_id": account, "membership": "member"} for account in members]}
        groups = [group(-1, (1,)), group(-2), group(-3)]
        groups[0]["status"] = "member"
        plan_joins(groups, [1, 2], {}, {}, 1, group_limits={1: 3, 2: 1})
        self.assertEqual([item["join_account_id"] for item in groups[1:]], [2, 1])
        plan_joins(groups, [1, 2], {}, {}, 1)
        self.assertEqual([item["join_account_id"] for item in groups[1:]], [2, None])
        self.assertEqual(groups[2]["join_reason"], "account_group_limit")


if __name__ == "__main__":
    unittest.main()
