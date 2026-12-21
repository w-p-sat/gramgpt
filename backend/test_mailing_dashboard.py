import unittest
from datetime import datetime, timedelta

from sqlalchemy import select, update

from mailing_models import MailingPublicationMaterial, MailingRun, MailingSlot
from models import PublicationPlan, TelegramChat
from test_mailing_account_state import Fixtures as BaseFixtures, copy
from test_mailing_api import CHAT

Fixtures = BaseFixtures
del BaseFixtures
MATERIAL = "a" * 32
# 12.01.2026 23:30 UTC — у Києві вже 13 січня, 01:30.
NIGHT, NOON = datetime(2026, 1, 12, 23, 30), datetime(2026, 1, 15, 10, 0)


class MailingDashboardTests(Fixtures):
    async def get(self, client, query="", status=200):
        return await self.request(client, "GET", "/stats/dashboard" + query, status)

    async def fill(self, client):
        """Реальний запуск із відомими результатами та окремий тестовий запуск."""
        _, run = await self.live(client)
        async with self.sessions() as db:
            plan, slot = await db.scalar(select(PublicationPlan)), await db.scalar(select(MailingSlot))
            real = await db.get(MailingRun, run["id"])
            test = copy(real, id=None, dry_run=True, status="completed")
            db.add(test)
            # Одна вакансія має щонайбільше одну активну публікацію в групі, тому успіхи й звірка — у різних групах.
            for identity in (-31, -32, -33):
                db.add(TelegramChat(telegram_chat_id=identity, title=f"Група {-identity}", chat_type="supergroup", observed_at=NOON))
            await db.flush()
            free = iter((-31, -32, -33))
            for status, started, reason, account, run_id in (
                    ("published", NIGHT, None, 2, real.id), ("published", NOON, None, 1, real.id),
                    ("failed", NOON, "spam_block", 2, real.id), ("failed", None, "not_sent_expired", 2, real.id),
                    ("failed", None, None, 2, real.id), ("review", NOON, None, 2, real.id),
                    ("cancelled", None, None, 2, real.id), ("simulated", NOON, None, 2, test.id)):
                item = copy(plan, id=None, status=status, dry_run=run_id == test.id, account_id=account,
                            chat_id=next(free) if status in ("published", "review") else CHAT,
                            started_at=started, scheduled_at=started or NOON, finished_at=started)
                db.add(item)
                await db.flush()
                db.add(copy(slot, plan_id=item.id, run_id=run_id, failure_reason=reason))
                await db.flush()
                if status == "published":
                    db.add(MailingPublicationMaterial(plan_id=item.id, material_id=MATERIAL, name="Текст 1", body="Synthetic",
                                                      format="text"))
            await db.execute(update(PublicationPlan).where(PublicationPlan.id == plan.id).values(scheduled_at=NOON))
            await db.commit()
            return real.id, test.id

    async def test_empty_history_returns_no_invented_points(self):
        async with self.backend() as (client, _):
            await self.seed(client)
            data = await self.get(client)
            self.assertEqual((data["runs_total"], data["totals"]["processed"], data["days"], data["hours"]), (0, 0, [], []))
            self.assertIsNone(data["totals"]["success_rate"], "без спроб відсоток невідомий, а не нульовий")
            self.assertEqual((data["accounts"], data["runs"]), ({"total": 0, "rows": []}, []))
            options = await self.request(client, "GET", "/stats/dashboard/options")
            self.assertEqual(options, {"campaigns": [], "accounts": [], "groups": [], "materials": []})

    async def test_cards_charts_and_journals_share_one_snapshot(self):
        async with self.backend() as (client, _):
            await self.seed(client)
            real, test = await self.fill(client)
            data = await self.get(client)
            self.assertEqual((data["runs_total"], data["runs_test"], data["published_groups"]), (2, 1, 2))
            totals = data["totals"]
            self.assertEqual([totals[key] for key in ("published", "failed", "skipped", "review", "cancelled", "waiting",
                                                      "total", "processed", "success_rate")],
                             [2, 1, 2, 1, 1, 1, 8, 7, 50.0], "симуляція не є результатом")
            days = {row["day"]: row["published"] for row in data["days"]}
            self.assertEqual((days["2026-01-13"], days["2026-01-14"], days["2026-01-15"]), (1, 0, 1), "дні за Києвом")
            self.assertNotIn("2026-01-12", days)
            self.assertEqual([row["hour"] for row in data["hours"] if row["published"]], [1, 12])
            self.assertEqual({row["id"]: (row["name"], row["published"]) for row in data["accounts"]["rows"]},
                             {1: ("Recruiter 1", 1), 2: ("Recruiter 2", 1)})
            self.assertEqual([(row["id"], row["total"]) for row in data["groups"]["rows"]],
                             [(CHAT, 5), (-31, 1), (-32, 1), (-33, 1)])
            self.assertEqual({row["id"]: (row["name"], row["total"]) for row in data["materials"]["rows"]},
                             {None: (None, 6), MATERIAL: ("Текст 1", 2)})
            self.assertEqual(data["failure_reasons"], [{"reason": "spam_block", "count": 1}])
            self.assertEqual(data["skip_reasons"], [{"reason": None, "count": 1}, {"reason": "not_sent_expired", "count": 1}])
            self.assertEqual((data["errors"]["total"], [row["outcome"] for row in data["errors"]["rows"]]), (2, ["review", "failed"]))
            self.assertEqual({row["id"]: (row["dry_run"], row["total"], row["success_rate"]) for row in data["runs"]},
                             {real: (False, 8, 50.0), test: (True, 0, None)})
            for part in ("days", "hours"):
                for key in ("published", "failed", "review"):
                    self.assertEqual(sum(row[key] for row in data[part]), totals[key])
            for part in ("accounts", "groups", "materials"):
                self.assertEqual(sum(row["total"] for row in data[part]["rows"]), totals["total"])

    async def test_filters_change_every_part(self):
        async with self.backend() as (client, _):
            await self.seed(client)
            await self.fill(client)
            data = await self.get(client, "?date_from=2026-01-12T22:00:00Z&date_until=2026-01-13T22:00:00Z")
            self.assertEqual((data["totals"]["total"], data["days"]),
                             (1, [{"day": "2026-01-13", "published": 1, "failed": 0, "review": 0}]))
            data = await self.get(client, "?account_id=1")
            self.assertEqual((data["totals"]["total"], len(data["accounts"]["rows"]), data["runs_total"]), (1, 1, 1))
            self.assertEqual((data["failure_reasons"], data["errors"]["rows"]), ([], []))
            data = await self.get(client, f"?material_id={MATERIAL}")
            self.assertEqual((data["totals"]["total"], data["totals"]["success_rate"]), (2, 100.0))
            self.assertEqual((await self.get(client, f"?chat_id={CHAT}"))["totals"]["total"], 5)
            self.assertEqual((await self.get(client, "?chat_id=-999"))["runs_total"], 0)
            self.assertEqual((await self.get(client, "?profile_id=999"))["totals"]["total"], 0)
            await self.get(client, "?material_id=bad", 422)
            options = await self.request(client, "GET", "/stats/dashboard/options")
            self.assertEqual(options["materials"], [{"id": MATERIAL, "name": "Текст 1"}])
            self.assertEqual([item["name"] for item in options["accounts"]], ["Recruiter 1", "Recruiter 2"])
            self.assertEqual(([item["id"] for item in options["groups"]], options["campaigns"][0]["name"]),
                             ([CHAT, -31, -32, -33], "Fixture"))

    async def test_day_axis_covers_the_chosen_period_but_not_the_future(self):
        async with self.backend() as (client, _):
            await self.seed(client)
            await self.fill(client)
            now = self.aware_now().replace(tzinfo=None)
            async with self.sessions() as db:
                await db.execute(update(PublicationPlan).where(PublicationPlan.status == "published").values(started_at=now))
                await db.commit()
            since = (now - timedelta(days=6)).isoformat() + "Z"
            until = (now + timedelta(days=5)).isoformat() + "Z"
            days = (await self.get(client, f"?date_from={since}&date_until={until}"))["days"]
            self.assertEqual((len(days), days[-1]["published"], days[0]["published"]), (7, 2, 0))


if __name__ == "__main__":
    unittest.main()
