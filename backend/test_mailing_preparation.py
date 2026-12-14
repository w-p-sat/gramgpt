"""Підготовка груп чат-розсилок: імпорт, членство, вступ за підтвердженням, CAPTCHA, обмеження Telegram.

Усі звернення до Telegram підмінені: реальних вступів, читань і розсилок немає.
"""

import asyncio
import csv
import io
import unittest
from contextlib import asynccontextmanager
from datetime import timedelta
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from sqlalchemy import select, update
from telethon import errors

import test_mailing_api as base
from models import AutomationControl
from mailing_models import MailingAssignment, MailingImportReference, MailingMembership, MailingSourceApproval
from mailing_preparation import JOIN_INTERVAL, GroupProbe, join_failure, preparation_step
from models import (
    CoordinatorRestriction, PublicationPlan, TelegramAccount, RecruitingSourcePolicy, TelegramAccountChat, TelegramChat,
    TelegramChatTopic, TelegramSourcePermission,
)
from mailing_topics import Topic
from telegram_service import AccountDialog, DialogSyncError

ROOT = base.ROOT
CHAT = base.CHAT
A, B, C, P = -30001, -30002, -30003, -30004
HELPERS = ("make_queue", "backend", "request", "seed", "aware_now", "approve", "profile_body",
           "profile", "start", "make_due", "await_state", "live")


@asynccontextmanager
async def idle_worker(_sessions):
    yield None


def probe(chat, *, member=True, send=True, muted=False, forbidden=False, kind="supergroup", username=None):
    rights = {"can_read": True, "can_send_text": send}
    dialog = AccountDialog(chat, f"Група {abs(chat)}", username, kind, rights) if member else None
    return GroupProbe(chat, f"Група {abs(chat)}", username, kind, member, False, dialog, muted, forbidden)


