"""Офлайн-тести централізованого контролю навантаження Telegram для Parser V3.

Використовують ізольовану тимчасову SQLite, віртуальний годинник і підмінний клієнт.
Реальних запитів до Telegram немає.
"""
import asyncio
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from telethon.errors import FloodWaitError

import models  # noqa: F401  registers tables
from database import Base
from models import AutomationControl, CoordinatorTask
from parser_telegram_load import (
    BASE_ACCOUNT, BASE_GLOBAL, MAX_WAIT, QUIET_PERIOD, ParserCoolingDown, ParserRpcMinute, ParserRpcState,
    ADMIT_BACKLOG, apply_cooldown, close_parser_clients, dispatch_ready, load_status, note_success, parser_client,
    seed_existing_cooldown,
    parser_load_scope, pooled_parser_client, remaining_penalty, reserve_rpc, session_call,
)

START = datetime(2026, 12, 9, 10, 0, 0)


class VirtualClock:
    def __init__(self, instant=START):
        self.instant = instant

    def __call__(self):
        return self.instant

    async def sleep(self, seconds):
        self.instant += timedelta(seconds=seconds)


class FakeRequest:
    pass


class GetFullChannelRequest(FakeRequest):
    pass


class FakeClient:
    """Mimics the private TelegramClient hooks the guard wraps."""

    def __init__(self, failures=()):
        self.failures = list(failures)
        self.calls = 0
        self.connected = False

    async def _call(self, sender, request, *args, **kwargs):
        self.calls += 1
        if self.failures:
            failure = self.failures.pop(0)
            if failure:
                raise FloodWaitError(None, capture=failure)
        return "ok"

    async def connect(self):
        self.connected = True

    async def disconnect(self):
        self.connected = False

    def is_connected(self):
        return self.connected


class IsolatedDatabase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = TemporaryDirectory()
        path = Path(self.directory.name) / "load.db"
        self.engine = create_async_engine(f"sqlite+aiosqlite:///{path}")
        async with self.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        async with self.sessions() as db:
            db.add(AutomationControl(id=1, enabled=True, emergency_stopped=False))
            await db.commit()
        self.clock = VirtualClock()

    async def asyncTearDown(self):
        await self.engine.dispose()
        self.directory.cleanup()


