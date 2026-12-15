import asyncio
import csv
import io
import sqlite3
import struct
import unittest
import zlib
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch
from xml.etree import ElementTree
from zipfile import ZipFile

from sqlalchemy import event, func, select, update
from telethon.errors import FloodWaitError, SlowModeWaitError
from telethon.tl.types import Channel, ChatPhotoEmpty, DocumentAttributeSticker

import database
import test_classification_queue_api as fixtures
from backup_sqlite import restore
from mailing_models import MailingGroupCategory, MailingProfile, MailingPublicationMaterial, MailingRun, MailingSlot, MailingSourceApproval
from mailing_rules import MailingMaterialError, mailing_task_capacity
from models import (
    Candidate, CandidateInquiry, CoordinatorTask, PublicationDraft, PublicationPlan,
    TelegramAccount, TelegramAccountChat, TelegramChat, TelegramChatTopic, TelegramSourcePermission,
)
from publication_plans_api import publication_day_bounds
from parser_models import ParserMessage, ParserProfile, ParserRun, ParserRunMessage
from publication_service import run_publication_task
from telegram_service import DialogSyncError, PublicationNotSent, publish_recruiting_announcement


ROOT = "/api/chat-mailings"
CHAT = -10021


def png_fixture(pixel=b"\xff\xff\xff"):
    def chunk(tag, data):
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(b"\x00" + pixel)) + chunk(b"IEND", b""))


def mp4_fixture():
    def box(tag, data):
        return struct.pack(">I4s", len(data) + 8, tag) + data
    return box(b"ftyp", b"isom\x00\x00\x00\x00") + box(b"moov", box(b"mvhd", b"fixture")) + box(b"mdat", b"fixture")


