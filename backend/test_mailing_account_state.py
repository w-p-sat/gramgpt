import unittest
from datetime import datetime, timedelta

from sqlalchemy import select, update

from mailing_account_state import kyiv_midnight
from mailing_models import MailingSlot
from models import (
    CoordinatorRestriction, CoordinatorTask, PublicationPlan, TelegramAccountChat, TelegramChatSyncState,
)
from test_mailing_api import CHAT, MailingAPITests

Fixtures = type("Fixtures", (MailingAPITests,), {
    name: None for name in dir(MailingAPITests) if name.startswith("test_")})
del MailingAPITests


def copy(row, **changes):
    values = {column.key: getattr(row, column.key) for column in row.__table__.columns}
    return type(row)(**{**values, **changes})


class MailingAccountStateTests(Fixtures):
    def test_today_starts_at_kyiv_midnight(self):
        self.assertEqual(kyiv_midnight(datetime(2026, 7, 1, 22, 30)), datetime(2026, 7, 1, 21))
        self.assertEqual(kyiv_midnight(datetime(2026, 12, 21, 21, 59)), datetime(2026, 12, 20, 22))

    async def overview(self, client):
        return await self.request(client, "GET", f"/accounts/overview?chat_ids={CHAT}&chat_ids=-999")

    async def test_overview_counts_only_real_attempts_and_reports_current_work(self):
        async with self.backend() as (client, _):
            await self.seed(client)
            empty = (await self.request(client, "GET", "/accounts/overview"))["1"]
            self.assertEqual((empty["groups"], empty["selected"], empty["published"], empty["failed"]), (1, 0, 0, 0))
            self.assertIsNone(empty["running"])
            self.assertIsNone(empty["synced_at"], "без синхронізації час не вигадується")
            await self.live(client)
            now = self.aware_now().replace(tzinfo=None)
            row = (await self.overview(client))["2"]
            self.assertEqual((row["planned"], row["selected"], row["published"]), (1, 1, 0))
            self.assertIsNotNone(row["next_publication_at"])
            async with self.sessions() as db:
                plan = await db.scalar(select(PublicationPlan))
                slot = await db.scalar(select(MailingSlot))
                failed = [("spam_block", now, False), ("spam_block", now, False), ("posting_forbidden", now, False),
                          ("not_sent_expired", None, False), ("spam_block", now, True)]
                for reason, started, dry_run in failed:
                    item = copy(plan, id=None, status="failed", dry_run=dry_run, account_id=2, started_at=started,
                                finished_at=now)
                    db.add(item)
                    await db.flush()
                    db.add(copy(slot, plan_id=item.id, failure_reason=reason))
                await db.execute(update(PublicationPlan).where(PublicationPlan.id == plan.id).values(
                    status="published", dry_run=False, account_id=2, started_at=now, finished_at=now))
                db.add(CoordinatorTask(task_type="publication", module="publication", status="running", priority=1,
                                       account_id=2, chat_id=CHAT, created_at=now, started_at=now))
                db.add(CoordinatorTask(task_type="sync", status="pending", priority=1, account_id=1, created_at=now))
                db.add(TelegramChatSyncState(account_id=2, started_at=now, last_synced_at=now))
                await db.execute(update(TelegramAccountChat).where(TelegramAccountChat.account_id == 1).values(active=False))
                await db.commit()
                plan_id = plan.id
            rows = await self.overview(client)
            row = rows["2"]
            self.assertEqual((row["published"], row["published_today"], row["failed"], row["review"], row["planned"]),
                             (1, 1, 3, 0, 0), "симуляції й пропуски без спроби не є невдалими публікаціями")
            self.assertEqual((row["running"]["title"], row["running"]["chat"]), ("Розсилка по чатах", f"Fixture {CHAT}"))
            self.assertIsNotNone(row["synced_at"])
            self.assertEqual((rows["1"]["pending"], rows["1"]["groups"], rows["1"]["selected"]), (1, 0, 0))
            async with self.sessions() as db:
                await db.execute(update(PublicationPlan).where(PublicationPlan.id == plan_id).values(
                    finished_at=now - timedelta(days=2)))
                await db.commit()
            row = (await self.overview(client))["2"]
            self.assertEqual((row["published"], row["published_today"]), (1, 0))
            await self.request(client, "GET", "/accounts/overview?chat_ids=5", 422)

    async def test_details_never_present_internal_hold_as_telegram_end_time(self):
        async with self.backend() as (client, _):
            await self.seed(client)
            now = self.aware_now().replace(tzinfo=None)
            later = now + timedelta(hours=5)
            async with self.sessions() as db:
                for scope, operation, reason, until, recovered in (
                        ("account", "", "rate_limit", later, None), ("account", "publication", "spam_block", later, None),
                        ("account", "old", "rate_limit", now - timedelta(hours=1), None),
                        ("account", "done", "spam_block", later, now), ("mailing_join", "", "flood_wait", later, None)):
                    db.add(CoordinatorRestriction(scope=scope, subject_id=2, operation=operation, reason=reason,
                                                  retry_at=until, recovered_at=recovered))
                await db.commit()
            data = await self.request(client, "GET", "/accounts/2/state")
            self.assertEqual([(row["scope"], row["reason"], row["until"] is None, row["needs_confirmation"])
                              for row in data["restrictions"]],
                             [("account", "rate_limit", False, False), ("account", "spam_block", True, True),
                              ("mailing_join", "flood_wait", False, False)])
            self.assertEqual(data["failures"], [])
            self.assertEqual((await self.request(client, "GET", "/accounts/1/state"))["restrictions"], [])
            await self.request(client, "GET", "/accounts/99/state", 404)

    async def test_details_group_failures_by_reason(self):
        async with self.backend() as (client, _):
            await self.seed(client)
            await self.live(client)
            now = self.aware_now().replace(tzinfo=None)
            async with self.sessions() as db:
                plan, slot = await db.scalar(select(PublicationPlan)), await db.scalar(select(MailingSlot))
                for reason in ("write_forbidden", "write_forbidden", "timeout"):
                    item = copy(plan, id=None, status="failed", dry_run=False, account_id=2, started_at=now, finished_at=now)
                    db.add(item)
                    await db.flush()
                    db.add(copy(slot, plan_id=item.id, failure_reason=reason))
                await db.commit()
            data = await self.request(client, "GET", "/accounts/2/state")
            self.assertEqual({row["reason"]: row["count"] for row in data["failures"]}, {"write_forbidden": 2, "timeout": 1})
            self.assertEqual({row["chat_id"] for row in data["failures"]}, {CHAT})


if __name__ == "__main__":
    unittest.main()