class MailingPreparationTests(unittest.IsolatedAsyncioTestCase):
    locals().update({name: base.MailingAPITests.__dict__[name] for name in HELPERS})

    async def asyncSetUp(self):
        await base.MailingAPITests.asyncSetUp(self)
        # Фоновий виконавець вимкнено: кроки викликаються в тесті явно й детерміновано.
        self.enterContext(patch("main.preparation_worker", idle_worker))
        self.join = self.enterContext(patch("mailing_preparation.join_mailing_group", new_callable=AsyncMock))
        self.join.side_effect = AssertionError("Unexpected join")
        self.probe = self.enterContext(patch("mailing_preparation.probe_mailing_group", new_callable=AsyncMock))
        self.probe.side_effect = AssertionError("Unexpected Telegram read")
        self.enterContext(patch("mailing_preparation.RESOLVE_PAUSE", 0))
        self.enterContext(patch("mailing_preparation.REFRESH_PAUSE", 0))

    def now(self):
        return self.aware_now().replace(tzinfo=None)

    async def add_groups(self, chats, *, members=(), approved=True, username=True, rules="Synthetic permission"):
        now = self.now()
        async with self.sessions() as db:
            db.add_all(TelegramChat(telegram_chat_id=chat, title=f"Група {abs(chat)}",
                                    username=f"g{abs(chat)}" if username else None,
                                    chat_type="supergroup", observed_at=now) for chat in chats)
            await db.flush()
            db.add_all(TelegramAccountChat(account_id=account, telegram_chat_id=chat, active=True,
                                           rights={"can_read": True, "can_send_text": True}, last_seen_at=now)
                       for chat in chats for account in members)
            if approved:
                db.add_all(RecruitingSourcePolicy(telegram_chat_id=chat, rules=rules, timezone="Europe/Kyiv",
                                                  max_posts_per_day=2, updated_at=now) for chat in chats)
                db.add_all(TelegramSourcePermission(telegram_chat_id=chat, operation="recruiting_publication",
                                                    allowed=True) for chat in chats)
                db.add_all(MailingSourceApproval(chat_id=chat, revision=uuid4().hex, policy_updated_at=now, enabled=True,
                                                 allow_photo=False, allow_video=False, min_interval_minutes=60,
                                                 hours=None) for chat in chats)
            await db.commit()

    async def view(self, client, profile):
        result = await self.request(client, "GET", f"/profiles/{profile['id']}/preparation")
        return result, {group["chat_id"]: group for group in result["groups"]}

    async def automation(self, enabled):
        async with self.sessions() as db:
            await db.execute(update(AutomationControl).where(AutomationControl.id == 1).values(enabled=enabled))
            await db.commit()

    async def membership(self, account_id, chat_id):
        async with self.sessions() as db:
            return await db.get(MailingMembership, (account_id, chat_id))

    async def step(self, minutes=0):
        return await preparation_step(self.sessions, instant=self.now() + timedelta(minutes=minutes))

    # Імпорт @username і t.me-посилань безпосередньо в кампанію та пошук нових груп у Telegram.
    async def test_import_links_into_campaign_and_resolve_unknown_groups(self):
        async with self.backend() as (client, _):
            await self.seed(client)
            await self.add_groups([A])
            profile = await self.profile(client, account_ids=[1, 2])
            result = await self.request(client, "POST", f"/profiles/{profile['id']}/preparation/import", json={"entries": [
                f"https://t.me/g{abs(A)}\n@fixture_group", "@new_group https://t.me/+InviteHash", "t.me/joinchat/abc",
                "not_a_link!", str(-22), "@new_group", "-777",
            ]})
            self.assertEqual((result["added"], result["already"]), (1, 1))
            self.assertEqual(result["pending"], ["@new_group"])
            self.assertEqual(sorted(item["reason"] for item in result["invalid"]),
                             ["invalid_reference", "invite_link", "invite_link", "not_group", "unknown_id"])
            self.assertEqual(result["profile"]["chat_ids"], [CHAT, A])
            await self.request(client, "POST", f"/profiles/{profile['id']}/preparation/resolve", 422, json={})
            self.probe.side_effect = None
            self.probe.return_value = probe(-30099, member=True, username="new_group")
            resolved = await self.request(client, "POST", f"/profiles/{profile['id']}/preparation/resolve",
                                          json={"confirm": True})
            self.assertEqual((resolved["resolved"], resolved["added"]), (1, 1))
            self.probe.assert_awaited_once_with("0000001", "@new_group")
            self.assertEqual(resolved["profile"]["chat_ids"], [CHAT, A, -30099])
            async with self.sessions() as db:
                chat = await db.get(TelegramChat, -30099)
                reference = await db.get(MailingImportReference, (profile["id"], "@new_group"))
                member = await db.get(TelegramAccountChat, (1, -30099))
            self.assertEqual((chat.username, chat.chat_type, reference.status), ("new_group", "supergroup", "resolved"))
            self.assertTrue(member.active)
            await self.request(client, "POST", f"/profiles/{profile['id']}/preparation/resolve", 409, json={"confirm": True})
            self.join.assert_not_awaited()

    # Наявне членство, синхронізація та резерв без блокування кампанії.
    async def test_account_source_modes_use_membership_and_confirmed_import(self):
        async with self.backend() as (client, _):
            await self.seed(client)
            profile = await self.profile(client, account_ids=[1, 2],
                                         account_group_sources={"1": "existing", "2": "imported"})
            before = await self.request(client, "POST", f"/profiles/{profile['id']}/simulate")
            self.assertEqual(before["sources"][0]["eligible_account_ids"], [1])
            result = await self.request(client, "POST", f"/profiles/{profile['id']}/preparation/import",
                                        json={"entries": ["https://t.me/fixture_group"]})
            self.assertEqual((result["added"], result["already"]), (0, 1))
            after = await self.request(client, "POST", f"/profiles/{profile['id']}/simulate")
            self.assertEqual(after["sources"][0]["eligible_account_ids"], [1, 2])
            self.join.assert_not_awaited()

    async def test_empty_campaign_can_be_saved_synced_and_completed(self):
        async with self.backend() as (client, _):
            await self.seed(client)
            draft = await self.request(client, "POST", "/profiles", 201, json={"name": "Чернетка"})
            path = f"/profiles/{draft['id']}"
            self.assertEqual(draft["account_ids"], [])
            self.assertEqual(draft["chat_ids"], [])
            self.assertEqual(draft["library_materials"], [])
            self.assertIsNone(draft["scheduled_at"])
            draft_fields = {"name": draft["name"], "account_ids": [2], "enabled": True}
            await self.request(client, "PUT", path, json=draft_fields)
            preview = await self.request(client, "POST", f"{path}/simulate")
            self.assertFalse(preview["eligible"])
            self.assertEqual(set(preview["missing_fields"]), {"chat_ids", "vacancy_id", "template_id", "scheduled_at"})
            await self.request(client, "POST", f"{path}/start", 409, json={})
            dialogs = [AccountDialog(A, "Нова група", "new_draft_group", "supergroup",
                                     {"can_read": True, "can_send_text": True})]
            with patch("chat_sync_service.list_account_dialogs", AsyncMock(return_value=dialogs)) as fetch:
                result = await self.request(client, "POST", f"{path}/preparation/sync")
            fetch.assert_awaited_once()
            self.assertTrue(result["sync"][0]["synced"])
            catalog = await self.request(client, "GET", "/sources/page", params={
                "scope": "memberships", "account_ids": 2,
            })
            self.assertEqual([group["telegram_chat_id"] for group in catalog], [A])
            large_catalog = await self.request(client, "POST", "/sources/memberships", json={
                "account_ids": list(range(2, 502)),
            })
            self.assertEqual([group["telegram_chat_id"] for group in large_catalog], [A])
            completed = await self.request(client, "PUT", path, json=self.profile_body(
                **draft_fields, chat_ids=[A],
            ))
            self.assertEqual(completed["id"], draft["id"])
            preview = await self.request(client, "POST", f"{path}/simulate")
            self.assertEqual(preview["sources"][0]["errors"], ["source_not_approved"])
            policy = await self.request(client, "PUT", f"/publication-sources/{A}", base="/api", json=self.policy_data)
            await self.request(client, "PUT", f"/sources/{A}/approval", json={
                "enabled": True, "rules_reviewed_at": policy["updated_at"],
            })
            self.assertTrue((await self.request(client, "POST", f"{path}/simulate"))["eligible"])
            await self.request(client, "POST", f"{path}/start", 201, json={})
            self.join.assert_not_awaited()
            self.sender.assert_not_awaited()

    async def test_existing_membership_reserve_and_sync_without_rejoin(self):
        async with self.backend() as (client, _):
            await self.seed(client)
            await self.add_groups([A])
            await self.add_groups([B], members=[2], approved=False)
            profile = await self.profile(client, enabled=True, dry_run=False, account_ids=[1, 2], chat_ids=[CHAT, A, B],
                                         max_groups_per_account=2)
            preview = await self.request(client, "POST", f"/profiles/{profile['id']}/simulate")
            self.assertTrue(preview["eligible"])
            self.assertEqual({item["chat_id"]: item["reason"] for item in preview["reserve"]},
                             {A: "no_account", B: "source_not_approved"})
            run = await self.start(client, profile, confirm_publish=True, confirm_recruiters=True,
                                   approval_token=preview["approval_token"])
            async with self.sessions() as db:
                plans = list(await db.scalars(select(PublicationPlan.chat_id)))
                reserve = {row.chat_id: row.reserve_reason for row in await db.scalars(
                    select(MailingAssignment).where(MailingAssignment.run_id == run["id"],
                                                    MailingAssignment.account_id.is_(None)))}
            self.assertEqual(plans, [CHAT])
            self.assertEqual(reserve, {A: "no_account", B: "source_not_approved"})
            await self.request(client, "POST", f"/runs/{run['id']}/stop")
            result, groups = await self.view(client, profile)
            self.assertEqual((groups[CHAT]["status"], groups[A]["status"], groups[B]["status"]),
                             ("ready", "not_member", "posting_allowed"))
            self.assertEqual((groups[A]["joinable"], groups[A]["join_account_id"]), (True, 1))
            self.assertEqual((groups[B]["joinable"], groups[B]["reason"]), (False, "source_not_approved"))
            self.assertEqual(result["summary"]["memberships"]["member"], 3)
            now = self.now()
            async with self.sessions() as db:
                db.add(MailingMembership(account_id=1, chat_id=A, status="join_queued", requested_at=now, updated_at=now))
                await db.commit()

            async def manual_join(db, account):
                # Оператор уже вступив до групи вручну: синхронізація бачить членство.
                if account.id == 1:
                    db.add(TelegramAccountChat(account_id=1, telegram_chat_id=A, active=True,
                                               rights={"can_read": True, "can_send_text": True}, last_seen_at=now))
                    await db.commit()
                return SimpleNamespace(chats=[A] if account.id == 1 else [])

            with patch("mailing_preparation.sync_account_chats", AsyncMock(side_effect=manual_join)) as sync:
                synced = await self.request(client, "POST", f"/profiles/{profile['id']}/preparation/sync")
            self.assertEqual(sync.await_count, 2)
            self.assertTrue(all(item["synced"] for item in synced["sync"]))
            self.assertIsNone(await self.membership(1, A))
            groups = {group["chat_id"]: group for group in synced["groups"]}
            self.assertEqual((groups[A]["status"], groups[A]["joinable"]), ("ready", False))
            self.join.assert_not_awaited()
            preview = await self.request(client, "POST", f"/profiles/{profile['id']}/simulate")
            self.assertEqual({item["chat_id"] for item in preview["reserve"]}, {B})

    # Вступ лише за підтвердженням, ліміт груп на акаунт, автоматизація, перевірка нового учасника.
    async def test_join_after_confirmation_with_limits_and_new_member_check(self):
        async with self.backend() as (client, _):
            await self.seed(client)
            await self.add_groups([A, B, C])
            await self.add_groups([P], username=False)
            profile = await self.profile(client, account_ids=[1, 2], chat_ids=[CHAT, A, B, C, P], max_groups_per_account=2)
            _, groups = await self.view(client, profile)
            self.assertEqual({chat: groups[chat]["join_account_id"] for chat in (A, B, C, P)}, {A: 1, B: 2, C: None, P: None})
            self.assertEqual((groups[C]["join_reason"], groups[P]["join_reason"]), ("account_group_limit", "private_group"))
            path = f"/profiles/{profile['id']}/preparation/join"
            await self.request(client, "POST", path, 422, json={"chat_ids": [A]})
            queued = await self.request(client, "POST", path, json={"confirm": True, "chat_ids": [A, B, C, P]})
            self.assertEqual(sorted((item["chat_id"], item["account_id"]) for item in queued["queued"]), [(B, 2), (A, 1)])
            self.assertEqual({item["chat_id"] for item in queued["skipped"]}, {C, P})
            await self.automation(False)
            self.assertFalse(await self.step())
            self.join.assert_not_awaited()
            await self.automation(True)
            self.join.side_effect = None
            self.join.return_value = ("joined", None)
            self.assertTrue(await self.step())
            self.assertTrue(await self.step())
            self.assertFalse(await self.step())
            self.assertEqual(sorted(call.args for call in self.join.await_args_list),
                             [("0000001", f"g{abs(A)}"), ("0000002", f"g{abs(B)}")])
            row = await self.membership(1, A)
            self.assertEqual((row.status, row.verified_at is None), ("joined", True))
            _, groups = await self.view(client, profile)
            self.assertEqual((groups[A]["status"], groups[A]["reason"]), ("joined", "new_member_check"))
            # Навіть якщо синхронізація вже бачить членство, публікація заборонена до перевірки нового учасника.
            async with self.sessions() as db:
                db.add(TelegramAccountChat(account_id=1, telegram_chat_id=A, active=True,
                                           rights={"can_read": True, "can_send_text": True}, last_seen_at=self.now()))
                await db.commit()
            preview = await self.request(client, "POST", f"/profiles/{profile['id']}/simulate")
            reserve = {item["chat_id"]: item["reason"] for item in preview["reserve"]}
            self.assertEqual((reserve[A], reserve[B]), ("no_account", "no_account"))
            self.probe.side_effect = lambda phone, reference: probe(A if reference == f"@g{abs(A)}" else B)
            self.assertFalse(await self.step(minutes=5))
            self.assertTrue(await self.step(minutes=11))
            self.assertTrue(await self.step(minutes=11))
            self.assertEqual(self.probe.await_count, 2)
            _, groups = await self.view(client, profile)
            self.assertEqual((groups[A]["status"], groups[B]["status"]), ("ready", "ready"))
            preview = await self.request(client, "POST", f"/profiles/{profile['id']}/simulate")
            assigned = {item["chat_id"]: item["assigned_account_id"] for item in preview["sources"]}
            self.assertEqual((assigned[A], assigned[B]), (1, 2))

    async def test_joins_are_spaced_per_account(self):
        async with self.backend() as (client, _):
            await self.seed(client)
            await self.add_groups([A, B])
            profile = await self.profile(client, account_ids=[1], chat_ids=[A, B], max_groups_per_account=5)
            await self.request(client, "POST", f"/profiles/{profile['id']}/preparation/join",
                               json={"confirm": True, "chat_ids": [A, B]})
            self.join.side_effect = None
            self.join.return_value = ("joined", None)
            self.assertTrue(await self.step())
            self.assertFalse(await self.step(minutes=1))
            self.assertEqual(self.join.await_count, 1)
            self.assertTrue(await self.step(minutes=JOIN_INTERVAL.total_seconds() / 60 + 1))
            self.assertEqual(self.join.await_count, 2)

    # CAPTCHA та заявки на вступ: без обходу, з ручним оновленням статусу.
    async def test_admin_approval_and_manual_captcha(self):
        async with self.backend() as (client, _):
            await self.seed(client)
            await self.add_groups([A])
            profile = await self.profile(client, account_ids=[2], chat_ids=[CHAT, A])
            await self.request(client, "POST", f"/profiles/{profile['id']}/preparation/join",
                               json={"confirm": True, "chat_ids": [A]})
            self.join.side_effect = errors.InviteRequestSentError(request=None)
            self.assertTrue(await self.step())
            _, groups = await self.view(client, profile)
            self.assertEqual((groups[A]["status"], groups[A]["reason"]), ("join_pending", "admin_approval"))
            self.probe.side_effect = None
            self.probe.return_value = probe(A, member=False)
            self.assertTrue(await self.step(minutes=31))
            self.assertEqual((await self.membership(2, A)).status, "join_pending")
            self.probe.return_value = probe(A, send=False, muted=True)
            self.assertTrue(await self.step(minutes=62))
            row = await self.membership(2, A)
            self.assertEqual((row.status, row.verified_at), ("joined", None))
            self.assertTrue(await self.step(minutes=73))
            _, groups = await self.view(client, profile)
            self.assertEqual((groups[A]["status"], groups[A]["reason"]), ("captcha_required", "new_member_restricted"))
            check = f"/preparation/memberships/2/{A}/check"
            await self.request(client, "POST", check, 422, json={})
            self.probe.return_value = probe(A)
            outcome = await self.request(client, "POST", check, json={"confirm": True})
            self.assertEqual((outcome["membership"], outcome["status"]), ("joined", "ready"))
            # Оператор бачить CAPTCHA в уже наявній групі: публікації заборонені до перевірки.
            await self.request(client, "POST", f"/preparation/memberships/2/{CHAT}/captcha")
            preview = await self.request(client, "POST", f"/profiles/{profile['id']}/simulate")
            self.assertIn(CHAT, {item["chat_id"] for item in preview["reserve"]})
            outcome = await self.request(client, "POST", f"/preparation/memberships/2/{CHAT}/check", json={"confirm": True})
            self.assertEqual(outcome["status"], "ready")
            self.join.assert_awaited_once()

    # Обмеження Telegram під час вступу: збереження після перезапуску й без передачі іншим акаунтам.
    async def test_join_restrictions_persist_and_are_not_rerouted(self):
        async with self.backend() as (client, _):
            await self.seed(client)
            await self.add_groups([A, B])
            profile = await self.profile(client, account_ids=[1, 2], chat_ids=[A, B], max_groups_per_account=1)
            await self.request(client, "POST", f"/profiles/{profile['id']}/preparation/join",
                               json={"confirm": True, "chat_ids": [A, B]})

            async def refuse(phone, username):
                if phone == "0000001":
                    raise errors.FloodWaitError(request=None, capture=600)
                raise errors.PeerFloodError(request=None)
            self.join.side_effect = refuse
            self.assertTrue(await self.step())
            self.assertTrue(await self.step())
            self.assertFalse(await self.step(minutes=5))
            self.assertEqual([call.args for call in self.join.await_args_list],
                             [("0000001", f"g{abs(A)}"), ("0000002", f"g{abs(B)}")])
        async with self.backend() as (client, _):
            _, groups = await self.view(client, profile)
            self.assertEqual((groups[A]["status"], groups[A]["reason"]), ("telegram_restricted", "flood_wait"))
            self.assertEqual((groups[B]["status"], groups[B]["reason"]), ("telegram_restricted", "spam_block"))
            accounts = {item["account_id"]: item for item in await self.request(client, "GET", "/stats/accounts")}
            self.assertEqual(accounts[1]["join_reason"], "flood_wait")
            self.assertEqual((accounts[2]["reason"], accounts[2]["needs_confirmation"]), ("spam_block", True))
            stats = await self.request(client, "GET", "/stats/preparation")
            self.assertEqual({item["account_id"] for item in stats["restrictions"]}, {1, 2})
            async with self.sessions() as db:
                scopes = {(row.scope, row.subject_id, row.reason) for row in await db.scalars(select(CoordinatorRestriction))}
            self.assertEqual(scopes, {("mailing_join", 1, "flood_wait"), ("account", 2, "spam_block")})
            # PEER_FLOOD під час вступу — підтверджений антиспам-статус з операцією «вступ».
            status = (await self.request(client, "GET", "/account-status", base="/api"))["accounts"]
            status = {row["id"]: row for row in status}
            self.assertEqual((status[2]["status"], status[2]["antispam"]["operation"]), ("spam_block", "join"))
            self.assertEqual(status[1]["antispam"]["state"], "unchecked")
            self.join.side_effect = None
            self.join.return_value = ("joined", None)
            self.assertFalse(await self.step(minutes=9))
            self.assertTrue(await self.step(minutes=11))
            self.assertEqual(self.join.await_args.args, ("0000001", f"g{abs(A)}"))
            self.assertEqual((await self.membership(2, B)).status, "telegram_restricted")
            self.assertEqual(self.join.await_count, 3)

    async def test_confirmed_spam_block_stops_joins(self):
        async with self.backend() as (client, _):
            await self.seed(client)
            await self.add_groups([A])
            profile = await self.profile(client, account_ids=[1], chat_ids=[A])
            await self.request(client, "POST", f"/profiles/{profile['id']}/preparation/join",
                               json={"confirm": True, "chat_ids": [A]})
            await self.request(client, "PUT", "/account-status/1", base="/api", json={"state": "spam_block"})
            self.assertFalse(await self.step())
            self.join.assert_not_awaited()
            self.assertEqual((await self.membership(1, A)).status, "join_queued")
            # Після підтвердженої відсутності обмежень вступ відбувається тим самим акаунтом.
            await self.request(client, "PUT", "/account-status/1", base="/api", json={"state": "clear"})
            self.join.side_effect = None
            self.join.return_value = ("joined", None)
            self.assertTrue(await self.step())
            self.assertEqual(self.join.await_args.args, ("0000001", f"g{abs(A)}"))

    def test_join_failure_mapping(self):
        self.assertEqual(join_failure(errors.ChannelsTooMuchError(request=None))[:2], ("telegram_restricted", "channels_too_much"))
        self.assertEqual(join_failure(errors.ChannelsTooMuchError(request=None))[2][0], "mailing_join")
        self.assertEqual(join_failure(errors.UserBannedInChannelError(request=None))[2][:2], ("account", "account_banned"))
        self.assertEqual(join_failure(errors.AuthKeyUnregisteredError(request=None))[2][:2], ("account", "account_unauthorized"))
        self.assertEqual(join_failure(errors.ChannelPrivateError(request=None)), ("join_failed", "join_forbidden", None))
        self.assertEqual(join_failure(errors.InviteRequestSentError(request=None))[0], "join_pending")
        self.assertIsNone(join_failure(TimeoutError()))

    # Відкликання дозволу на публікацію перед вступом.
    async def test_revoked_permission_cancels_join_without_telegram(self):
        async with self.backend() as (client, _):
            await self.seed(client)
            await self.add_groups([A])
            profile = await self.profile(client, account_ids=[1], chat_ids=[A])
            await self.request(client, "POST", f"/profiles/{profile['id']}/preparation/join",
                               json={"confirm": True, "chat_ids": [A]})
            async with self.sessions() as db:
                await db.execute(update(TelegramSourcePermission).where(
                    TelegramSourcePermission.telegram_chat_id == A).values(allowed=False))
                await db.commit()
            self.assertTrue(await self.step())
            row = await self.membership(1, A)
            self.assertEqual((row.status, row.reason), ("join_failed", "source_not_approved"))
            self.join.assert_not_awaited()

    # Нова перевірка учасника блокує вже заплановану реальну публікацію.
    async def test_membership_hold_blocks_live_publication_until_checked(self):
        async with self.backend() as (client, _):
            await self.seed(client)
            _, run = await self.live(client)
            await self.request(client, "POST", f"/preparation/memberships/2/{CHAT}/captcha")
            self.sender.side_effect = None
            self.sender.return_value = 77
            await self.request(client, "POST", "/coordinator/start", base="/api")
            await asyncio.sleep(2)
            self.sender.assert_not_awaited()
            async with self.sessions() as db:
                self.assertEqual(await db.scalar(select(PublicationPlan.status)), "planned")
            self.probe.side_effect = None
            self.probe.return_value = probe(CHAT, username="fixture_group")
            await self.request(client, "POST", f"/preparation/memberships/2/{CHAT}/check", json={"confirm": True})
            await self.await_state(client, run, "published")
            await self.request(client, "POST", "/coordinator/stop", base="/api")
            self.sender.assert_awaited_once()

    # Статистика підготовки: фільтри й експорт без дублікатів.
    async def test_preparation_statistics_filters_and_exports(self):
        async with self.backend() as (client, _):
            await self.seed(client)
            await self.add_groups([A, B])
            await self.add_groups([C], members=[1], approved=False)
            first = await self.profile(client, name="Перша", account_ids=[1, 2], chat_ids=[CHAT, A, C])
            await self.profile(client, name="Друга", account_ids=[1], chat_ids=[CHAT, B])
            now = self.now()
            async with self.sessions() as db:
                db.add(MailingMembership(account_id=2, chat_id=A, status="join_pending", reason="admin_approval",
                                         requested_at=now, updated_at=now))
                db.add(MailingMembership(account_id=1, chat_id=B, status="captcha_required", reason="manual_captcha",
                                         updated_at=now))
                db.add(TelegramAccountChat(account_id=1, telegram_chat_id=B, active=True,
                                           rights={"can_read": True, "can_send_text": False}, last_seen_at=now))
                await db.commit()
            stats = await self.request(client, "GET", "/stats/preparation")
            summary = stats["summary"]
            self.assertEqual(summary["groups"], 4)
            self.assertEqual((summary["ready"], summary["join_requests"]), (1, 1))
            self.assertEqual(summary["by_status"]["captcha_required"], 1)
            self.assertEqual(summary["by_status"]["posting_allowed"], 1)
            self.assertEqual(summary["manual"], 2)
            self.assertEqual(summary["reasons"]["source_not_approved"], 1)
            ready = await self.request(client, "GET", "/stats/preparation", params={"status": "ready"})
            self.assertEqual([row["chat_id"] for row in ready["rows"]], [CHAT])
            self.assertEqual(sorted(ready["rows"][0]["campaigns"]), ["Друга", "Перша"])
            pending = await self.request(client, "GET", "/stats/preparation", params={"membership": "join_pending"})
            self.assertEqual([row["chat_id"] for row in pending["rows"]], [A])
            scoped = await self.request(client, "GET", "/stats/preparation", params={"profile_id": first["id"], "account_id": 2})
            self.assertEqual({row["chat_id"] for row in scoped["rows"]}, {CHAT, A, C})
            self.assertTrue(all(len(row["accounts"]) == 1 for row in scoped["rows"]))
            response = await client.get(ROOT + "/stats/preparation/export", params={"kind": "memberships", "format": "csv"})
            rows = list(csv.DictReader(io.StringIO(response.text.lstrip("﻿"))))
            keys = [(row["chat_id"], row["account_id"]) for row in rows]
            self.assertEqual(len(keys), len(set(keys)))
            self.assertIn((str(A), "2"), keys)
            self.assertEqual({row["membership"] for row in rows if row["chat_id"] == str(B)}, {"captcha_required"})
            text = (await client.get(ROOT + "/stats/preparation/export", params={
                "kind": "groups", "format": "txt", "status": "captcha_required"})).text.split()
            self.assertEqual(text, [f"https://t.me/g{abs(B)}"])
            all_groups = (await client.get(ROOT + "/stats/preparation/export", params={"kind": "memberships", "format": "txt"})).text.split()
            self.assertEqual(len(all_groups), len(set(all_groups)))
            xlsx = await client.get(ROOT + "/stats/preparation/export", params={"kind": "groups", "format": "xlsx"})
            self.assertEqual((xlsx.status_code, xlsx.content[:2]), (200, b"PK"))

    # Ручні запити читання інших модулів і перевірки публікацій враховують обмеження акаунта.
    async def test_manual_reads_respect_account_restrictions(self):
        async with self.backend() as (client, _):
            await self.seed(client)
            async with self.sessions() as db:
                db.add(CoordinatorRestriction(scope="account", subject_id=1, operation="", reason="spam_block",
                                              retry_at=self.now() + timedelta(hours=1)))
                await db.commit()
            with patch("main.get_post_comments", AsyncMock(side_effect=AssertionError("Telegram read"))):
                response = await client.post("/api/accounts/1/comments", json={"channel": "x", "post_id": 1})
            self.assertEqual(response.status_code, 409, response.text)
            await self.request(client, "POST", f"/preparation/memberships/1/{CHAT}/check", 409, json={"confirm": True})
            profile = await self.profile(client, account_ids=[1])
            synced = await self.request(client, "POST", f"/profiles/{profile['id']}/preparation/sync")
            self.assertEqual(synced["sync"][0]["reason"], "account_restricted")
            self.probe.assert_not_awaited()

    async def refresh_done(self, client, profile):
        for _ in range(500):
            state = await self.request(client, "GET", f"/profiles/{profile['id']}/preparation/refresh")
            if state["status"] not in ("running", "stopping"):
                return state
            await asyncio.sleep(0.01)
        self.fail("Перевірка статусів не завершилася")

    async def approvals(self):
        async with self.sessions() as db:
            return sorted((row.chat_id, row.revision, row.enabled) for row in await db.scalars(select(MailingSourceApproval)))

    # Масове оновлення статусів: лише читання, без вступу, без повідомлень і без зміни погоджень.
    async def test_bulk_status_refresh_reads_without_join_or_send(self):
        async with self.backend() as (client, _):
            await self.seed(client, accounts=3)
            await self.add_groups([A, B, C], members=[1])
            await self.add_groups([P])
            now = self.now()
            async with self.sessions() as db:
                db.add_all([
                    TelegramAccountChat(account_id=2, telegram_chat_id=A, active=True,
                                        rights={"can_read": True, "can_send_text": True}, last_seen_at=now),
                    TelegramAccountChat(account_id=2, telegram_chat_id=B, active=True,
                                        rights={"can_read": True, "can_send_text": True}, last_seen_at=now),
                    MailingMembership(account_id=2, chat_id=B, status="joined", joined_at=now, verified_at=None,
                                      verify_after=now + timedelta(minutes=10), updated_at=now),
                    MailingMembership(account_id=2, chat_id=C, status="captcha_required", reason="manual_captcha",
                                      updated_at=now),
                    MailingMembership(account_id=1, chat_id=P, status="join_pending", reason="admin_approval",
                                      updated_at=now),
                ])
                await db.commit()
            profile = await self.profile(client, account_ids=[1, 2, 3], chat_ids=[CHAT, A, B, C, P])
            async with self.sessions() as db:
                await db.execute(update(TelegramAccount).where(TelegramAccount.id == 3).values(enabled=False))
                await db.commit()
            before = await self.approvals()
            path = f"/profiles/{profile['id']}/preparation/refresh"
            await self.request(client, "POST", path, 422, json={})
            self.assertEqual((await self.request(client, "GET", path))["status"], "idle")

            async def read(phone, reference):
                if phone == "0000002":
                    raise DialogSyncError("rate_limit", 60, scope="account")
                forum = replace(probe(C), forum=True, topics=(Topic(1, "General"), Topic(7, "Вакансії", closed=True)))
                return {CHAT: probe(CHAT, send=False, forbidden=True), A: probe(A, member=False), B: probe(-39999),
                        C: forum, "@g30004": probe(P)}[reference]

            self.probe.side_effect = read
            started = await self.request(client, "POST", path, 202, json={"confirm": True})
            self.assertEqual((started["scope"], started["total"]), ("all", 5))
            state = await self.refresh_done(client, profile)
            self.assertEqual(state["status"], "finished")
            self.assertEqual((state["checked"], state["reads"], state["updated"]), (5, 6, 4))
            self.assertEqual(sorted((item["chat_id"], item["account_id"], item["reason"]) for item in state["errors"]),
                             sorted([(CHAT, 2, "flood_wait"), (A, 2, "flood_wait"), (B, 1, "group_mismatch")]))
            self.assertEqual(sorted((item["chat_id"], item["account_id"], item["reason"]) for item in state["skipped"]),
                             sorted([(CHAT, 3, "disabled"), (B, 2, "new_member_check"), (C, 2, "manual_captcha")]))
            # Акаунт з FloodWait більше не читає групи, а його перевірки не передаються іншим акаунтам.
            self.assertEqual([call.args[0] for call in self.probe.await_args_list].count("0000002"), 1)
            self.assertEqual([call.args for call in self.probe.await_args_list if call.args[0] == "0000001"],
                             [("0000001", CHAT), ("0000001", A), ("0000001", B), ("0000001", C), ("0000001", "@g30004")])
            async with self.sessions() as db:
                chat = await db.get(TelegramAccountChat, (1, CHAT))
                left = await db.get(TelegramAccountChat, (1, A))
                plans = list(await db.scalars(select(PublicationPlan.id)))
            self.assertFalse(chat.rights["can_send_text"])
            self.assertFalse(left.active)
            self.assertEqual(plans, [])
            # Форумна група: ознака форуму й перелік гілок збережено під час того самого читання.
            async with self.sessions() as db:
                forum, regular = await db.get(TelegramChat, C), await db.get(TelegramChat, CHAT)
                topics = (await db.execute(select(TelegramChatTopic.topic_id, TelegramChatTopic.title,
                                                  TelegramChatTopic.closed).where(TelegramChatTopic.chat_id == C)
                                           .order_by(TelegramChatTopic.topic_id))).all()
            self.assertEqual((forum.forum, regular.forum), (True, False))
            self.assertEqual(topics, [(1, "General", False), (7, "Вакансії", True)])
            pending, hold, captcha = await self.membership(1, P), await self.membership(2, B), await self.membership(2, C)
            self.assertEqual((pending.status, pending.verified_at), ("joined", None))
            self.assertEqual((hold.status, hold.verified_at), ("joined", None))
            self.assertEqual((captcha.status, captcha.reason), ("captcha_required", "manual_captcha"))
            self.assertEqual(await self.approvals(), before)
            self.join.assert_not_awaited()
            _, groups = await self.view(client, profile)
            self.assertEqual({item["account_id"]: item["membership"] for item in groups[A]["accounts"]},
                             {1: "not_member", 2: "member", 3: "not_member"})

            # Вибрані групи та зупинка: незавершена перевірка не змінює решту груп.
            self.probe.reset_mock()
            release = asyncio.Event()

            async def slow(phone, reference):
                await release.wait()
                return probe(C)

            self.probe.side_effect = slow
            started = await self.request(client, "POST", path, 202, json={"confirm": True, "chat_ids": [C, CHAT]})
            self.assertEqual((started["scope"], started["total"]), ("selected", 2))
            await self.request(client, "POST", path, 409, json={"confirm": True})
            await asyncio.sleep(0.05)
            stopping = await self.request(client, "POST", path + "/stop")
            self.assertEqual(stopping["status"], "stopping")
            release.set()
            state = await self.refresh_done(client, profile)
            self.assertEqual((state["status"], state["checked"], state["reads"]), ("stopped", 0, 1))
            self.assertEqual(self.probe.await_count, 1)
            self.join.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