class MailingAPITests(unittest.IsolatedAsyncioTestCase):
    async def test_language_cache_manual_override_matching_and_filtered_exports(self):
        async with self.backend() as (client, _):
            await self.seed(client)
            route = f"/sources/{CHAT}/language"
            await self.request(client, "POST", route + "/analyze", 409)
            now = self.aware_now().replace(tzinfo=None)
            async with self.sessions() as db:
                db.add(TelegramSourcePermission(telegram_chat_id=CHAT, operation="parser_read", allowed=True))
                parser = ParserProfile(name="Локальний тест джерела", options={})
                db.add(parser)
                await db.flush()
                run = ParserRun(profile_id=parser.id, options={}, status="completed", trigger="manual", created_at=now)
                db.add(run)
                await db.flush()
                for index, content in enumerate(("Шукаємо працівників, робота сьогодні", "Доброго дня, пропонуємо роботу")):
                    message = ParserMessage(chat_id=CHAT, message_id=index + 1, published_at=now, imported_at=now,
                                            kind="text", content=content, search_text=content, text_hash=str(index))
                    db.add(message)
                    await db.flush()
                    db.add(ParserRunMessage(run_id=run.id, record_id=message.id, expires_at=now + timedelta(days=1)))
                await db.commit()
            detected = await self.request(client, "POST", "/languages/materials", json={"texts": [
                "Шукаємо працівників сьогодні", "Ищем сотрудников, работа сегодня", "Szukamy pracowników, praca od zaraz",
                "42",
            ]})
            self.assertEqual(detected, ["uk", "ru", "pl", "unknown"])
            materials = [
                {"id": "a" * 32, "name": "Польський", "text": "Szukamy pracowników, oferujemy pracę"},
                {"id": "b" * 32, "name": "Український", "text": "Шукаємо працівників, пропонуємо роботу"},
            ]
            profile = await self.profile(client, enabled=True, auto_publication_language=True,
                                         mixed_group_language="pl", material_selection="ordered", library_materials=materials)
            simulation = f"/profiles/{profile['id']}/simulate"
            first = (await self.request(client, "POST", simulation))["sources"][0]
            self.assertEqual((first["group_language"], first["material_language"]), ("uk", "uk"))
            cached = await self.request(client, "GET", route)
            self.assertEqual((cached["language"], cached["samples"]), ("uk", 2))
            await self.request(client, "POST", simulation)
            self.assertEqual(await self.request(client, "GET", route), cached)
            await self.request(client, "PUT", route, json={"language": "mixed"})
            mixed = (await self.request(client, "POST", simulation))["sources"][0]
            self.assertEqual((mixed["group_language"], mixed["material_language"]), ("mixed", "pl"))
            await self.request(client, "PUT", route, json={"language": "ru"})
            unavailable = await self.request(client, "POST", simulation)
            self.assertFalse(unavailable["eligible"])
            self.assertEqual(unavailable["sources"][0]["reserve"], "material_language_unavailable")
            await self.request(client, "PUT", route, json={"language": None})
            async with self.sessions() as db:
                await db.execute(update(TelegramSourcePermission).where(
                    TelegramSourcePermission.telegram_chat_id == CHAT, TelegramSourcePermission.operation == "parser_read",
                ).values(allowed=False))
                await db.commit()
            unauthorized = await self.request(client, "POST", simulation)
            self.assertFalse(unauthorized["eligible"])
            self.assertEqual(unauthorized["sources"][0]["reserve"], "group_language_unknown")
            await self.request(client, "PUT", route, json={"language": "mixed"})
            await self.start(client, profile)
            rows = await self.request(client, "GET", "/stats/publications", params={
                "group_language": "mixed", "material_language": "pl",
            })
            self.assertEqual(rows["total"], 1)
            self.assertEqual(rows["rows"][0]["material_id"], materials[0]["id"])
            stats = await self.request(client, "GET", "/stats/materials", params={"publication_language": "pl"})
            self.assertEqual(stats[0]["published_languages"], ["pl"])
            async with self.sessions() as db:
                # Синтетичний запис для перевірки аналітики Telegram без надсилання.
                await db.execute(update(PublicationPlan).values(dry_run=False, status="published", finished_at=now))
                await db.execute(update(MailingPublicationMaterial).values(views=12, reactions=3))
                await db.commit()
            languages = await self.request(client, "GET", "/stats/languages")
            self.assertEqual(languages["catalog_groups"], {"mixed": 1})
            self.assertEqual(languages["publications"], [{
                "group_language": "mixed", "material_language": "pl", "groups": 1, "successful": 1, "failed": 0,
                "views": 12, "reactions": 3, "replies": None, "leads": None,
            }])
            exported = await client.get(ROOT + "/stats/export", params={
                "kind": "all", "format": "csv", "group_language": "mixed", "material_language": "pl",
            })
            rows = list(csv.DictReader(io.StringIO(exported.text.lstrip("﻿"))))
            self.assertEqual([(row["group_language"], row["material_language"]) for row in rows], [("mixed", "pl")])
            workbook = await client.get(ROOT + "/stats/export", params={
                "kind": "all", "format": "xlsx", "material_language": "pl",
            })
            self.assertEqual(workbook.status_code, 200)
            with ZipFile(io.BytesIO(workbook.content)) as archive:
                sheet = archive.read("xl/worksheets/sheet1.xml")
                self.assertIn(b"group_language", sheet)
                self.assertIn(b"material_language", sheet)
                self.assertIn(b">pl<", sheet)
            self.sender.assert_not_awaited()

    async def test_draft_retries_and_concurrent_revision_are_safe(self):
        async with self.backend() as (client, _):
            payload = {"name": "Чернетка", "draft_key": "b" * 32}
            first = await self.request(client, "POST", "/profiles", 201, json=payload)
            path = f"/profiles/{first['id']}"
            second = await self.request(client, "PUT", path, params={"revision": first["revision"]},
                                        json={"name": "Оновлена чернетка"})
            retry = await self.request(client, "POST", "/profiles", 201, json=payload)
            self.assertEqual((retry["id"], retry["name"], retry["revision"]),
                             (first["id"], second["name"], second["revision"]))
            await self.request(client, "PUT", path, 409, params={"revision": first["revision"]}, json=payload)
            self.assertEqual(len(await self.request(client, "GET", "/profiles")), 1)

    async def test_library_photo_reuses_file_without_using_storage_twice(self):
        async with self.backend() as (client, _):
            image = png_fixture()
            await self.request(client, "PUT", "/storage", json={"max_bytes": len(image)})
            params = {"library_photo": True}
            first = await self.request(client, "POST", "/media", 201, params=params, content=image)
            again = await self.request(client, "POST", "/media", 201, params=params, content=image)
            self.assertEqual(first["id"], again["id"])
            await self.request(client, "POST", "/media", 422, params=params, content=mp4_fixture())
            self.assertEqual((await self.request(client, "GET", "/storage"))["used_bytes"], len(image))

    async def test_roleless_account_can_be_saved_and_simulated_for_approved_source(self):
        async with self.backend() as (client, _):
            await self.seed(client)
            async with self.sessions() as db:
                await db.execute(update(TelegramAccount).where(TelegramAccount.id == 2).values(role=None))
                await db.commit()
            profile = await self.profile(client)
            self.assertEqual(profile["account_ids"], [2])
            simulation = await self.request(client, "POST", f"/profiles/{profile['id']}/simulate")
            self.assertTrue(simulation["eligible"])
            self.sender.assert_not_awaited()

    make_queue = fixtures.ClassificationQueueAPITests.make_queue
    backend = fixtures.ClassificationQueueAPITests.backend

    async def asyncSetUp(self):
        await fixtures.ClassificationQueueAPITests.asyncSetUp(self)
        event.listen(self.engine.sync_engine, "connect", database.enable_foreign_keys)
        self.media = self.db_path.parent / "test-media"
        self.enterContext(patch("mailing_media.MEDIA_ROOT", self.media))
        self.sender = self.enterContext(patch("publication_service.publish_recruiting_announcement", new_callable=AsyncMock))
        self.sender.side_effect = AssertionError("Unexpected publication")
        self.enterContext(patch("telegram_service.TelegramClient", side_effect=AssertionError("Real client forbidden")))

    async def request(self, client, method, path, status=200, *, base=ROOT, **kwargs):
        result = await client.request(method, base + path, **kwargs)
        self.assertEqual(result.status_code, status, result.text)
        return result.json() if result.content else None

    async def seed(self, client, accounts=2, *, approve=True):
        self.policy_data = {"rules": "Synthetic permission", "timezone": "Europe/Kyiv",
                            "max_posts_per_day": 2, "enabled": True}
        async with self.sessions() as db:
            db.add_all(TelegramAccount(id=i, name=f"Recruiter {i}", phone=f"000{i:04d}", role="recruiting",
                                      status="connected") for i in range(1, accounts + 1))
            db.add_all(TelegramChat(telegram_chat_id=identity, title=f"Fixture {identity}", username=username,
                                   chat_type=kind, observed_at=self.aware_now().replace(tzinfo=None))
                       for identity, kind, username in ((CHAT, "supergroup", "fixture_group"),
                                                       (-22, "channel", None), (23, "private", None)))
            await db.flush()
            db.add_all(TelegramAccountChat(account_id=i, telegram_chat_id=CHAT, active=True,
                                          rights={"can_read": True, "can_send_text": True, "can_send_photos": i != 1,
                                                  "can_send_videos": True},
                                          last_seen_at=self.aware_now().replace(tzinfo=None))
                       for i in range(1, accounts + 1))
            await db.commit()
        self.policy = await self.request(client, "PUT", f"/publication-sources/{CHAT}", base="/api",
                                         json=self.policy_data)
        vacancy = await self.request(client, "POST", "/vacancies", 201, base="/api", json={
            "title": "Driver", "country": "Switzerland", "description": "Synthetic vacancy",
            "source": "urn:test:chat-mailings", "valid_until": "2099-12-31",
        })
        self.vacancy = vacancy["id"]
        await self.request(client, "POST", f"/vacancies/{self.vacancy}/verify", base="/api")
        template = await self.request(client, "POST", "/publication-templates", 201, base="/api",
                                      json={"name": "Synthetic", "body": "{title} in {country}"})
        self.template = template["id"]
        if approve:
            await self.approve(client)

    @staticmethod
    def aware_now():
        return datetime.now(timezone.utc)

    async def approve(self, client):
        return await self.request(client, "PUT", f"/sources/{CHAT}/approval", json={
            "enabled": True, "rules_reviewed_at": self.policy["updated_at"], "allow_photo": True, "allow_video": True,
        })

    def profile_body(self, **changes):
        return {"name": "Fixture", "account_ids": [2], "chat_ids": [CHAT],
                "vacancy_id": self.vacancy, "template_id": self.template,
                "scheduled_at": (self.aware_now() + timedelta(minutes=5)).isoformat(),
                "max_groups_per_account": 100, "daily_posts_per_account": 100, **changes}

    async def profile(self, client, **changes):
        return await self.request(client, "POST", "/profiles", 201, json=self.profile_body(**changes))

    async def start(self, client, profile, status=201, **options):
        return await self.request(client, "POST", f"/profiles/{profile['id']}/start", status, json=options)

    async def make_due(self, run_id):
        async with self.sessions() as db:
            where = select(MailingSlot.plan_id).where(MailingSlot.run_id == run_id)
            await db.execute(update(PublicationPlan).where(PublicationPlan.id.in_(where)).values(
                scheduled_at=self.aware_now().replace(tzinfo=None) - timedelta(seconds=1),
            ))
            await db.commit()

    async def await_state(self, client, run, state):
        async with asyncio.timeout(15):
            while True:
                current = await self.request(client, "GET", f"/runs/{run['id']}")
                if current["counts"].get(state):
                    return current
                await asyncio.sleep(0.05)

    async def live(self, client, **changes):
        profile = await self.profile(client, enabled=True, dry_run=False, **changes)
        await self.start(client, profile, status=409)
        simulated = await self.request(client, "POST", f"/profiles/{profile['id']}/simulate")
        self.assertTrue(simulated["eligible"], simulated)
        run = await self.start(client, profile, confirm_publish=True, confirm_recruiters=True,
                               approval_token=simulated["approval_token"])
        await self.make_due(run["id"])
        return profile, run

    async def test_per_chat_vacancy_controls_preview_approval_and_saved_plan(self):
        async with self.backend() as (client, _):
            await self.seed(client)
            alternative = await self.request(client, "POST", "/vacancies", 201, base="/api", json={
                "title": "Electrician", "country": "Austria", "description": "Synthetic alternative",
                "source": "urn:test:chat-mailings-v2", "valid_until": "2099-12-31",
            })
            override = [{"chat_id": CHAT, "template_id": self.template, "vacancy_id": alternative["id"]}]
            await self.request(client, "POST", "/profiles", 422, json=self.profile_body(chat_templates=override))
            await self.request(client, "POST", f"/vacancies/{alternative['id']}/verify", base="/api")
            profile = await self.profile(client, enabled=True, chat_templates=override)
            preview = await self.request(client, "POST", f"/profiles/{profile['id']}/simulate")
            self.assertTrue(preview["eligible"], preview)
            self.assertEqual(preview["sources"][0]["text"], "Electrician in Austria")
            self.assertEqual(preview["sources"][0]["vacancy_id"], alternative["id"])
            await self.start(client, profile)
            async with self.sessions() as db:
                plan = await db.scalar(select(PublicationPlan))
                self.assertEqual((plan.vacancy_id, plan.dry_run), (alternative["id"], True))
            self.sender.assert_not_awaited()

    async def test_group_history_filters_results_without_granting_access(self):
        async with self.backend() as (client, _):
            await self.seed(client)
            page = await self.request(client, "GET", "/sources/page", params={
                "scope": "memberships", "account_ids": [2], "q": "@FIXTURE_GROUP", "limit": 1,
            })
            self.assertEqual([entry["telegram_chat_id"] for entry in page], [CHAT])
            self.assertEqual(await self.request(client, "GET", "/sources/page", params={"chat_ids": [CHAT], "offset": 1}), [])
            query = {"vacancy_id": self.vacancy, "chat_ids": [CHAT, CHAT, -22]}
            self.assertEqual(await self.request(client, "GET", "/sources/unpublished", params=query), {"count": 1})
            _, run = await self.live(client)
            async with self.sessions() as db:
                plans = select(MailingSlot.plan_id).where(MailingSlot.run_id == run["id"])
                await db.execute(update(PublicationPlan).where(PublicationPlan.id.in_(plans)).values(status="published"))
                await db.commit()
            route = "/sources/history"
            results = await self.request(client, "GET", route, params={"state": "delivered", "q": "@FIXTURE_GROUP"})
            self.assertEqual([item["telegram_chat_id"] for item in results], [CHAT])
            self.assertEqual(await self.request(client, "GET", "/sources/unpublished", params=query), {"count": 0})
            self.assertEqual(await self.request(client, "GET", route, params={"state": "failed"}), [])
            self.assertEqual(await self.request(client, "GET", route, params={"state": "delivered", "offset": 1}), [])
            async with self.sessions() as db:
                await db.execute(update(PublicationPlan).where(PublicationPlan.id.in_(plans)).values(status="review"))
                await db.commit()
            results = await self.request(client, "GET", route, params={"state": "failed"})
            self.assertEqual([item["telegram_chat_id"] for item in results], [CHAT])
            self.sender.assert_not_awaited()

    async def test_bulk_group_selection_spans_catalog_without_granting_access(self):
        async with self.backend() as (client, _):
            await self.seed(client)
            async with self.sessions() as db:
                now = self.aware_now().replace(tzinfo=None)
                db.add_all(TelegramChat(telegram_chat_id=identity, title=title, chat_type=kind, observed_at=now)
                           for identity, title, kind in ((-31, "Fixture extra", "group"), (-30, "Other group", "supergroup"),
                                                         (-32, "Fixture service", "service"), (33, "Fixture bot", "bot")))
                await db.commit()

            async def pick(mode, **body):
                return await self.request(client, "POST", "/sources/selection", json={"mode": mode, **body})

            self.assertEqual(await pick("filtered", q="fixture"), {"chat_ids": [CHAT, -31], "overflow": 0})
            self.assertEqual(await pick("all", selected=[CHAT]), {"chat_ids": [-31, -30], "overflow": 0})
            self.assertEqual(await pick("approved"), {"chat_ids": [CHAT], "overflow": 0})
            self.assertEqual(await pick("approved", selected=[CHAT]), {"chat_ids": [], "overflow": 0})
            self.assertEqual(await pick("all", extra_materials=99), {"chat_ids": [CHAT], "overflow": 2})
            self.assertEqual(await pick("all", selected=[CHAT], extra_materials=99), {"chat_ids": [], "overflow": 2})
            self.assertEqual((await pick("filtered", scope="memberships", account_ids=[2]))["chat_ids"], [CHAT])
            self.assertEqual((await pick("filtered", scope="memberships"))["chat_ids"], [])
            self.assertEqual((await pick("filtered", scope="selected", q="fixture"))["chat_ids"], [])
            await self.request(client, "POST", "/sources/selection", 422, json={"mode": "all", "extra_materials": 100})
            async with self.sessions() as db:
                self.assertEqual(await db.scalar(select(func.count()).select_from(MailingSourceApproval)), 1)
                self.assertIsNone(await db.scalar(select(MailingProfile.id)))
                self.assertIsNone(await db.scalar(select(MailingRun.id)))
            self.sender.assert_not_awaited()

    async def test_country_and_run_filters_keep_account_scope(self):
        async with self.backend() as (client, _):
            await self.seed(client)
            country = await self.request(client, "PATCH", "/accounts/2/country", json={"country": " Польща "})
            self.assertEqual(country["country"], "Польща")
            accounts = await self.request(client, "GET", "/accounts", base="/api")
            self.assertEqual(next(item for item in accounts if item["id"] == 2)["mailing_country"], "Польща")
            async with self.sessions() as db:
                now = self.aware_now().replace(tzinfo=None)
                db.add(CoordinatorTask(account_id=2, task_type="sync", status="pending", priority=1,
                                       last_error="flood_wait", created_at=now, available_at=now + timedelta(minutes=2)))
                await db.commit()
            diagnosis = await self.request(client, "GET", "/accounts/diagnostics", params={"account_ids": [2]})
            self.assertEqual((diagnosis[0]["busy"], diagnosis[0]["last_error"]), (False, "flood_wait"))
            self.assertIsNotNone(diagnosis[0]["blocked_until"])
            profile = await self.profile(client, enabled=True, name="Пошукова кампанія")
            run = await self.start(client, profile)
            found = await self.request(client, "GET", "/runs", params={"q": "ПОШУКОВА", "state": "running"})
            self.assertEqual([item["id"] for item in found], [run["id"]])
            self.assertEqual(await self.request(client, "GET", "/runs", params={"state": "stopped"}), [])
            self.assertEqual(await self.request(client, "GET", "/runs", params={
                "started_until": (self.aware_now() - timedelta(days=1)).isoformat(),
            }), [])

    async def test_ai_draft_uses_operator_options_and_verified_template_fallback(self):
        from ai_service import GeminiError

        async with self.backend() as (client, _):
            await self.seed(client)
            options = {"tone": "formal", "instruction": "Location first", "fallback_template_id": self.template}
            with patch("publication_drafts_api.generate_vacancy_outline",
                       side_effect=GeminiError("unavailable", 503, "Offline")) as generate:
                result = await self.request(client, "POST", "/publication-drafts", 201, base="/api",
                                            json={"vacancy_id": self.vacancy, **options})
                self.assertEqual(generate.call_args.kwargs, {"tone": "formal", "instruction": "Location first"})
            self.assertTrue(result["fallback_used"])
            self.assertEqual(result["text"], "Driver in Switzerland")
            self.assertEqual(result["template_id"], self.template)
            self.sender.assert_not_awaited()

    async def test_account_interval_uses_group_times_for_assigned_account(self):
        async with self.backend() as (client, _):
            await self.seed(client)
            other_chat = -1234567
            now = self.aware_now()
            async with self.sessions() as db:
                db.add(TelegramChat(telegram_chat_id=other_chat, title="Second group",
                                    chat_type="supergroup", observed_at=now.replace(tzinfo=None)))
                await db.flush()
                db.add(TelegramAccountChat(account_id=2, telegram_chat_id=other_chat, active=True,
                                           rights={"can_read": True, "can_send_text": True},
                                           last_seen_at=now.replace(tzinfo=None)))
                await db.commit()
            policy = await self.request(client, "PUT", f"/publication-sources/{other_chat}",
                                        base="/api", json=self.policy_data)
            await self.request(client, "PUT", f"/sources/{other_chat}/approval", json={
                "enabled": True, "rules_reviewed_at": policy["updated_at"],
            })
            first = now + timedelta(minutes=10)
            options = {"chat_ids": [CHAT, other_chat], "account_min_interval_minutes": 5,
                       "scheduled_at": first.isoformat()}
            for gap, eligible in ((4, False), (5, True)):
                with self.subTest(gap=gap):
                    # Обидва моменти задані явно: конфлікт інтервалу акаунта лишається перешкодою.
                    second = first + timedelta(minutes=gap)
                    profile = await self.profile(client, **options, group_schedule={
                        str(CHAT): first.isoformat(), str(other_chat): second.isoformat()})
                    preview = await self.request(client, "POST", f"/profiles/{profile['id']}/simulate")
                    self.assertEqual(preview["eligible"], eligible, preview)
                    target = next(item for item in preview["sources"] if item["chat_id"] == other_chat)
                    self.assertEqual(target["assigned_account_id"], 2)
                    self.assertEqual("account_minimum_interval" in target["errors"], not eligible)
            # Група без власного часу переноситься після явно запланованої з дотриманням інтервалу акаунта.
            second = first + timedelta(minutes=4)
            profile = await self.profile(client, **options, group_schedule={str(other_chat): second.isoformat()})
            preview = await self.request(client, "POST", f"/profiles/{profile['id']}/simulate")
            self.assertTrue(preview["eligible"], preview)
            times = {item["chat_id"]: datetime.fromisoformat(item["scheduled_at"]) for item in preview["sources"]}
            self.assertEqual(times, {other_chat: second, CHAT: second + timedelta(minutes=5)})
            for mode, numbers in (("ordered", (1, 2)), ("ab", (3, 4))):
                materials = [{"id": f"{number:032x}", "name": f"Варіант {number}", "text": f"Текст {number}"}
                             for number in numbers]
                profile = await self.profile(client, chat_ids=[CHAT, other_chat], library_materials=materials,
                                             material_selection=mode)
                path = f"/profiles/{profile['id']}/simulate"
                first_view = await self.request(client, "POST", path)
                second_view = await self.request(client, "POST", path)
                self.assertEqual(first_view["approval_token"], second_view["approval_token"])
                self.assertTrue(first_view["eligible"])
                assigned = [target["library_material"]["id"] for target in first_view["sources"]]
                self.assertCountEqual(assigned, [item["id"] for item in materials])
                if mode == "ordered":
                    self.assertEqual(assigned, [item["id"] for item in materials])
            self.sender.assert_not_awaited()
            self.sender.side_effect = None
            self.sender.return_value = 42
            runs = []
            for chat_id, when in ((CHAT, first), (other_chat, first + timedelta(minutes=6))):
                profile = await self.profile(client, chat_ids=[chat_id], account_min_interval_minutes=5,
                                             enabled=True, dry_run=False, scheduled_at=when.isoformat())
                preview = await self.request(client, "POST", f"/profiles/{profile['id']}/simulate")
                runs.append(await self.start(client, profile, confirm_publish=True, confirm_recruiters=True,
                                             approval_token=preview["approval_token"]))
            await self.make_due(runs[0]["id"])
            await self.request(client, "POST", "/coordinator/start", base="/api")
            await self.await_state(client, runs[0], "published")
            await self.make_due(runs[1]["id"])
            await asyncio.sleep(0.35)
            waiting = await self.request(client, "GET", f"/runs/{runs[1]['id']}")
            self.assertEqual(waiting["counts"], {"planned": 1})
            self.sender.assert_awaited_once()
            async with self.sessions() as db:
                await db.execute(update(PublicationPlan).where(PublicationPlan.chat_id == CHAT).values(
                    finished_at=self.aware_now().replace(tzinfo=None) - timedelta(minutes=6),
                ))
                await db.commit()
            await self.await_state(client, runs[1], "published")
            self.assertEqual(self.sender.await_count, 2)

    async def test_library_photo_stays_linked_to_publication_and_exports(self):
        image = png_fixture()
        material_id = "1" * 32
        async with self.backend() as (client, _):
            await self.seed(client)
            uploaded = await self.request(client, "POST", "/media", 201, content=image)
            materials = [{"id": material_id, "name": "Фото", "media_id": uploaded["id"]}]
            materials.extend({"id": f"{number:032x}", "name": f"Текст {number}", "text": "Матеріал"}
                             for number in range(105))

            async def send(phone, chat_id, text, can_send, *, attachment, media_kind):
                self.assertEqual((chat_id, text, media_kind), (CHAT, "", "photo"))
                self.assertEqual(attachment.read_bytes(), image)
                self.assertTrue(await can_send())
                return 42

            self.sender.side_effect = send
            profile, run = await self.live(client, library_materials=materials,
                                           material_selection="single", selected_material_id=material_id)
            reopened = await self.request(client, "GET", f"/profiles/{profile['id']}")
            self.assertEqual(len(reopened["library_materials"]), 106)
            planned = await self.request(client, "GET", "/stats/publications", params={
                "material_id": material_id, "account_id": 2, "state": "planned",
            })
            self.assertEqual(planned["total"], 1)
            await self.request(client, "POST", "/coordinator/start", base="/api")
            await self.await_state(client, run, "published")
            rows = await self.request(client, "GET", "/stats/publications", params={"material_id": material_id})
            self.assertEqual(rows["total"], 1)
            row = rows["rows"][0]
            self.assertEqual((row["material_format"], row["media_id"]), ("photo", uploaded["id"]))
            self.assertTrue(row["message_link"].endswith("/42"))
            self.assertIsNone(row["views"])
            stats = await self.request(client, "GET", "/stats/materials", params={"sort": "views"})
            self.assertEqual((stats[0]["material_id"], stats[0]["successful"], stats[0]["groups"]),
                             (material_id, 1, [CHAT]))
            for kind in ("csv", "xlsx"):
                response = await client.get(ROOT + "/stats/export", params={
                    "kind": "all", "format": kind, "material_format": "photo",
                })
                self.assertEqual(response.status_code, 200, response.text)
                self.assertIn(material_id.encode() if kind == "csv" else b"PK", response.content)
            self.sender.assert_awaited_once()
        await self.engine.dispose()
        async with self.backend() as (client, _):
            restored = await self.request(client, "GET", f"/profiles/{profile['id']}")
            self.assertEqual(restored["selected_material_id"], material_id)
            self.assertEqual((await client.get(ROOT + f"/media/{uploaded['id']}")).content, image)
            stats = await self.request(client, "GET", "/stats/materials", params={"sort": "successful"})
            self.assertEqual((stats[0]["material_id"], stats[0]["successful"]), (material_id, 1))

    async def test_ordered_materials_keep_separate_schedule_and_approval(self):
        async with self.backend() as (client, _):
            await self.seed(client)
            another = await self.request(client, "POST", "/vacancies", 201, base="/api", json={
                "title": "Translator", "country": "Poland", "description": "Synthetic alternative",
                "source": "urn:test:material-order", "valid_until": "2099-12-31",
            })
            await self.request(client, "POST", f"/vacancies/{another['id']}/verify", base="/api")
            first = self.aware_now() + timedelta(minutes=10)
            second = first + timedelta(days=1)
            material = {"chat_id": CHAT, "vacancy_id": another["id"], "template_id": self.template,
                        "scheduled_at": second.isoformat()}
            common = {"enabled": True, "dry_run": False, "scheduled_at": first.isoformat()}
            await self.request(client, "POST", "/profiles", 422, json=self.profile_body(
                **common, extra_materials=[{**material, "vacancy_id": self.vacancy}],
            ))
            near = first + timedelta(minutes=1)
            conflicting = await self.profile(client, **common, group_schedule={str(CHAT): first.isoformat()},
                                             extra_materials=[{**material, "scheduled_at": near.isoformat()}])
            preview = await self.request(client, "POST", f"/profiles/{conflicting['id']}/simulate")
            self.assertIn("minimum_interval", preview["sources"][1]["errors"])
            # Основна публікація без власного часу переноситься з дотриманням інтервалу групи.
            shifted = await self.profile(client, **common, extra_materials=[{**material, "scheduled_at": near.isoformat()}])
            preview = await self.request(client, "POST", f"/profiles/{shifted['id']}/simulate")
            self.assertTrue(preview["eligible"], preview)
            self.assertEqual(datetime.fromisoformat(preview["sources"][0]["scheduled_at"]), near + timedelta(minutes=60))
            profile = await self.profile(client, **common, extra_materials=[material])
            draft_preview = await self.request(client, "POST", "/preview", params={"chat_id": CHAT},
                                               json=self.profile_body(**common, extra_materials=[material]))
            self.assertTrue(draft_preview["eligible"])
            self.assertNotIn("approval_token", draft_preview)
            self.assertNotIn("material_token", draft_preview["sources"][0])
            individual = await self.request(client, "GET", f"/profiles/{profile['id']}/preview",
                                            params={"chat_id": CHAT, "vacancy_id": another["id"]})
            self.assertEqual(individual["text"], "Translator in Poland")
            preview = await self.request(client, "POST", f"/profiles/{profile['id']}/simulate")
            self.assertTrue(preview["eligible"], preview)
            self.assertEqual([item["text"] for item in preview["sources"]], ["Driver in Switzerland", "Translator in Poland"])
            approved = [item["material_token"] for item in preview["sources"]]
            args = {"confirm_publish": True, "confirm_recruiters": True, "approval_token": preview["approval_token"]}
            await self.start(client, profile, 409, **args, approved_materials=approved[:1])
            run = await self.start(client, profile, **args, approved_materials=approved)
            self.assertEqual(run["counts"], {"planned": 2})
            async with self.sessions() as db:
                rows = (await db.scalars(select(PublicationPlan).order_by(PublicationPlan.scheduled_at))).all()
                self.assertEqual([(row.vacancy_id, row.scheduled_at) for row in rows],
                                 [(self.vacancy, first.replace(tzinfo=None)), (another["id"], second.replace(tzinfo=None))])
            self.sender.assert_not_awaited()

    async def test_neurodialogues_use_only_authorized_voluntary_drafts(self):
        async with self.backend() as (client, _):
            await self.seed(client)
            now = self.aware_now().replace(tzinfo=None)
            async with self.sessions() as db:
                candidate = Candidate(telegram_user_id=736, status="new", created_at=now, expires_at=now + timedelta(days=5))
                inquiry = CandidateInquiry(account_id=2, telegram_user_id=736, telegram_message_id=13,
                                           text="Synthetic private inquiry", received_at=now, consent_confirmed_at=now)
                db.add_all([candidate, inquiry, TelegramChat(telegram_chat_id=736, title="Private fixture",
                                                            chat_type="private", observed_at=now)])
                await db.flush()
                db.add_all(TelegramSourcePermission(telegram_chat_id=736, operation=operation, allowed=True)
                           for operation in ("candidate_inquiry", "ai_analysis"))
                await db.commit()
            endpoint = f"/api/candidates/{candidate.id}/reply-drafts"
            off = await self.profile(client)
            standard = await self.profile(client, dialogue={"mode": "text", "text": "Дякую за звернення."})
            ai = await self.profile(client, dialogue={"mode": "ai", "preset": "brief", "instruction": "Короткий вступ"})
            text_profiles = await self.request(client, "GET", "/profiles", params={"dialogue_mode": "text"})
            self.assertEqual([row["id"] for row in text_profiles], [standard["id"]])
            presets = await self.request(client, "GET", "/dialogue-presets")
            self.assertEqual(len(presets), 5)
            custom_path = "/dialogue-presets/custom"
            custom_data = {"name": "Власний", "base_preset": "friendly", "instruction": "Вступ без повторів"}
            custom = await self.request(client, "POST", custom_path, 201, json=custom_data)
            custom_id = custom["id"]
            await self.request(client, "PUT", f"{custom_path}/{custom_id}", json={**custom_data, "name": "Оновлений"})
            self.assertEqual((await self.request(client, "GET", custom_path))[0]["name"], "Оновлений")
            campaign = await self.profile(client, dialogue={"mode": "ai", "custom_preset_id": custom_id})
            payload = {"inquiry_id": inquiry.id}
            await self.request(client, "POST", endpoint, 409, base="", json={**payload, "mailing_profile_id": off["id"]})
            draft = await self.request(client, "POST", endpoint, 201, base="",
                                       json={**payload, "mailing_profile_id": standard["id"]})
            self.assertIn("Дякую за звернення.", draft["text"])
            ai_context = {**payload, "mailing_profile_id": ai["id"]}
            with patch("candidate_replies_api.generate_candidate_reply_style", return_value="brief") as style:
                await self.request(client, "POST", endpoint, 409, base="", json=ai_context)
                style.assert_not_called()
                result = await self.request(client, "POST", endpoint, 201, base="",
                                            json={**ai_context, "consent_confirmed": True})
                style.assert_called_once_with("brief", "clarification", "Короткий вступ")
                self.assertIn("Це рекрутинговий сервіс GramGPT", result["text"])
            with patch("candidate_replies_api.generate_candidate_reply_style", return_value="supportive") as style:
                custom_context = {**payload, "mailing_profile_id": campaign["id"], "consent_confirmed": True}
                await self.request(client, "POST", endpoint, 201, base="", json=custom_context)
                style.assert_called_once_with("friendly", "clarification", "Вступ без повторів")
                await self.request(client, "DELETE", f"{custom_path}/{custom_id}", 204)
                await self.request(client, "POST", endpoint, 409, base="", json=custom_context)
                self.assertEqual(style.call_count, 1)
            async with self.sessions() as db:
                await db.execute(update(Candidate).where(Candidate.id == candidate.id).values(status="opted_out"))
                await db.commit()
            await self.request(client, "POST", endpoint, 409, base="",
                               json={**ai_context, "consent_confirmed": True})
            self.sender.assert_not_awaited()

    async def test_pdf_document_requires_independent_group_and_account_rights(self):
        async with self.backend() as (client, _):
            await self.seed(client)
            content = b"%PDF-1.4\nxref\n0 1\n0000000000 65535 f\ntrailer\n<< /Size 1 >>\nstartxref\n9\n%%EOF\n"
            await self.request(client, "POST", "/media", 422, content=b"%PDF-1.4\nwrong file\n%%EOF")
            document = await self.request(client, "POST", "/media", 201, content=content)
            self.assertEqual(document["kind"], "document")
            download = await client.get(f"{ROOT}/media/{document['id']}")
            self.assertEqual(download.content, content)
            self.assertTrue(download.headers["Content-Disposition"].startswith("attachment"))
            profile = await self.profile(client, enabled=True, media_id=document["id"])
            path = f"/profiles/{profile['id']}/simulate"
            rejected = await self.request(client, "POST", path)
            self.assertIn("media_not_allowed", rejected["sources"][0]["errors"])
            await self.request(client, "PUT", f"/sources/{CHAT}/approval", json={
                "enabled": True, "rules_reviewed_at": self.policy["updated_at"], "allow_document": True,
            })
            no_rights = await self.request(client, "POST", path)
            self.assertIn("no_account", no_rights["sources"][0]["errors"])
            async with self.sessions() as db:
                membership = await db.get(TelegramAccountChat, (2, CHAT))
                membership.rights = {**membership.rights, "can_send_docs": True}
                await db.commit()
            eligible = await self.request(client, "POST", path)
            self.assertTrue(eligible["eligible"], eligible)
            self.assertTrue((await self.start(client, profile))["dry_run"])
            self.sender.assert_not_awaited()

    async def test_markdown_preview_matches_saved_publication_format(self):
        async with self.backend() as (client, _):
            await self.seed(client)
            template = await self.request(client, "POST", "/publication-templates", 201, base="/api", json={
                "name": "Markdown", "body": "✅ **{title}** · [Details](https://example.invalid)",
            })
            profile = await self.profile(client, enabled=True, template_id=template["id"], text_format="markdown")
            result = await self.request(client, "POST", f"/profiles/{profile['id']}/simulate")
            item = result["sources"][0]
            self.assertEqual(item["display_text"], "✅ Driver · Details")
            self.assertEqual([entity["kind"] for entity in item["entities"]], ["bold", "link"])
            self.assertEqual(item["entities"][1]["url"], "https://example.invalid")
            run = await self.start(client, profile)
            async with self.sessions() as db:
                slot = await db.scalar(select(MailingSlot).where(MailingSlot.run_id == run["id"]))
                self.assertEqual(slot.text_format, "markdown")
            self.sender.assert_not_awaited()

    async def test_static_stickers_require_explicit_approval_and_keep_caption(self):
        async with self.backend() as (client, _):
            await self.seed(client)
            def fixture(width):
                data = b"\x2f" + (width - 1).to_bytes(4, "little") + b"\x00"
                chunk = b"WEBPVP8L" + len(data).to_bytes(4, "little") + data
                return b"RIFF" + len(chunk).to_bytes(4, "little") + chunk

            await self.request(client, "POST", "/media", 422, content=fixture(256))
            sticker = await self.request(client, "POST", "/media", 201, content=fixture(512))
            self.assertEqual(sticker["kind"], "sticker")
            profile = await self.profile(client, media_id=sticker["id"])
            path = f"/profiles/{profile['id']}/simulate"
            self.assertIn("media_not_allowed", (await self.request(client, "POST", path))["sources"][0]["errors"])
            await self.request(client, "PUT", f"/sources/{CHAT}/approval", json={
                "enabled": True, "rules_reviewed_at": self.policy["updated_at"], "allow_sticker": True,
            })
            async with self.sessions() as db:
                member = await db.get(TelegramAccountChat, (2, CHAT))
                member.rights = {**member.rights, "can_send_stickers": True}
                await db.commit()
            self.assertTrue((await self.request(client, "POST", path))["eligible"])
            self.sender.assert_not_awaited()

        from types import SimpleNamespace
        channel = Channel(
            id=42, title="Synthetic group", photo=ChatPhotoEmpty(), date=None, megagroup=True,
        )
        caption = "Synthetic vacancy"
        fake = SimpleNamespace(connect=AsyncMock(), is_user_authorized=AsyncMock(return_value=True),
                               get_entity=AsyncMock(return_value=channel), upload_file=AsyncMock(),
                               send_file=AsyncMock(return_value=SimpleNamespace(id=13, message=caption)), disconnect=AsyncMock())
        with patch("telegram_service.TelegramClient", return_value=fake):
            approved = AsyncMock(return_value=True)
            target = -1000000000042
            self.assertEqual(await publish_recruiting_announcement(
                "fixture", target, caption, approved, attachment="fixture.webp", media_kind="sticker",
            ), 13)
            params = fake.send_file.call_args.kwargs
            self.assertEqual(params["caption"], caption)
            self.assertIsInstance(params["attributes"][0], DocumentAttributeSticker)
            fake.send_file.return_value = SimpleNamespace(id=14, message="")
            with self.assertRaisesRegex(RuntimeError, "caption outcome requires verification"):
                await publish_recruiting_announcement(
                    "fixture", target, caption, approved, attachment="fixture.webp", media_kind="sticker",
                )

    async def test_deleted_publication_count_requires_explicit_successful_verification(self):
        async with self.backend() as (client, _):
            await self.seed(client)
            _, run = await self.live(client)
            async with self.sessions() as db:
                plan_id = await db.scalar(select(MailingSlot.plan_id).where(MailingSlot.run_id == run["id"]))
                await db.execute(update(PublicationPlan).where(PublicationPlan.id == plan_id).values(
                    account_id=2, status="published", telegram_message_id=29,
                ))
                await db.commit()
            path = f"/plans/{plan_id}/verify-deletion"
            with patch("mailing_api.recruiting_publication_is_missing", new_callable=AsyncMock) as presence:
                await self.request(client, "POST", path, 422, json={"confirm": False})
                presence.assert_not_awaited()
                presence.return_value = False
                exists = await self.request(client, "POST", path, json={"confirm": True})
                self.assertIsNone(exists["deleted_confirmed_at"])
                presence.return_value = True
                deleted = await self.request(client, "POST", path, json={"confirm": True})
                self.assertTrue(deleted["deleted_confirmed_at"])
                self.assertEqual(presence.await_args.args, ("0000002", CHAT, 29))
            result = await self.request(client, "GET", f"/runs/{run['id']}")
            self.assertEqual((result["counts"], result["total"]), ({"published": 1, "confirmed_deleted": 1}, 1))
            tasks = await self.request(client, "GET", f"/runs/{run['id']}/tasks")
            self.assertEqual(tasks[0]["status"], "published")
            self.assertEqual(tasks[0]["deleted_confirmed_at"], deleted["deleted_confirmed_at"])
            self.sender.assert_not_awaited()

    async def test_profile_limits_cannot_be_relaxed_by_source_settings(self):
        async with self.backend() as (client, _):
            await self.seed(client)
            second_group = -9999
            async with self.sessions() as db:
                db.add(TelegramChat(telegram_chat_id=second_group, title="Second fixture", chat_type="group",
                                    observed_at=self.aware_now().replace(tzinfo=None)))
                await db.commit()
            profile = await self.profile(client, enabled=True, chat_ids=[CHAT, second_group], max_publications=1)
            self.assertEqual(profile["max_publications"], 1)
            preview = await self.request(client, "POST", f"/profiles/{profile['id']}/simulate")
            self.assertIn("campaign_publication_limit", preview["sources"][0]["errors"])
            await self.start(client, profile, 409)

            _, run = await self.live(client, task_concurrency=1)
            at = self.aware_now() + timedelta(minutes=120)
            profile = await self.profile(client, scheduled_at=at.isoformat(), min_interval_minutes=180,
                                         group_schedule={str(CHAT): at.isoformat()})
            preview = await self.request(client, "POST", f"/profiles/{profile['id']}/simulate")
            self.assertIn("minimum_interval", preview["sources"][0]["errors"])
            # Без власного часу групи публікація переноситься, а інтервал групи не послаблюється.
            profile = await self.profile(client, scheduled_at=at.isoformat(), min_interval_minutes=180)
            preview = await self.request(client, "POST", f"/profiles/{profile['id']}/simulate")
            self.assertNotIn("minimum_interval", preview["sources"][0]["errors"])
            async with self.sessions() as db:
                existing = await db.scalar(select(PublicationPlan.scheduled_at).join(MailingSlot).where(
                    MailingSlot.run_id == run["id"]))
            moved = datetime.fromisoformat(preview["sources"][0]["scheduled_at"]).replace(tzinfo=None)
            self.assertGreaterEqual(moved - existing, timedelta(minutes=180))
            async with self.sessions() as db:
                plan_id = await db.scalar(select(MailingSlot.plan_id).where(MailingSlot.run_id == run["id"]))
                now = self.aware_now().replace(tzinfo=None)
                running = CoordinatorTask(task_type="publication", status="running", priority=10,
                                          publication_id=plan_id, created_at=now)
                pending = CoordinatorTask(task_type="publication", status="pending", priority=10,
                                          publication_id=plan_id, created_at=now)
                db.add_all([running, pending])
                await db.flush()
                capacity = select(mailing_task_capacity()).select_from(CoordinatorTask).where(CoordinatorTask.id == pending.id)
                self.assertFalse(await db.scalar(capacity))
                running.status = "completed"
                self.assertTrue(await db.scalar(capacity))
            self.sender.assert_not_awaited()

    async def test_local_material_failure_respects_campaign_error_policy(self):
        async with self.backend() as (client, _):
            await self.seed(client)
            second = -9988
            async with self.sessions() as db:
                now = self.aware_now().replace(tzinfo=None)
                db.add(TelegramChat(telegram_chat_id=second, title="Second fixture", chat_type="group", observed_at=now))
                await db.flush()
                db.add(TelegramAccountChat(account_id=2, telegram_chat_id=second, active=True,
                                          rights={"can_read": True, "can_send_text": True}, last_seen_at=now))
                await db.commit()
            policy = await self.request(client, "PUT", f"/publication-sources/{second}", base="/api", json=self.policy_data)
            await self.request(client, "PUT", f"/sources/{second}/approval", json={
                "enabled": True, "rules_reviewed_at": policy["updated_at"],
            })
            for skip, expected in ((False, "paused"), (True, "running")):
                profile = await self.profile(client, enabled=True, chat_ids=[CHAT, second], skip_noncritical_errors=skip)
                run = await self.start(client, profile)
                async with self.sessions() as db:
                    plan = await db.scalar(select(PublicationPlan).join(MailingSlot).where(
                        MailingSlot.run_id == run["id"], PublicationPlan.chat_id == CHAT,
                    ))
                    draft = await db.get(PublicationDraft, plan.draft_id)
                    draft.text = ""
                    await db.commit()
                    task = CoordinatorTask(publication_id=plan.id, chat_id=CHAT, account_id=2)
                    with self.assertRaisesRegex(MailingMaterialError, "content_invalid"):
                        await run_publication_task(db, task)
                current = await self.request(client, "GET", f"/runs/{run['id']}")
                self.assertEqual(current["status"], expected)
                self.assertEqual(current["counts"]["failed"], 1)
                await self.request(client, "POST", f"/runs/{run['id']}/stop")
            self.sender.assert_not_awaited()

    async def test_profiles_scope_import_rules_and_review_token(self):
        async with self.backend() as (client, _):
            await self.seed(client, 101, approve=False)
            self.assertEqual([row["telegram_chat_id"] for row in await self.request(client, "GET", "/sources")], [CHAT])
            imported = await self.request(client, "POST", "/sources/import", json={
                "entries": ["@fixture_group", "https://t.me/fixture_group", str(CHAT)],
            })
            self.assertEqual((imported["added"], imported["duplicates"]), (2, 1))
            pool = list(range(2, 102))
            profile = await self.profile(client, account_ids=pool)
            self.assertIsNotNone(profile["created_at"])
            self.assertEqual(profile["created_at"], profile["updated_at"])
            named = await self.profile(client, name="Пошук Рекрутера")
            matched = await self.request(client, "GET", "/profiles", params={"q": "рекрутера", "state": "disabled"})
            self.assertEqual([row["id"] for row in matched], [named["id"]])
            self.assertEqual(await self.request(client, "GET", "/profiles", params={"q": "%"}), [])
            self.assertEqual(profile["account_ids"], pool)
            self.assertFalse(profile["enabled"])
            self.assertTrue(profile["dry_run"])
            path = f"/profiles/{profile['id']}"
            for changes in ({"account_ids": list(range(1, 5002))}, {"account_ids": [2, 2]},
                            {"account_ids": [200]}, {"chat_ids": [-22]}, {"chat_ids": [23]}):
                await self.request(client, "PUT", path, 422, json=self.profile_body(**changes))
            await self.start(client, profile, 409)
            preview = await self.request(client, "GET", path + "/preview", params={"chat_id": CHAT})
            self.assertEqual(preview["text"], "Driver in Switzerland")
            self.assertIn("source_not_approved", preview["sources"][0]["errors"])
            await self.approve(client)
            self.assertTrue((await self.request(client, "GET", f"/sources/{CHAT}/approval"))["enabled"])
            first = await self.request(client, "PUT", path, json=self.profile_body(enabled=True, dry_run=False))
            self.assertEqual(first["created_at"], profile["created_at"])
            self.assertGreaterEqual(first["updated_at"], first["created_at"])
            proof = (await self.request(client, "POST", path + "/simulate"))["approval_token"]
            await self.request(client, "PUT", path, json=self.profile_body(enabled=True, dry_run=False, name="Changed"))
            await self.start(client, first, 409, confirm_publish=True, confirm_recruiters=True, approval_token=proof)
            duplicate = await self.request(client, "POST", path + "/copy", 201, json={"name": "Copy"})
            self.assertFalse(duplicate["enabled"])
            self.assertTrue(duplicate["dry_run"])
            await self.request(client, "DELETE", f"/profiles/{duplicate['id']}", 204)
            await self.request(client, "GET", f"/profiles/{duplicate['id']}", 404)
            self.policy = await self.request(client, "PUT", f"/publication-sources/{CHAT}", base="/api",
                                             json={**self.policy_data, "rules": "Updated permission"})
            self.assertFalse((await self.request(client, "POST", path + "/simulate"))["eligible"])
            await self.approve(client)
            self.assertTrue((await self.request(client, "POST", path + "/simulate"))["eligible"])
            self.sender.assert_not_awaited()

    async def test_simulation_pause_restart_history_export_and_stop(self):
        async with self.backend() as (client, _):
            await self.seed(client)
            profile = await self.profile(client, enabled=True)
            run = await self.start(client, profile)
            path = f"/runs/{run['id']}"
            await self.make_due(run["id"])
            await self.request(client, "POST", path + "/pause")
            await self.request(client, "DELETE", f"/profiles/{profile['id']}", 409)
            self.assertEqual((await self.request(client, "GET", path))["counts"], {"planned": 1})
        async with self.backend() as (client, _):
            self.assertEqual((await self.request(client, "GET", path))["status"], "paused")
            await self.request(client, "POST", "/coordinator/start", base="/api")
            await self.request(client, "POST", path + "/resume")
            self.assertEqual((await self.await_state(client, run, "simulated"))["processed"], 1)
            rows = await self.request(client, "GET", path + "/tasks")
            self.assertEqual((rows[0]["status"], rows[0]["account_id"]), ("simulated", 2))
            self.assertEqual(await self.request(client, "GET", "/calendar", params={"status": "simulated"}), rows)
            self.assertEqual(await self.request(client, "GET", "/calendar", params={"q": "FIXTURE"}), rows)
            self.assertEqual(await self.request(client, "GET", "/calendar", params={"account_id": 1}), [])
            for by, identity in (("profile", profile["id"]), ("account", 2), ("source", CHAT)):
                self.assertEqual(await self.request(client, "GET", "/statistics", params={"group": by, "q": "FIXTURE"}),
                                 [{"id": identity, "counts": {"simulated": 1}}])
            result = await client.get(ROOT + "/reports", params={"format": "csv", "run_id": run["id"]})
            self.assertEqual(result.status_code, 200)
            self.assertEqual(next(csv.DictReader(io.StringIO(result.content.decode("utf-8-sig"))))["status"], "simulated")
            result = await client.get(ROOT + "/reports", params={"format": "xlsx", "run_id": run["id"]})
            self.assertEqual(result.status_code, 200)
            with ZipFile(io.BytesIO(result.content)) as archive:
                sheet = ElementTree.fromstring(archive.read("xl/worksheets/sheet1.xml"))
                self.assertIn("simulated", [node.text for node in sheet.iter() if node.tag.endswith("}t")])
            await self.request(client, "GET", "/runs", params={"profile_id": profile["id"], "limit": 1})
            another = await self.start(client, profile)
            self.assertEqual((await self.request(client, "POST", f"/runs/{another['id']}/stop"))["counts"], {"cancelled": 1})
            self.sender.assert_not_awaited()

    async def test_media_limits_permissions_and_fake_live_publication(self):
        async with self.backend() as (client, _):
            await self.seed(client)
            data = png_fixture()
            await self.request(client, "POST", "/media", 422, content=b"invalid")
            await self.request(client, "PUT", "/storage", json={"max_bytes": len(data)})
            uploaded = await self.request(client, "POST", "/media", 201, content=data)
            self.assertEqual((await client.get(ROOT + f"/media/{uploaded['id']}")).content, data)
            await self.request(client, "POST", "/media", 409, content=data)
            self.assertEqual(len(list(self.media.iterdir())), 1)
            self.assertEqual((await self.request(client, "GET", "/storage"))["used_bytes"], len(data))
            self.assertEqual((await self.request(client, "GET", "/media"))[0]["kind"], "photo")

            async def send(phone, chat_id, text, can_send, *, attachment, media_kind):
                self.assertEqual((phone, chat_id, text, media_kind), ("0000002", CHAT, "Driver in Switzerland", "photo"))
                self.assertEqual(attachment.read_bytes(), data)
                self.assertTrue(await can_send())
                self.assertTrue(await can_send())
                return 42

            self.sender.side_effect = send
            profile, run = await self.live(client, account_ids=[1, 2], media_id=uploaded["id"])
            await self.request(client, "DELETE", f"/media/{uploaded['id']}", 409)
            await self.request(client, "POST", "/coordinator/start", base="/api")
            await self.await_state(client, run, "published")
            task = (await self.request(client, "GET", f"/runs/{run['id']}/tasks"))[0]
            self.assertEqual((task["account_id"], task["telegram_message_id"]), (2, 42))
            await self.request(client, "DELETE", f"/profiles/{profile['id']}", 204)
            await self.request(client, "DELETE", f"/media/{uploaded['id']}", 204)
            self.assertEqual((await self.request(client, "GET", "/storage"))["used_bytes"], 0)
            video = await self.request(client, "POST", "/media", 201, content=mp4_fixture())
            self.assertEqual(video["kind"], "video")
            self.sender.assert_awaited_once()

    async def test_exclusions_revoke_approval_and_do_not_restore_it_on_removal(self):
        async with self.backend() as (client, _):
            await self.seed(client)
            profile = await self.profile(client, enabled=True)
            path = f"/profiles/{profile['id']}/simulate"
            result = await self.request(client, "POST", "/exclusions", json={
                "entries": [f"{CHAT} @fixture_group https://t.me/fixture_group", "@unknown_group"],
                "reason": "consent_revoked",
            })
            self.assertEqual(result, {"matched": 1, "unresolved": ["@unknown_group"]})
            records = await self.request(client, "GET", "/exclusions", params={"q": "@fixture", "reason": "consent_revoked"})
            self.assertEqual([record["chat_id"] for record in records], [CHAT])
            self.assertEqual((await client.get(ROOT + "/exclusions/export?format=txt")).text, f"{CHAT}\n")
            preview = await self.request(client, "POST", path)
            self.assertIn("source_excluded", preview["sources"][0]["errors"])
            await self.request(client, "DELETE", f"/exclusions/{CHAT}", 204)
            preview = await self.request(client, "POST", path)
            self.assertIn("source_not_approved", preview["sources"][0]["errors"])
            self.sender.assert_not_awaited()

    async def test_account_loss_of_group_access_needs_review_without_blacklist(self):
        # Втрата доступу конкретного акаунта не відсіює групу: її переведено на ручну перевірку.
        async with self.backend() as (client, _):
            await self.seed(client)
            _, run = await self.live(client)
            self.sender.side_effect = PublicationNotSent("Synthetic group access loss", source_reason="removed")
            await self.request(client, "POST", "/coordinator/start", base="/api")
            await self.await_state(client, run, "failed")
            self.assertEqual(await self.request(client, "GET", "/exclusions"), [])
            group = (await self.request(client, "GET", "/stats/groups"))["rows"][0]
            self.assertEqual((group["chat_id"], group["category"], group["reason"]), (CHAT, "manual_review", "removed"))
            self.sender.assert_awaited_once()

    async def test_group_wide_posting_ban_rejects_source(self):
        async with self.backend() as (client, _):
            await self.seed(client)
            _, run = await self.live(client)
            self.sender.side_effect = PublicationNotSent("Synthetic posting ban", source_reason="posting_forbidden")
            await self.request(client, "POST", "/coordinator/start", base="/api")
            await self.await_state(client, run, "failed")
            group = (await self.request(client, "GET", "/stats/groups"))["rows"][0]
            self.assertEqual((group["category"], group["reason"]), ("rejected", "posting_forbidden"))
            self.sender.assert_awaited_once()

    async def test_chat_template_is_previewed_and_frozen_in_shared_plan(self):
        async with self.backend() as (client, _):
            await self.seed(client)
            template = await self.request(client, "POST", "/publication-templates", 201, base="/api",
                                          json={"name": "Окремий шаблон", "body": "Умови для групи. {title}"})
            media = await self.request(client, "POST", "/media", 201, content=png_fixture())
            profile = await self.profile(client, enabled=True,
                                         chat_templates=[{"chat_id": CHAT, "template_id": template["id"],
                                                          "use_shared_media": False, "media_id": media["id"]}])
            preview = await self.request(client, "POST", f"/profiles/{profile['id']}/simulate")
            self.assertEqual(preview["text"], "Умови для групи. Driver")
            self.assertEqual(preview["media"]["id"], media["id"])
            await self.request(client, "DELETE", f"/media/{media['id']}", 409)
            await self.start(client, profile)
            drafts = await self.request(client, "GET", "/publication-drafts", base="/api")
            self.assertEqual(drafts[0]["text"], preview["text"])
            self.assertEqual(drafts[0]["template_id"], template["id"])
            self.sender.assert_not_awaited()

    async def test_calendar_hours_and_concurrent_shared_deduplication(self):
        at = datetime(2026, 3, 29, 12)
        start, end = publication_day_bounds(at, "Europe/Kyiv")
        self.assertEqual(end - start, timedelta(hours=23))
        async with self.backend() as (client, _):
            await self.seed(client)
            closed = {"timezone": "Europe/Kyiv", "windows": []}
            profile = await self.profile(client, enabled=True, hours=closed)
            blocked = await self.start(client, profile, 409)
            self.assertIn("outside_campaign_hours", blocked["detail"]["sources"][0]["errors"])
            first = await self.profile(client, enabled=True)
            second = await self.profile(client, enabled=True, name="Other profile", account_ids=[1])
            results = await asyncio.gather(*(
                client.post(ROOT + f"/profiles/{profile['id']}/start", json={}) for profile in (first, second)
            ))
            self.assertCountEqual([result.status_code for result in results], [201, 409])
            loser = next(result.json() for result in results if result.status_code == 409)
            self.assertIn("duplicate", loser["detail"]["sources"][0]["errors"])
            self.sender.assert_not_awaited()

    async def test_vacancy_calendar_and_campaign_share_one_deduplication_key(self):
        async with self.backend() as (client, _):
            await self.seed(client)
            profile = await self.profile(client, enabled=True)
            draft = await self.request(client, "POST", "/publication-drafts", 201, base="/api", json={
                "vacancy_id": self.vacancy, "template_id": self.template,
            })
            body = {"draft_id": draft["id"], "chat_id": CHAT, "rules_reviewed_at": self.policy["updated_at"],
                    "scheduled_at": profile["scheduled_at"]}
            standalone = await self.request(client, "POST", "/publication-plans", 201, base="/api", json=body)
            rejected = await self.start(client, profile, 409)
            self.assertIn("duplicate", rejected["detail"]["sources"][0]["errors"])
            await self.request(client, "POST", f"/publication-plans/{standalone['id']}/cancel", base="/api")
            await self.start(client, profile)
            await self.request(client, "POST", "/publication-plans", 409, base="/api", json=body)
            self.sender.assert_not_awaited()

    async def test_timeout_holds_shared_key_and_operator_can_confirm(self):
        async with self.backend() as (client, _):
            await self.seed(client)
            profile, run = await self.live(client)
            self.sender.side_effect = TimeoutError("synthetic sensitive details")
            await self.request(client, "POST", "/coordinator/start", base="/api")
            await self.await_state(client, run, "review")
            errors = await self.request(client, "GET", "/errors", params={"run_id": run["id"]})
            async with asyncio.timeout(5):
                while not errors:
                    await asyncio.sleep(0.05)
                    errors = await self.request(client, "GET", "/errors", params={"run_id": run["id"]})
            self.assertEqual(errors[0]["category"], "timeout")
            self.assertNotIn("sensitive", str(errors))
            second = await self.profile(client, enabled=True)
            blocked = await self.start(client, second, 409)
            self.assertIn("duplicate", blocked["detail"]["sources"][0]["errors"])
            plan = (await self.request(client, "GET", f"/runs/{run['id']}/tasks"))[0]
            reconciled = await self.request(client, "POST", f"/plans/{plan['plan_id']}/confirm-outcome",
                                            json={"telegram_message_id": 99})
            self.assertEqual(reconciled["status"], "published")
            self.sender.assert_awaited_once()

    async def test_expired_slot_and_emergency_stop_recheck(self):
        async with self.backend() as (client, _):
            await self.seed(client)
            _, expired = await self.live(client)
            async with self.sessions() as db:
                await db.execute(update(MailingSlot).where(MailingSlot.run_id == expired["id"]).values(
                    expires_at=self.aware_now().replace(tzinfo=None) - timedelta(seconds=1),
                ))
                await db.commit()
            await self.request(client, "POST", "/coordinator/start", base="/api")
            self.assertEqual((await self.await_state(client, expired, "failed"))["status"], "completed")
            errors = await self.request(client, "GET", "/errors", params={"run_id": expired["id"]})
            self.assertEqual(errors[0]["category"], "publication_invalid")
            self.sender.assert_not_awaited()
            entered = asyncio.Event()
            ready = asyncio.Event()

            async def send(phone, chat_id, text, can_send):
                entered.set()
                await ready.wait()
                self.assertFalse(await can_send())
                raise PublicationNotSent("Stopped before dispatch")

            self.sender.side_effect = send
            profile, run = await self.live(client)
            await asyncio.wait_for(entered.wait(), 10)
            emergency = asyncio.create_task(client.post("/api/coordinator/emergency-stop"))
            try:
                async with asyncio.timeout(5):
                    while not (await client.get("/api/coordinator/status")).json()["automation"]["emergency_stopped"]:
                        await asyncio.sleep(0.05)
            finally:
                ready.set()
                self.assertEqual((await emergency).status_code, 200)
            await self.await_state(client, run, "failed")
            await self.start(client, profile, 409)
            self.sender.assert_awaited_once()

    async def test_flood_wait_and_slow_mode_hold_and_do_not_switch_accounts(self):
        for error in (FloodWaitError(request=None, capture=30), SlowModeWaitError(request=None, capture=30)):
            with self.subTest(error=type(error).__name__):
                await self.check_rate_limit(error)

    async def check_rate_limit(self, error):
        from models import CoordinatorRestriction

        async with self.backend() as (client, _):
            await self.seed(client)
            _, run = await self.live(client, account_ids=[1, 2])
            self.sender.reset_mock(side_effect=True)
            self.sender.side_effect = error
            await self.request(client, "POST", "/coordinator/start", base="/api")
            scope = "chat_operation" if isinstance(error, SlowModeWaitError) else "account"
            async with asyncio.timeout(5):
                while True:
                    async with self.sessions() as db:
                        restriction = await db.scalar(select(CoordinatorRestriction))
                        if restriction:
                            self.assertEqual(restriction.scope, scope)
                            self.assertGreater(restriction.retry_at, self.aware_now().replace(tzinfo=None))
                            task = await db.scalar(select(CoordinatorTask))
                            self.assertEqual((task.account_id, task.status), (1, "pending"))
                            self.assertEqual(task.last_error, "slow_mode" if isinstance(error, SlowModeWaitError) else "flood_wait")
                            break
                    await asyncio.sleep(0.05)
            self.assertFalse((await self.request(client, "GET", "/coordinator/status", base="/api"))["paused"])
            self.sender.assert_awaited_once()
            self.assertEqual((await self.request(client, "GET", f"/runs/{run['id']}"))["counts"], {"planned": 1})
            self.sender.side_effect = None
            self.sender.return_value = 100
            with patch("coordinator_service.check_telegram_account", new_callable=AsyncMock,
                       return_value={"connected": True}):
                async with self.sessions() as db:
                    past = self.aware_now().replace(tzinfo=None) - timedelta(seconds=1)
                    await db.execute(update(CoordinatorRestriction).values(retry_at=past))
                    await db.execute(update(CoordinatorTask).values(available_at=past))
                    await db.commit()
                await self.await_state(client, run, "published")
            self.assertEqual([call.args[0] for call in self.sender.await_args_list], ["0000001", "0000001"])
            await self.request(client, "POST", "/coordinator/emergency-stop", base="/api")
        async with self.engine.begin() as db:
            await db.run_sync(database.Base.metadata.drop_all)

    async def forum(self, topics):
        async with self.sessions() as db:
            await db.execute(update(TelegramChat).where(TelegramChat.telegram_chat_id == CHAT).values(forum=True))
            now = self.aware_now().replace(tzinfo=None)
            db.add_all(TelegramChatTopic(chat_id=CHAT, topic_id=topic_id, title=title, closed=closed, observed_at=now)
                       for topic_id, title, closed in topics)
            await db.commit()

    async def reasons(self, client, profile):
        result = await self.request(client, "POST", f"/profiles/{profile['id']}/simulate")
        return result, result["sources"][0]["errors"]

    async def test_forum_group_publishes_only_to_confirmed_job_topic(self):
        async with self.backend() as (client, _):
            await self.seed(client)
            await self.forum([])
            profile = await self.profile(client, enabled=True, dry_run=False)
            result, errors = await self.reasons(client, profile)
            self.assertFalse(result["eligible"])
            self.assertIn("forum_topics_unknown", errors)
            await self.forum([(1, "General", False), (5, "Знайомства", False), (7, "Вакансії", False),
                              (9, "Spam", False), (11, "Продаж авто", False)])
            self.assertIn("forum_topic_unconfirmed", (await self.reasons(client, profile))[1])
            path = f"/sources/{CHAT}/topic"
            data = await self.request(client, "GET", path)
            self.assertTrue(data["forum"])
            self.assertEqual((data["suggested"], data["confirmed"], data["reason"]), (7, None, "forum_topic_unconfirmed"))
            self.assertEqual({item["id"]: item["kind"] for item in data["topics"]},
                             {1: "other", 5: "excluded", 7: "job", 9: "excluded", 11: "excluded"})
            for unsuitable in (5, 9, 11, 404):
                await self.request(client, "PUT", path, 422, json={"topic_id": unsuitable})
            confirmed = await self.request(client, "PUT", path, json={"topic_id": 7})
            self.assertEqual((confirmed["confirmed"], confirmed["reason"]), (7, None))
            self.sender.assert_not_awaited()
            self.sender.side_effect = None
            self.sender.return_value = 77
            _, run = await self.live(client)
            await self.request(client, "POST", "/coordinator/start", base="/api")
            await self.await_state(client, run, "published")
            self.assertEqual(self.sender.await_args.kwargs.get("topic_id"), 7)
            journal = await self.request(client, "GET", f"/runs/{run['id']}/journal")
            row = journal[0]["rows"][0]
            self.assertEqual((row["title"], row["topic_id"], row["topic_title"]), (f"Fixture {CHAT}", 7, "Вакансії"))
            await self.request(client, "POST", "/coordinator/emergency-stop", base="/api")

    async def test_forum_without_single_open_job_topic_stays_in_reserve(self):
        async with self.backend() as (client, _):
            await self.seed(client)
            await self.forum([(1, "General", False), (3, "Робота", False), (4, "Job offers", False)])
            profile = await self.profile(client)
            self.assertIn("forum_topic_ambiguous", (await self.reasons(client, profile))[1])
            async with self.sessions() as db:
                await db.execute(update(TelegramChatTopic).where(TelegramChatTopic.topic_id == 4).values(title="Знайомства"))
                await db.execute(update(TelegramChatTopic).where(TelegramChatTopic.topic_id == 3).values(closed=True))
                await db.commit()
            self.assertIn("forum_topic_closed", (await self.reasons(client, profile))[1])
            await self.request(client, "PUT", f"/sources/{CHAT}/topic", 422, json={"topic_id": 3})
            async with self.sessions() as db:
                await db.execute(update(TelegramChatTopic).where(TelegramChatTopic.topic_id == 3).values(title="Флуд"))
                await db.commit()
            self.assertIn("forum_topic_missing", (await self.reasons(client, profile))[1])
            # Звичайна група (не форум) гілки не потребує й панелі гілок не має.
            async with self.sessions() as db:
                await db.execute(update(TelegramChat).values(forum=False))
                await db.commit()
            self.assertTrue((await self.reasons(client, profile))[0]["eligible"])
            self.assertIsNone((await self.request(client, "GET", f"/sources/{CHAT}/topic"))["reason"])
            self.sender.assert_not_awaited()

    async def test_unambiguous_topics_of_approved_groups_are_confirmed_in_bulk(self):
        async with self.backend() as (client, _):
            await self.seed(client)
            await self.forum([(1, "General", False), (5, "Вакансії", False), (6, "Spam", False)])
            others = {-10031: [(2, "Робота", False), (3, "Praca", False)],      # неоднозначно
                      -10032: [(2, "Знайомства", False), (4, "Авто", False)],   # немає гілки вакансій
                      -10033: [(7, "Job offers", False)]}                       # не погоджена група
            now = self.aware_now().replace(tzinfo=None)
            async with self.sessions() as db:
                for chat_id, topics in others.items():
                    db.add(TelegramChat(telegram_chat_id=chat_id, title=f"Forum {chat_id}", chat_type="supergroup",
                                        forum=True, observed_at=now))
                    await db.flush()
                    db.add_all(TelegramChatTopic(chat_id=chat_id, topic_id=topic_id, title=title, closed=closed,
                                                 observed_at=now) for topic_id, title, closed in topics)
                await db.commit()
            for chat_id in (-10031, -10032):
                policy = await self.request(client, "PUT", f"/publication-sources/{chat_id}", base="/api", json=self.policy_data)
                await self.request(client, "PUT", f"/sources/{chat_id}/approval", json={
                    "enabled": True, "rules_reviewed_at": policy["updated_at"]})
            selected = [CHAT, -10031, -10032, -10033]
            query = {"chat_ids": selected}
            summary = await self.request(client, "GET", "/sources/topic-summary", params=query)
            self.assertEqual((summary["forum"], summary["confirmed"], summary["ready"]), (4, 0, 1))
            self.assertEqual(summary["manual"], {"forum_topic_ambiguous": 1, "forum_topic_missing": 1,
                                                 "source_not_approved": 1})
            await self.request(client, "POST", "/sources/topics", 422, json={"chat_ids": selected})
            result = await self.request(client, "POST", "/sources/topics", json={
                "chat_ids": selected, "confirm_suggested_topics": True})
            self.assertEqual((result["newly_confirmed"], result["confirmed"], result["ready"]), (1, 1, 0))
            self.assertEqual((await self.request(client, "GET", f"/sources/{CHAT}/topic"))["confirmed"], 5)
            for chat_id in (-10031, -10032, -10033):
                self.assertIsNone((await self.request(client, "GET", f"/sources/{chat_id}/topic"))["confirmed"])
            # Погоджена гілка зберігається між запусками: повторне підтвердження не потрібне.
            again = await self.request(client, "GET", "/sources/topic-summary", params=query)
            self.assertEqual((again["confirmed"], again["ready"]), (1, 0))
            profile = await self.profile(client)
            self.assertTrue((await self.request(client, "POST", f"/profiles/{profile['id']}/simulate"))["eligible"])
            self.sender.assert_not_awaited()

    async def expire(self, run_id, *, paused_hours=None):
        """Час публікації минув дві години тому, вікно надсилання — півтори години тому."""
        now = self.aware_now().replace(tzinfo=None)
        async with self.sessions() as db:
            plans = select(MailingSlot.plan_id).where(MailingSlot.run_id == run_id)
            await db.execute(update(PublicationPlan).where(PublicationPlan.id.in_(plans)).values(
                scheduled_at=now - timedelta(hours=2)))
            await db.execute(update(MailingSlot).where(MailingSlot.run_id == run_id).values(
                expires_at=now - timedelta(hours=1, minutes=30)))
            if paused_hours is not None:
                await db.execute(update(MailingRun).where(MailingRun.id == run_id).values(
                    paused_at=now - timedelta(hours=paused_hours)))
            await db.commit()

    async def test_paused_run_keeps_unsent_publications_and_resume_shifts_schedule(self):
        async with self.backend() as (client, _):
            await self.seed(client)
            self.sender.side_effect = None
            self.sender.return_value = 77
            _, run = await self.live(client)
            path = f"/runs/{run['id']}"
            await self.request(client, "POST", path + "/pause")
            await self.expire(run["id"], paused_hours=3)
            await self.request(client, "POST", "/coordinator/start", base="/api")
            await asyncio.sleep(0.5)
            # Під час паузи прострочена публікація не позначається невдалою, а запуск не завершується.
            current = await self.request(client, "GET", path)
            self.assertEqual((current["status"], current["counts"]), ("paused", {"planned": 1}))
            self.sender.assert_not_awaited()
            resumed = await self.request(client, "POST", path + "/resume")
            check = resumed["resume_check"]
            self.assertEqual((check["planned"], check["not_current"], check["account_blocked"]), (1, 0, 0))
            self.assertAlmostEqual(check["shifted_seconds"], 3 * 3600, delta=60)
            async with self.sessions() as db:
                plan = await db.scalar(select(PublicationPlan).join(MailingSlot).where(MailingSlot.run_id == run["id"]))
                slot = await db.get(MailingSlot, plan.id)
                run_row = await db.get(MailingRun, run["id"])
            now = self.aware_now().replace(tzinfo=None)
            # Порядок і вікно надсилання збережено: публікація перенесена на годину вперед.
            self.assertAlmostEqual((plan.scheduled_at - now).total_seconds(), 3600, delta=60)
            self.assertEqual(slot.expires_at - plan.scheduled_at, timedelta(minutes=30))
            self.assertIsNone(run_row.paused_at)
            await self.make_due(run["id"])
            await self.await_state(client, run, "published")
            self.sender.assert_awaited_once()
            await self.request(client, "POST", "/coordinator/emergency-stop", base="/api")

    async def test_publication_expired_without_attempt_is_reported_as_skipped(self):
        async with self.backend() as (client, _):
            await self.seed(client)
            _, run = await self.live(client)
            await self.expire(run["id"])
            await self.request(client, "POST", "/coordinator/start", base="/api")
            await self.await_state(client, run, "failed")
            await self.request(client, "POST", "/coordinator/emergency-stop", base="/api")
            async with self.sessions() as db:
                slot = await db.scalar(select(MailingSlot).where(MailingSlot.run_id == run["id"]))
            self.assertEqual(slot.failure_reason, "not_sent_expired")
            account = (await self.request(client, "GET", f"/runs/{run['id']}/journal"))[0]
            self.assertEqual((account["failed"], account["skipped"], account["rows"][0]["attempted"]), (0, 1, False))
            summary = await self.request(client, "GET", "/stats/summary")
            self.assertEqual((summary["states"]["not_sent"], summary["states"]["failed"], summary["failed"],
                              summary["attempted"]), (1, 0, 0, 0))
            self.sender.assert_not_awaited()

    async def review_plan(self, client):
        _, run = await self.live(client)
        now = self.aware_now().replace(tzinfo=None)
        async with self.sessions() as db:
            plan_id = await db.scalar(select(MailingSlot.plan_id).where(MailingSlot.run_id == run["id"]))
            await db.execute(update(PublicationPlan).where(PublicationPlan.id == plan_id).values(
                status="review", account_id=2, started_at=now - timedelta(minutes=5), finished_at=now - timedelta(minutes=4)))
            await db.commit()
        return run, plan_id

    async def test_unknown_outcome_is_reconciled_from_group_history_without_resending(self):
        async with self.backend() as (client, _):
            await self.seed(client)
            run, plan_id = await self.review_plan(client)
            path = f"/runs/{run['id']}/review/reconcile"
            await self.request(client, "POST", path, 422, json={})
            with patch("mailing_api.find_own_publications", AsyncMock(return_value=[])) as history:
                result = await self.request(client, "POST", path, json={"confirm": True})
            self.assertEqual((result["not_found"], result["remaining"]), (1, 1))
            phone, chat_id, text, since, until = history.await_args.args
            self.assertEqual((phone, chat_id, text), ("0000002", CHAT, "Driver in Switzerland"))
            self.assertLess(since, until)
            row = (await self.request(client, "GET", f"/runs/{run['id']}/journal"))[0]["rows"][0]
            self.assertEqual((row["status"], row["reconcile_result"]), ("review", "not_found"))
            with patch("mailing_api.find_own_publications", AsyncMock(return_value=[51, 52])):
                self.assertEqual((await self.request(client, "POST", path, json={"confirm": True}))["ambiguous"], 1)
            with patch("mailing_api.find_own_publications", AsyncMock(side_effect=DialogSyncError("rate_limit", 30))):
                self.assertEqual((await self.request(client, "POST", path, json={"confirm": True}))["unavailable"], 1)
            with patch("mailing_api.find_own_publications", AsyncMock(return_value=[53])):
                found = await self.request(client, "POST", path, json={"confirm": True})
            self.assertEqual((found["found"], found["remaining"]), (1, 0))
            async with self.sessions() as db:
                plan = await db.get(PublicationPlan, plan_id)
                slot = await db.get(MailingSlot, plan_id)
            self.assertEqual((plan.status, plan.telegram_message_id, slot.reconcile_result, slot.check_state),
                             ("published", 53, "found", "pending"))
            # Акаунт без доступу до групи історію не читає: лише ручна звірка.
            async with self.sessions() as db:
                await db.execute(update(PublicationPlan).where(PublicationPlan.id == plan_id).values(
                    status="review", telegram_message_id=None))
                await db.execute(update(TelegramAccount).where(TelegramAccount.id == 2).values(status="not_connected"))
                await db.commit()
            with patch("mailing_api.find_own_publications", AsyncMock()) as history:
                result = await self.request(client, "POST", path, json={"confirm": True})
            history.assert_not_awaited()
            self.assertEqual(result["unavailable"], 1)
            self.sender.assert_not_awaited()

    async def test_closed_topic_during_publication_keeps_group_and_blocks_next_runs(self):
        async with self.backend() as (client, _):
            await self.seed(client)
            await self.forum([(1, "General", False), (7, "Praca", False)])
            await self.request(client, "PUT", f"/sources/{CHAT}/topic", json={"topic_id": 7})
            self.sender.side_effect = PublicationNotSent("Forum topic is closed", source_reason="forum_topic_closed")
            profile, run = await self.live(client)
            await self.request(client, "POST", "/coordinator/start", base="/api")
            await self.await_state(client, run, "failed")
            await self.request(client, "POST", "/coordinator/emergency-stop", base="/api")
            async with self.sessions() as db:
                slot = await db.scalar(select(MailingSlot).where(MailingSlot.run_id == run["id"]))
                self.assertEqual((slot.failure_reason, slot.topic_id), ("forum_topic_closed", 7))
                self.assertIsNone(await db.get(MailingGroupCategory, CHAT))
                self.assertTrue((await db.get(TelegramChatTopic, (CHAT, 7))).closed)
            self.assertIn("forum_topic_closed", (await self.reasons(client, profile))[1])
            self.sender.assert_awaited_once()

    async def test_additive_migration_uses_backup_and_is_repeatable(self):
        async with self.backend(automation_on=False) as (client, _):
            await self.seed(client)
        async with self.engine.begin() as db:
            await db.run_sync(lambda conn: database.Base.metadata.drop_all(
                conn, tables=[table for table in database.Base.metadata.sorted_tables if table.name.startswith("mailing_")],
            ))
            await db.exec_driver_sql(
                "CREATE TABLE mailing_profiles (id INTEGER PRIMARY KEY, name VARCHAR NOT NULL, "
                "revision VARCHAR NOT NULL, options JSON NOT NULL, archived_at DATETIME)"
            )
            await db.exec_driver_sql(
                "INSERT INTO mailing_profiles(id, name, revision, options) VALUES (7, 'Legacy fixture', 'old', '{}')"
            )
        with patch.object(database, "engine", self.engine):
            await database.init_db()
            await database.init_db()
        backups = list((self.db_path.parent / "backups").glob("*.db"))
        self.assertEqual(len(backups), 1)
        with closing(sqlite3.connect(backups[0])) as backup:
            self.assertEqual(backup.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            self.assertEqual(backup.execute("SELECT COUNT(*) FROM telegram_accounts").fetchone()[0], 2)
            self.assertIsNone(backup.execute("SELECT 1 FROM sqlite_master WHERE name='mailing_runs'").fetchone())
        restored = self.db_path.parent / "restored.db"
        restore(backups[0], restored, self.db_path.parent / "restore-backups")
        with closing(sqlite3.connect(restored)) as backup:
            self.assertEqual(backup.execute("SELECT COUNT(*) FROM telegram_accounts").fetchone()[0], 2)
        async with self.sessions() as db:
            self.assertEqual(len(list(await db.scalars(select(TelegramAccount)))), 2)
            self.assertEqual(list(await db.scalars(select(MailingRun))), [])
            legacy = await db.get(MailingProfile, 7)
            self.assertEqual((legacy.name, legacy.created_at, legacy.updated_at), ("Legacy fixture", None, None))
