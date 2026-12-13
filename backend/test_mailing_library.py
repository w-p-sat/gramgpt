import unittest
from datetime import date, timedelta

from sqlalchemy import select

from mailing_library import LIBRARY_SOURCE
from models import PublicationPlan, TelegramAccountChat, TelegramChat, Vacancy
from test_mailing_api import CHAT, MailingAPITests

UNAPPROVED = -1234568
# Фікстури MailingAPITests без його власних тестів.
Fixtures = type("Fixtures", (MailingAPITests,), {
    name: None for name in dir(MailingAPITests) if name.startswith("test_")})


class MailingLibraryTests(Fixtures):
    """Кампанія лише з готовими матеріалами: без вакансії й шаблону з каталогу."""

    def library_body(self, materials, **changes):
        return self.profile_body(vacancy_id=None, template_id=None, library_materials=materials,
                                 material_selection="ordered", **changes)

    async def add_unapproved_group(self):
        now = self.aware_now().replace(tzinfo=None)
        async with self.sessions() as db:
            db.add(TelegramChat(telegram_chat_id=UNAPPROVED, title="Група без погодження",
                                chat_type="supergroup", observed_at=now))
            await db.flush()
            db.add(TelegramAccountChat(account_id=2, telegram_chat_id=UNAPPROVED, active=True,
                                       rights={"can_read": True, "can_send_text": True}, last_seen_at=now))
            await db.commit()

    async def test_library_material_verified_in_place_runs_without_catalog_vacancy(self):
        async with self.backend() as (client, _):
            await self.seed(client)
            await self.add_unapproved_group()
            until = (date.today() + timedelta(days=30)).isoformat()
            material = {"id": "c" * 32, "name": "CHRZĄSTOWICE UA", "text": "Шукаємо працівників на склад"}
            body = self.library_body([material], chat_ids=[CHAT, UNAPPROVED], enabled=True)
            profile = await self.request(client, "POST", "/profiles", 201, json=body)
            self.assertIsNone(profile["vacancy_id"])

            # Без підтвердження актуальності й без вакансії кампанії матеріал не публікується.
            stale = await self.request(client, "POST", f"/profiles/{profile['id']}/simulate")
            self.assertNotIn("missing_fields", stale)
            self.assertFalse(stale["eligible"])
            source = next(item for item in stale["sources"] if item["chat_id"] == CHAT)
            self.assertIn("material_stale", source["errors"])

            # Підтвердження в самій бібліотеці: сервер ставить власний час перевірки.
            confirmed = {**material, "valid_until": until, "verified_at": "2000-01-01T00:00:00+00:00"}
            profile = await self.request(client, "PUT", f"/profiles/{profile['id']}",
                                         json={**body, "library_materials": [confirmed]})
            stamp = profile["library_materials"][0]["verified_at"]
            self.assertFalse(stamp.startswith("2000"))
            catalog = await self.request(client, "GET", "/vacancies", base="/api")
            self.assertFalse(any(item["source"].startswith(LIBRARY_SOURCE) for item in catalog))
            templates = await self.request(client, "GET", "/publication-templates", base="/api")
            self.assertEqual([item["id"] for item in templates], [self.template])

            simulated = await self.request(client, "POST", f"/profiles/{profile['id']}/simulate")
            self.assertTrue(simulated["eligible"], simulated)
            ready = next(item for item in simulated["sources"] if item["chat_id"] == CHAT)
            self.assertEqual(ready["errors"], [])
            self.assertEqual(ready["library_material"]["id"], material["id"])
            # Група без погодження лишається в резерві з причиною, а не блокує кампанію.
            reserve = {item["chat_id"]: item["reason"] for item in simulated["reserve"]}
            self.assertEqual(reserve, {UNAPPROVED: "source_not_approved"})

            run = await self.start(client, profile)
            self.assertEqual(run["status"], "running")
            async with self.sessions() as db:
                plan = await db.scalar(select(PublicationPlan).where(PublicationPlan.chat_id == CHAT))
                vacancy = await db.get(Vacancy, plan.vacancy_id)
                self.assertEqual(vacancy.source, LIBRARY_SOURCE + material["id"])
                self.assertEqual((vacancy.status, vacancy.valid_until.isoformat()), ("verified", until))
                self.assertIsNone(await db.scalar(select(PublicationPlan).where(PublicationPlan.chat_id == UNAPPROVED)))
            self.sender.assert_not_awaited()

            # Зміна тексту без нового підтвердження знімає позначку актуальності.
            await self.request(client, "POST", f"/runs/{run['id']}/stop")
            edited = {**confirmed, "text": "Новий текст оголошення", "verified_at": stamp}
            profile = await self.request(client, "PUT", f"/profiles/{profile['id']}",
                                         json={**body, "library_materials": [edited]})
            self.assertIsNone(profile["library_materials"][0]["verified_at"])

            # Строк дії раніше дати публікації — матеріал не використовується.
            expired = {**edited, "valid_until": date.today().isoformat(), "verified_at": "2000-01-01T00:00:00+00:00"}
            later = (self.aware_now() + timedelta(days=2)).isoformat()
            profile = await self.request(client, "PUT", f"/profiles/{profile['id']}",
                                         json={**body, "library_materials": [expired], "scheduled_at": later})
            self.assertIsNotNone(profile["library_materials"][0]["verified_at"])
            late = await self.request(client, "POST", f"/profiles/{profile['id']}/simulate")
            self.assertIn("material_stale", next(item for item in late["sources"] if item["chat_id"] == CHAT)["errors"])

    async def test_unknown_group_language_reserved_unless_operator_chooses_language(self):
        async with self.backend() as (client, _):
            await self.seed(client)
            until = (date.today() + timedelta(days=30)).isoformat()
            stamp = "2026-01-01T00:00:00+00:00"
            materials = [
                {"id": "e" * 32, "name": "UA", "text": "Шукаємо працівників на склад, пропонуємо житло",
                 "valid_until": until, "verified_at": stamp},
                {"id": "f" * 32, "name": "RU", "text": "Ищем сотрудников на склад, предлагаем жилье",
                 "valid_until": until, "verified_at": stamp},
            ]
            body = self.library_body(materials, enabled=True, auto_publication_language=True)
            profile = await self.request(client, "POST", "/profiles", 201, json=body)
            reserved = await self.request(client, "POST", f"/profiles/{profile['id']}/simulate")
            self.assertEqual(reserved["reserve"], [{"chat_id": CHAT, "reason": "group_language_unknown"}])
            profile = await self.request(client, "PUT", f"/profiles/{profile['id']}",
                                         json={**body, "library_materials": profile["library_materials"],
                                               "unknown_group_language": "ru"})
            chosen = await self.request(client, "POST", f"/profiles/{profile['id']}/simulate")
            self.assertTrue(chosen["eligible"], chosen)
            self.assertEqual(chosen["sources"][0]["library_material"]["name"], "RU")
            self.sender.assert_not_awaited()

    async def test_confirmation_requires_current_date(self):
        async with self.backend() as (client, _):
            await self.seed(client)
            past = {"id": "d" * 32, "name": "Старий", "text": "Текст", "verified_at": "2026-01-01T00:00:00+00:00",
                    "valid_until": (date.today() - timedelta(days=1)).isoformat()}
            profile = await self.request(client, "POST", "/profiles", 201, json=self.library_body([past]))
            self.assertIsNone(profile["library_materials"][0]["verified_at"])
            missing = {**past, "valid_until": None}
            await self.request(client, "POST", "/profiles", 422, json=self.library_body([missing]))


del MailingAPITests, Fixtures

if __name__ == "__main__":
    unittest.main()
