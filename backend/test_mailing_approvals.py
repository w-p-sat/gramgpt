import unittest

from mailing_models import MailingExcludedGroup, MailingGroupCategory, MailingSourceApproval
from models import RecruitingSourcePolicy, TelegramAccountChat, TelegramChat, TelegramSourcePermission
from test_mailing_api import CHAT, MailingAPITests

NEW, EXCLUDED, REJECTED, ADS = -30001, -30002, -30003, -30004
# Фікстури MailingAPITests без його власних тестів.
Fixtures = type("Fixtures", (MailingAPITests,), {
    name: None for name in dir(MailingAPITests) if name.startswith("test_")})


class MailingBulkApprovalTests(Fixtures):
    """Одне підтвердження оператора для вибраних груп замість окремого погодження кожної."""

    async def add_groups(self):
        now = self.aware_now().replace(tzinfo=None)
        async with self.sessions() as db:
            db.add_all(TelegramChat(telegram_chat_id=chat_id, title=f"Група {chat_id}", chat_type="supergroup",
                                    observed_at=now) for chat_id in (NEW, EXCLUDED, REJECTED, ADS))
            await db.flush()
            db.add_all(TelegramAccountChat(account_id=2, telegram_chat_id=chat_id, active=True,
                                           rights={"can_read": True, "can_send_text": True}, last_seen_at=now)
                       for chat_id in (NEW, EXCLUDED, REJECTED, ADS))
            db.add(MailingExcludedGroup(chat_id=EXCLUDED, reason="manual", created_at=now))
            db.add(MailingGroupCategory(chat_id=REJECTED, category="rejected", manual=True, reason="manual", updated_at=now))
            db.add(RecruitingSourcePolicy(telegram_chat_id=ADS, rules="Реклама заборонена", timezone="Europe/Kyiv",
                                          max_posts_per_day=1, updated_at=now))
            await db.commit()

    async def test_one_confirmation_approves_selected_groups_and_keeps_other_checks(self):
        groups = [CHAT, NEW, EXCLUDED, REJECTED, ADS, -22]
        async with self.backend() as (client, _):
            await self.seed(client, approve=False)
            await self.add_groups()
            params = {"chat_ids": groups}
            before = await self.request(client, "GET", "/sources/approval-summary", params=params)
            self.assertEqual((before["approved"], before["pending"]), (0, 2))
            self.assertEqual(before["blocked"], {"source_excluded": 1, "source_rejected": 1, "ads_forbidden": 1,
                                                 "not_group": 1})

            # Без явного підтвердження оператора нічого не погоджується.
            await self.request(client, "POST", "/sources/approvals", 422, json={"chat_ids": groups})
            await self.request(client, "POST", "/sources/approvals", 422,
                               json={"chat_ids": groups, "confirm_rules_allow_vacancies": False})
            self.assertEqual((await self.request(client, "GET", "/sources/approval-summary", params=params))["approved"], 0)

            result = await self.request(client, "POST", "/sources/approvals", json={
                "chat_ids": groups, "confirm_rules_allow_vacancies": True})
            self.assertEqual((result["newly_approved"], result["approved"], result["pending"]), (2, 2, 0))
            self.assertEqual(result["blocked"], before["blocked"])
            async with self.sessions() as db:
                # Наявні правила групи не перезаписуються, нові фіксують ручну перевірку оператора.
                self.assertEqual((await db.get(RecruitingSourcePolicy, CHAT)).rules, self.policy_data["rules"])
                self.assertIn("вручну перевірив", (await db.get(RecruitingSourcePolicy, NEW)).rules)
                for chat_id in (CHAT, NEW):
                    approval = await db.get(MailingSourceApproval, chat_id)
                    self.assertTrue(approval.enabled)
                    self.assertFalse(approval.allow_photo)
                    self.assertEqual(approval.min_interval_minutes, 60)
                    self.assertTrue((await db.get(TelegramSourcePermission, (chat_id, "recruiting_publication"))).allowed)
                for chat_id in (EXCLUDED, REJECTED, ADS):
                    self.assertIsNone(await db.get(MailingSourceApproval, chat_id))
                self.assertEqual((await db.get(RecruitingSourcePolicy, ADS)).rules, "Реклама заборонена")

            # Повторна дія не змінює вже погоджені групи.
            again = await self.request(client, "POST", "/sources/approvals", json={
                "chat_ids": groups, "confirm_rules_allow_vacancies": True})
            self.assertEqual(again["newly_approved"], 0)

            # Симуляція: погоджені групи готові, решта лишається в резерві з причиною.
            profile = await self.profile(client, enabled=True, chat_ids=[CHAT, NEW, EXCLUDED, REJECTED, ADS])
            simulated = await self.request(client, "POST", f"/profiles/{profile['id']}/simulate")
            self.assertTrue(simulated["eligible"], simulated)
            ready = {item["chat_id"] for item in simulated["sources"] if not item["errors"]}
            self.assertEqual(ready, {CHAT, NEW})
            reserve = {item["chat_id"]: item["reason"] for item in simulated["reserve"]}
            self.assertEqual(reserve, {EXCLUDED: "source_excluded", REJECTED: "source_rejected", ADS: "ads_forbidden"})
            self.sender.assert_not_awaited()

    async def test_bulk_confirmation_keeps_existing_group_settings(self):
        async with self.backend() as (client, _):
            await self.seed(client)
            async with self.sessions() as db:
                approval = await db.get(MailingSourceApproval, CHAT)
                approval.enabled, approval.min_interval_minutes = False, 180
                await db.commit()
            await self.request(client, "POST", "/sources/approvals", json={
                "chat_ids": [CHAT], "confirm_rules_allow_vacancies": True})
            async with self.sessions() as db:
                approval = await db.get(MailingSourceApproval, CHAT)
                # Інтервал і дозволи вкладень, задані для групи раніше, зберігаються.
                self.assertEqual((approval.enabled, approval.min_interval_minutes, approval.allow_photo,
                                  approval.allow_video), (True, 180, True, True))
            self.sender.assert_not_awaited()


del MailingAPITests, Fixtures


if __name__ == "__main__":
    unittest.main()