class LoadTests(IsolatedDatabase):
    async def reserve(self, account_id, methods=("SearchRequest",), lane="native"):
        await reserve_rpc(self.sessions, account_id, lane, list(methods), clock=self.clock, sleep=self.clock.sleep)
        return self.clock.instant

    async def state(self, account_id):
        async with self.sessions() as db:
            return await db.get(ParserRpcState, account_id)

    async def test_shared_and_account_spacing_orders_calls(self):
        fired = [(await self.reserve(account), account) for account in (1, 2, 3, 1, 2, 3)]
        times = [instant for instant, _ in fired]
        gaps = [(b - a).total_seconds() for a, b in zip(times, times[1:])]
        self.assertTrue(all(gap >= BASE_GLOBAL for gap in gaps), gaps)
        for account in (1, 2, 3):
            own = [instant for instant, owner in fired if owner == account]
            self.assertGreaterEqual((own[1] - own[0]).total_seconds(), BASE_ACCOUNT)

    async def test_batched_request_reserves_one_slot_per_method(self):
        await self.reserve(1, methods=("A", "B", "C"))
        state = await self.state(0)
        self.assertEqual((state.next_at - START).total_seconds(), BASE_GLOBAL * 3)

    async def test_far_slot_returns_task_to_queue_without_counting(self):
        async with self.sessions() as db:
            db.add(ParserRpcState(account_id=0, penalty=0, next_at=START + MAX_WAIT + timedelta(seconds=5)))
            await db.commit()
        with self.assertRaises(ParserCoolingDown) as caught:
            await self.reserve(1)
        self.assertEqual(caught.exception.until, START + MAX_WAIT + timedelta(seconds=5))
        async with self.sessions() as db:
            self.assertEqual(await db.scalar(select(func.count()).select_from(ParserRpcMinute)), 0)
        self.assertEqual(self.clock.instant, START)

    async def test_automation_off_or_emergency_blocks_reservation(self):
        for field in ("enabled", "emergency_stopped"):
            async with self.sessions() as db:
                control = await db.get(AutomationControl, 1)
                control.enabled, control.emergency_stopped = field != "enabled", field == "emergency_stopped"
                await db.commit()
            with self.assertRaises(ParserCoolingDown):
                await self.reserve(1)

    async def test_flood_wait_pauses_all_parser_accounts_until_deadline(self):
        client = FakeClient(failures=[600])
        with patch("parser_telegram_load.utc_now", self.clock), \
                patch("parser_telegram_load.asyncio.sleep", self.clock.sleep):
            with parser_load_scope(self.sessions, 1, "native"):
                guarded = parser_client(client)
                with self.assertRaises(FloodWaitError):
                    await guarded._call(None, FakeRequest())
            deadline = START + timedelta(seconds=600)
            for account in (1, 2):
                with self.assertRaises(ParserCoolingDown) as caught:
                    await self.reserve(account)
                self.assertEqual(caught.exception.until, deadline)
            with parser_load_scope(self.sessions, 2, "verification"):
                other = parser_client(FakeClient())
                with self.assertRaises(ParserCoolingDown):
                    await other.connect()
                self.assertFalse(other.connected)
        self.assertEqual(client.calls, 1)
        self.assertEqual(client._request_retries, 0)

    async def flood(self, account, seconds, method="ResolveUsernameRequest"):
        async with self.sessions() as db:
            await apply_cooldown(db, account, self.clock.instant + timedelta(seconds=seconds), self.clock.instant, method)
            await db.commit()

    async def success(self, account, method="ResolveUsernameRequest", sent_after=3):
        async with self.sessions() as db:
            await note_success(db, account, method, self.clock.instant + timedelta(seconds=sent_after),
                               self.clock.instant + timedelta(seconds=sent_after))
            await db.commit()

    async def scopes(self):
        async with self.sessions() as db:
            return {row["account_id"]: row["scope"] for row in (await load_status(db, self.clock.instant))["floods"]}

    async def test_flood_is_individual_only_after_two_other_accounts_repeat_the_operation(self):
        # 19.12: one account was limited for 21 h while two others completed the same request
        # seconds later; the whole parser still waited 21 h.
        await self.flood(10, 77_000)
        deadline = START + timedelta(seconds=77_000)
        self.assertEqual(await self.scopes(), {10: "unknown"})
        await self.success(10)                                    # the restricted account is no evidence
        await self.success(7, method="SearchRequest")             # neither is another operation
        await self.success(7, sent_after=-1)                      # nor a request sent before the limit
        await self.success(7)
        await self.success(7)                                     # one account counts once
        self.assertEqual((await self.state(0)).cooldown_until, deadline)
        await self.success(8)
        self.assertEqual(await self.scopes(), {10: "individual"})
        self.assertLessEqual((await self.state(0)).cooldown_until, START + timedelta(seconds=3))
        self.assertEqual((await self.state(0)).penalty, 1)        # the slower pace stays
        self.clock.instant += timedelta(seconds=5)
        with self.assertRaises(ParserCoolingDown) as caught:
            await self.reserve(10)
        self.assertEqual(caught.exception.until, deadline)
        await self.reserve(7)

    async def test_floods_of_two_accounts_are_shared_even_after_one_looked_individual(self):
        # 08.12: six accounts were limited within 87 s.
        await self.flood(9, 3_000)
        await self.success(7)
        await self.success(8)
        self.assertEqual(await self.scopes(), {9: "individual"})
        self.clock.instant += timedelta(seconds=20)
        await self.flood(7, 600)
        self.assertEqual(await self.scopes(), {9: "shared", 7: "shared"})
        self.assertEqual((await self.state(0)).cooldown_until, START + timedelta(seconds=3_000))
        await self.success(5)
        await self.success(6)
        self.assertEqual((await self.state(0)).cooldown_until, START + timedelta(seconds=3_000))

    async def test_restart_keeps_recorded_scope_and_adds_no_penalty(self):
        from models import CoordinatorRestriction
        await self.flood(10, 7_200)
        await self.success(7)
        await self.success(8)
        async with self.sessions() as db:
            task = CoordinatorTask(task_type="group_search", status="pending", priority=50, targeted=False,
                                   attempts=1, created_at=START)
            db.add(task)
            await db.flush()
            db.add(CoordinatorRestriction(scope="account", subject_id=10, operation="all", reason="flood_wait",
                                          retry_at=START + timedelta(seconds=7_201), task_id=task.id))
            await db.commit()
            before = (await db.get(ParserRpcState, 0)).cooldown_until
            await seed_existing_cooldown(db, START + timedelta(minutes=5))
            await db.commit()
            state = await db.get(ParserRpcState, 0)
        self.assertEqual((state.cooldown_until, state.penalty, state.last_flood_at), (before, 1, START))

    async def test_guarded_client_reports_evidence_from_reserved_slots(self):
        # Accounts 2 and 3 hold slots reserved before the restriction and send after it.
        limited, parked, gate = asyncio.Event(), [], asyncio.Event()

        async def sleep(seconds):
            if seconds:
                parked.append(seconds)
                await gate.wait()

        client = FakeClient(failures=[600])
        original = client._call

        async def restricted(*args, **kwargs):
            await limited.wait()
            return await original(*args, **kwargs)
        client._call = restricted

        async def until(condition):
            for _ in range(500):
                if condition():
                    return
                await real_sleep(0.01)
            self.fail("condition not reached")

        real_sleep = asyncio.sleep
        with patch("parser_telegram_load.utc_now", self.clock), patch("parser_telegram_load.asyncio.sleep", sleep):
            tasks = []
            for account, target in ((1, client), (2, FakeClient()), (3, FakeClient())):
                with parser_load_scope(self.sessions, account, "verification"):
                    tasks.append(asyncio.create_task(parser_client(target)._call(None, FakeRequest())))
                if account > 1:
                    await until(lambda: len(parked) == account - 1)
                else:
                    await real_sleep(0.3)
            limited.set()
            with self.assertRaises(FloodWaitError):
                await tasks[0]
            self.assertEqual(await self.scopes(), {1: "unknown"})
            self.clock.instant += timedelta(seconds=3)
            gate.set()
            self.assertEqual([await task for task in tasks[1:]], ["ok", "ok"])
        self.assertEqual(await self.scopes(), {1: "individual"})

    async def test_adaptive_penalty_slows_rate_and_decays_after_quiet_period(self):
        async with self.sessions() as db:
            await apply_cooldown(db, 1, START + timedelta(minutes=5), START)
            await db.commit()
        self.clock.instant = START + timedelta(minutes=5)
        await self.reserve(2)
        state = await self.state(0)
        self.assertEqual(remaining_penalty(state, self.clock.instant), 1)
        self.assertEqual((state.next_at - START - timedelta(minutes=5)).total_seconds(), BASE_GLOBAL * 2)
        async with self.sessions() as db:
            await apply_cooldown(db, 1, self.clock.instant + timedelta(minutes=1), self.clock.instant)
            await apply_cooldown(db, 1, self.clock.instant + timedelta(minutes=1), self.clock.instant)
            await db.commit()
        state = await self.state(0)
        self.assertEqual(state.penalty, 2)
        later = state.cooldown_until + QUIET_PERIOD
        self.assertEqual(remaining_penalty(state, later), 1)
        self.assertEqual(remaining_penalty(state, later + QUIET_PERIOD), 0)

    async def test_resumed_tasks_do_not_burst_after_pause(self):
        async with self.sessions() as db:
            await apply_cooldown(db, 1, START + timedelta(hours=2), START)
            await db.commit()
        self.clock.instant = START + timedelta(hours=2)
        clocks = [VirtualClock(self.clock.instant) for _ in range(6)]

        async def worker(account, clock):
            try:
                await reserve_rpc(self.sessions, account, "native", ["SearchRequest"], clock=clock, sleep=clock.sleep)
            except ParserCoolingDown as error:
                return ("queued", error.until)
            return ("fired", clock.instant)

        results = await asyncio.gather(*(worker(index + 1, clock) for index, clock in enumerate(clocks)))
        fired = sorted(instant for kind, instant in results if kind == "fired")
        gaps = [(b - a).total_seconds() for a, b in zip(fired, fired[1:])]
        self.assertTrue(all(gap >= BASE_GLOBAL * 2 for gap in gaps), gaps)
        self.assertTrue(all((instant - self.clock.instant) <= MAX_WAIT for instant in fired))
        queued = [until for kind, until in results if kind == "queued"]
        self.assertTrue(all(until - self.clock.instant > MAX_WAIT for until in queued))

    async def test_long_simulation_respects_global_ceiling_with_floods(self):
        floods = {40: 300, 200: 900}
        calls = 0
        for step in range(600):
            account = step % 6 + 1
            try:
                await self.reserve(account)
            except ParserCoolingDown as error:
                self.clock.instant = max(self.clock.instant, error.until)
                continue
            calls += 1
            if step in floods:
                async with self.sessions() as db:
                    await apply_cooldown(db, account, self.clock.instant + timedelta(seconds=floods[step]),
                                         self.clock.instant)
                    await db.commit()
        elapsed = (self.clock.instant - START).total_seconds()
        self.assertGreater(calls, 400)
        self.assertLessEqual(calls, elapsed / BASE_GLOBAL + 1)
        async with self.sessions() as db:
            per_minute = (await db.execute(select(ParserRpcMinute.minute, func.sum(ParserRpcMinute.calls))
                                           .group_by(ParserRpcMinute.minute))).all()
        self.assertTrue(all(count <= 60 / BASE_GLOBAL for _, count in per_minute))

    async def test_status_reports_countdown_rate_and_prunes_old_minutes(self):
        async with self.sessions() as db:
            db.add(ParserRpcMinute(minute=START - timedelta(days=3), account_id=1, lane="native",
                                   method="SearchRequest", calls=9))
            await db.commit()
        for _ in range(5):
            await self.reserve(1, lane="native")
            await self.reserve(2, lane="verification", methods=(GetFullChannelRequest.__name__,))
        async with self.sessions() as db:
            self.assertEqual(await db.scalar(select(func.count()).select_from(ParserRpcMinute).where(
                ParserRpcMinute.minute < START)), 0)
            await apply_cooldown(db, 1, self.clock.instant + timedelta(seconds=125), self.clock.instant)
            await db.commit()
            status = await load_status(db, self.clock.instant + timedelta(minutes=1))
        self.assertEqual(status["cooldown_seconds"], 65)
        self.assertTrue(status["cooldown_until"].endswith("Z"))
        self.assertEqual(set(status["by_lane"]), {"native", "verification"})
        self.assertGreater(status["rpc_per_minute"], 0)
        self.assertEqual(status["global_interval_seconds"], BASE_GLOBAL * 2)

    async def test_session_bookkeeping_is_counted_but_not_paced(self):
        # Regression: every task waited 9 s slots for Telethon's GetState/GetDifference/get_me
        # and timed out at 55 s before its first search.
        await self.reserve(1)
        before = (await self.state(0)).next_at
        for name in ("GetStateRequest", "GetDifferenceRequest", "GetUsersRequest"):
            await reserve_rpc(self.sessions, 1, "native", [name], clock=self.clock, sleep=self.clock.sleep,
                              paced=False)
        self.assertEqual(self.clock.instant, START)
        self.assertEqual((await self.state(0)).next_at, before)
        async with self.sessions() as db:
            self.assertEqual(await db.scalar(select(func.sum(ParserRpcMinute.calls))), 4)

    async def test_session_call_detection(self):
        from telethon.tl.functions.updates import GetDifferenceRequest, GetStateRequest
        from telethon.tl.functions.users import GetUsersRequest
        from telethon.tl.functions.contacts import SearchRequest
        from telethon.tl.types import InputUser, InputUserSelf

        self.assertTrue(session_call(GetStateRequest()))
        self.assertTrue(session_call(GetDifferenceRequest(pts=1, date=START, qts=0)))
        self.assertTrue(session_call(GetUsersRequest([InputUserSelf()])))
        self.assertFalse(session_call(GetUsersRequest([InputUser(1, 2)])))
        self.assertFalse(session_call(SearchRequest("q", 10)))

    async def test_slot_beyond_task_budget_requeues_instead_of_timing_out(self):
        async with self.sessions() as db:
            db.add(ParserRpcState(account_id=0, penalty=0, next_at=START + timedelta(seconds=20)))
            await db.commit()
        with self.assertRaises(ParserCoolingDown) as caught:
            await reserve_rpc(self.sessions, 1, "native", ["SearchRequest"], clock=self.clock,
                              sleep=self.clock.sleep, budget=timedelta(seconds=25))
        self.assertEqual(caught.exception.until, START + timedelta(seconds=20))
        self.assertEqual(self.clock.instant, START)
        await reserve_rpc(self.sessions, 1, "native", ["SearchRequest"], clock=self.clock,
                          sleep=self.clock.sleep, budget=timedelta(seconds=40))
        self.assertEqual(self.clock.instant, START + timedelta(seconds=20))

    async def test_task_with_connection_overhead_fits_budget_under_contention(self):
        from telethon.tl.functions.updates import GetDifferenceRequest, GetStateRequest
        from telethon.tl.functions.users import GetUsersRequest
        from telethon.tl.types import InputUserSelf

        async with self.sessions() as db:  # six-flood penalty, as after the live pause
            for _ in range(3):
                await apply_cooldown(db, 9, START - timedelta(seconds=1), START - timedelta(seconds=2))
            await db.commit()
        overhead = [GetStateRequest(), GetUsersRequest([InputUserSelf()]), GetStateRequest(),
                    GetDifferenceRequest(pts=1, date=START, qts=0)]
        outcomes = []
        loop_clock = {"now": 0.0}

        async def advance(seconds):
            self.clock.instant += timedelta(seconds=seconds)
            loop_clock["now"] += seconds

        with patch("parser_telegram_load.utc_now", self.clock), \
                patch("parser_telegram_load.asyncio.sleep", advance), \
                patch.object(asyncio.get_running_loop(), "time", lambda: loop_clock["now"]):
            for account in range(1, 7):
                started = loop_clock["now"]
                with parser_load_scope(self.sessions, account, "native", budget=50):
                    client = parser_client(FakeClient())
                    try:
                        await client.connect()
                        for request in overhead + [FakeRequest(), GetFullChannelRequest()]:
                            await client._call(None, request)
                        outcomes.append(("done", loop_clock["now"] - started))
                    except ParserCoolingDown:
                        outcomes.append(("requeued", loop_clock["now"] - started))
        self.assertTrue(all(elapsed <= 40 for _, elapsed in outcomes), outcomes)
        self.assertGreaterEqual([kind for kind, _ in outcomes].count("done"), 2, outcomes)

    async def test_pool_reuses_one_connection_per_account_and_drops_it_after_errors(self):
        made = []

        def factory():
            made.append(FakeClient())
            return made[-1]

        try:
            for _ in range(3):
                with parser_load_scope(self.sessions, 1, "native", budget=50):
                    async with pooled_parser_client("000001", factory) as client:
                        await client._call(None, FakeRequest())
            self.assertEqual(len(made), 1)
            self.assertTrue(made[0].connected)
            with parser_load_scope(self.sessions, 1, "native", budget=50):
                with self.assertRaises(RuntimeError):
                    async with pooled_parser_client("000001", factory):
                        raise RuntimeError("task failed")
            self.assertFalse(made[0].connected)
            with parser_load_scope(self.sessions, 1, "native", budget=50):
                async with pooled_parser_client("000001", factory):
                    pass
            self.assertEqual(len(made), 2)
        finally:
            await close_parser_clients()
        self.assertFalse(made[1].connected)

    async def test_update_loop_outside_task_never_raises_on_pooled_client(self):
        # Regression: Telethon's update loop sent GetDifference after the task ended; pacing
        # raised ParserCoolingDown there and killed the loop ("Fatal error handling updates").
        from telethon.tl.functions.updates import GetDifferenceRequest
        async with self.sessions() as db:
            db.add(ParserRpcState(account_id=0, penalty=0, cooldown_until=datetime.utcnow() + timedelta(days=3650)))
            await db.commit()
        with parser_load_scope(self.sessions, 1, "native", budget=50):
            client = parser_client(FakeClient())
        self.assertEqual(await client._call(None, GetDifferenceRequest(pts=1, date=START, qts=0)), "ok")

    def test_capacity_follows_shared_interval(self):
        from parser_telegram_load import parser_capacity
        self.assertEqual(parser_capacity(None, START), 4)
        slowed = ParserRpcState(account_id=0, penalty=2, last_flood_at=START)
        self.assertEqual(parser_capacity(slowed, START), 1)

    async def test_pacing_requeue_keeps_pooled_connection(self):
        made = []

        def factory():
            made.append(FakeClient())
            return made[-1]

        try:
            with parser_load_scope(self.sessions, 1, "verification", budget=50):
                with self.assertRaises(ParserCoolingDown):
                    async with pooled_parser_client("000002", factory):
                        raise ParserCoolingDown(START)
            with parser_load_scope(self.sessions, 1, "verification", budget=50):
                async with pooled_parser_client("000002", factory):
                    pass
            self.assertEqual(len(made), 1)
        finally:
            await close_parser_clients()

    async def test_admission_holds_claims_while_shared_backlog_is_long(self):
        async with self.sessions() as db:
            db.add(ParserRpcState(account_id=0, penalty=0, next_at=START + ADMIT_BACKLOG + timedelta(seconds=1)))
            await db.commit()
            self.assertFalse(await db.scalar(select(dispatch_ready(START))))
            self.assertTrue(await db.scalar(select(dispatch_ready(START, admit=False))))
            self.assertTrue(await db.scalar(select(dispatch_ready(START + timedelta(seconds=2)))))

    async def test_started_task_waits_its_budget_instead_of_repeating(self):
        async with self.sessions() as db:
            db.add(ParserRpcState(account_id=0, penalty=0, next_at=START + MAX_WAIT + timedelta(seconds=5)))
            await db.commit()
        with self.assertRaises(ParserCoolingDown):
            await reserve_rpc(self.sessions, 1, "verification", ["GetFullChannelRequest"], clock=self.clock,
                              sleep=self.clock.sleep, budget=timedelta(seconds=50))
        await reserve_rpc(self.sessions, 1, "verification", ["GetFullChannelRequest"], clock=self.clock,
                          sleep=self.clock.sleep, budget=timedelta(seconds=50), patient=True)
        self.assertEqual(self.clock.instant, START + MAX_WAIT + timedelta(seconds=5))

    async def test_guard_is_inactive_outside_parser_scope(self):
        client = FakeClient()
        self.assertIs(parser_client(client), client)
        self.assertEqual(client._call.__func__, FakeClient._call)


class CoordinatorCooldownTests(IsolatedDatabase):
    async def test_cooldown_requeues_task_without_spending_attempt(self):
        from coordinator_service import AccountCoordinator

        # Avoid __init__: it opens the working coordinator settings database.
        coordinator = AccountCoordinator.__new__(AccountCoordinator)
        coordinator.parser_rate_control = True
        async with self.sessions() as db:
            task = CoordinatorTask(task_type="group_search", status="running", priority=50, targeted=False,
                                   attempts=1, created_at=START)
            db.add(task)
            await db.commit()
            until = datetime.utcnow() + timedelta(minutes=10)
            self.assertTrue(await coordinator.fail_task(db, task.id, attempt=1, error=ParserCoolingDown(until)))
            await db.refresh(task)
            self.assertEqual((task.status, task.attempts, task.available_at, task.last_error),
                             ("pending", 0, until, None))
            self.assertFalse(await coordinator.fail_task(db, task.id, attempt=1, error=ParserCoolingDown(until)))


if __name__ == "__main__":
    unittest.main()
