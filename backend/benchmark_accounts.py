"""Offline benchmark. Run from backend with an account count of 25, 50, 75 or 100."""

import asyncio
import ctypes
import json
import sqlite3
import sys
from collections import Counter
from contextlib import closing
from ctypes import wintypes
from datetime import datetime, timedelta, timezone
from pathlib import Path
from time import perf_counter, process_time
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from sqlalchemy import event, func, select

from test_classification_queue_api import (
    Channel, ChatPhotoEmpty, ClassificationQueueAPITests, CoordinatorSchedule, CoordinatorTask,
    FloodWaitError, MonitoredPost, TelegramAccount, User, database, main,
)


def peak_mib():
    class Counters(ctypes.Structure):
        _fields_ = [("size", wintypes.DWORD), ("faults", wintypes.DWORD)] + [
            (name, ctypes.c_size_t) for name in
            ("peak", "working", "quota1", "quota2", "quota3", "quota4", "pagefile", "peak_pagefile")
        ]

    kernel = ctypes.windll.kernel32.GetCurrentProcess
    kernel.restype = wintypes.HANDLE
    get_stats = ctypes.windll.psapi.GetProcessMemoryInfo
    get_stats.argtypes = [wintypes.HANDLE, ctypes.POINTER(Counters), wintypes.DWORD]
    data = Counters()
    data.size = ctypes.sizeof(data)
    if not get_stats(kernel(), ctypes.byref(data), data.size):
        raise ctypes.WinError()
    return round(data.peak / 2**20, 1)


def summarize(values):
    ordered = sorted(values)
    return {
        "n": len(ordered),
        "p50_ms": round(ordered[(len(ordered) - 1) // 2] * 1000, 1),
        "p95_ms": round(ordered[(95 * len(ordered) + 99) // 100 - 1] * 1000, 1),
        "max_ms": round(ordered[-1] * 1000, 1),
    }


class AccountBenchmark(ClassificationQueueAPITests):
    total: int

    async def measure(self):
        asyncio.get_running_loop().set_debug(False)
        event.listen(self.engine.sync_engine, "connect", database.enable_foreign_keys)
        total = self.total
        split = total // 2
        monitor_ids = range(1, split + 1)
        recruit_ids = range(split + 1, total + 1)
        operators = list(recruit_ids)
        group = lambda index: -1000000000000 - index
        user = lambda account: 1000 + (account - operators[0]) // 2
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        coordinator = main.account_coordinator
        latencies = {}
        codes = Counter()
        request_limit = asyncio.Semaphore(16)
        start, cpu = perf_counter(), process_time()

        async with self.backend() as (client, _):
            async def timed(label, method, path, expected, **kwargs):
                async with request_limit:
                    started = perf_counter()
                    response = await client.request(method, path, **kwargs)
                    latencies.setdefault(label, []).append(perf_counter() - started)
                    codes[f"{label}:{response.status_code}"] += 1
                    if response.status_code != expected:
                        raise AssertionError((label, path, response.status_code, response.text))
                    return response.json()

            async with self.sessions() as db:
                db.add_all([
                    TelegramAccount(id=i, name=f"Fixture {i}", phone=f"{i:06}", status="connected")
                    for i in range(1, total + 1)
                ])
                await db.commit()

            bulk = await timed("bulk", "PATCH", "/api/accounts/roles", 200, json={
                "account_ids": list(range(1, total + 1)), "role": "monitoring", "expected_role": None,
            })
            self.assertEqual(len(bulk), total)
            await timed("bulk", "PATCH", "/api/accounts/roles", 200, json={
                "account_ids": operators, "role": "recruiting", "expected_role": "monitoring",
            })

            shared = Channel(id=600, title="Shared fixture", photo=ChatPhotoEmpty(), date=None, megagroup=True)

            def fake_dialogs(path, *_args, **_kwargs):
                i = int(Path(path).name)
                unique = Channel(id=i, title=f"Group {i}", photo=ChatPhotoEmpty(), date=None, megagroup=True)
                people = [User(id=user(i), first_name="Fixture")] if i > split else []
                return self.dialog_client([shared, unique, shared, *people])

            with patch("telegram_service.TelegramClient", side_effect=fake_dialogs) as fake:
                await asyncio.gather(*(timed("sync", "POST", f"/api/accounts/{i}/chats/sync", 200)
                                       for i in range(1, total + 1)))
                self.assertEqual(fake.call_count, total)

            catalog = await timed("catalog", "GET", "/api/chats", 200)
            shared_entry = next(row for row in catalog if row["telegram_chat_id"] == group(600))
            self.assertEqual(len(shared_entry["accounts"]), total)
            self.assertTrue(all(row["available"] for row in shared_entry["accounts"]))
            self.assertFalse(shared_entry["permissions"]["monitoring"])
            for permission in await asyncio.gather(*(
                timed("permit_group", "PUT", f"/api/chats/{group(i)}/permissions/monitoring", 200,
                      json={"allowed": True}) for i in monitor_ids
            ), *(
                timed("permit_inbound", "PUT", f"/api/candidate-inquiry-sources/{i}", 200, json={"allowed": True})
                for i in set(map(user, recruit_ids))
            )):
                self.assertTrue(permission["allowed"])

            await timed("disable", "PATCH", "/api/accounts/1/enabled", 200, json={"enabled": False})
            async with self.sessions() as db:
                for i in monitor_ids:
                    if i == 1:
                        continue
                    db.add(CoordinatorSchedule(task_type="monitoring", chat_id=group(i), enabled=True,
                                               next_run_at=now))
                await db.commit()
                duplicate = await coordinator.enqueue_task(db, "monitoring", chat_id=group(1), dedupe_key="shared")
                repeated = await coordinator.enqueue_task(db, "monitoring", chat_id=group(1), dedupe_key="shared")
                self.assertEqual(duplicate.id, repeated.id)

            posts, inquiries = Counter(), Counter()
            finished_posts = {}
            start_posts = {}
            inflight = peak_parallel = 0

            async def fake_posts(phone, channel):
                nonlocal inflight, peak_parallel
                self.assertNotEqual(phone, "000001")
                self.assertEqual(int(phone), -channel - 1000000000000)
                posts[channel] += 1
                start_posts.setdefault(channel, perf_counter())
                inflight += 1
                peak_parallel = max(inflight, peak_parallel)
                try:
                    await asyncio.sleep(.035)
                    if channel == group(2) and posts[channel] == 1:
                        raise FloodWaitError(request=None, capture=2)
                    if channel == group(3):
                        raise ValueError("synthetic permanent failure")
                    finished_posts[channel] = perf_counter()
                    return SimpleNamespace(id=7, date=now, message="Synthetic monitoring fixture",
                                           views=0, replies=None, edit_date=None)
                finally:
                    inflight -= 1

            async def fake_inquiry(phone, peer, message_id):
                inquiries[phone] += 1
                self.assertEqual(user(int(phone)), peer)
                await asyncio.sleep(.035)
                return SimpleNamespace(id=message_id, sender_id=peer, out=False, fwd_from=None,
                                       message="Synthetic voluntary inquiry", date=now)

            def fake_reads(path, *_args, **_kwargs):
                phone = Path(path).name
                telegram = self.dialog_client([])

                async def entity(peer):
                    if peer > 0:
                        return User(id=peer, first_name="Fixture")
                    return Channel(id=-peer - 1000000000000, title="Fixture",
                                   photo=ChatPhotoEmpty(), date=None, megagroup=True)

                async def read_posts(channel, *, limit):
                    yield await fake_posts(phone, group(channel.id))

                async def read_inquiry(candidate, *, ids):
                    return await fake_inquiry(phone, candidate.id, ids)

                telegram.get_entity = AsyncMock(side_effect=entity)
                telegram.iter_messages = read_posts
                telegram.get_messages = AsyncMock(side_effect=read_inquiry)
                return telegram

            async def submit(i):
                body = {"account_id": i, "telegram_user_id": user(i), "telegram_message_id": 1,
                        "consent_confirmed": True}
                first = await timed("inbound", "POST", "/api/candidate-inquiries", 201, json=body)
                second = await timed("inbound_replay", "POST", "/api/candidate-inquiries", 201, json=body)
                self.assertEqual(first["id"], second["id"])
                return first["id"]

            with patch("telegram_service.TelegramClient", side_effect=fake_reads):
                wave = perf_counter()
                await timed("start", "POST", "/api/coordinator/start", 200)
                inbound = asyncio.gather(*(submit(i) for i in recruit_ids))
                peak_pending = peak_running = 0
                saw_pause = resumed = False
                async with asyncio.timeout(90):
                    while True:
                        state = (await client.get("/api/coordinator/status")).json()
                        stats = state["tasks"]
                        peak_pending = max(peak_pending, stats["pending"])
                        peak_running = max(peak_running, stats["running"])
                        if state["pause_reason"] == "rate_limit":
                            if not saw_pause:
                                saw_pause = True
                                snapshot = posts.copy()
                                await timed("blocked_resume", "POST", "/api/coordinator/resume", 409)
                                await asyncio.sleep(.2)
                                self.assertEqual(posts, snapshot)
                            resume = await client.post("/api/coordinator/resume")
                            resumed |= resume.status_code == 200
                        if stats["completed"] + stats["failed"] == split - 1:
                            break
                        await asyncio.sleep(.03)
                received = await inbound
                self.assertEqual(len(set(received)), len(set(map(user, recruit_ids))))
                self.assertTrue(saw_pause and resumed)
                self.assertEqual(stats["failed"], 1)
                self.assertEqual(stats["pending"], 1)
                self.assertEqual(stats["running"], 0)
                self.assertEqual(set(posts), {group(i) for i in monitor_ids if i != 1})
                self.assertEqual(sum(posts.values()), split)
                self.assertEqual(sum(inquiries.values()), len(recruit_ids))
                work_seconds = perf_counter() - wave
                stopped = await timed("emergency", "POST", "/api/coordinator/emergency-stop", 200)
                self.assertTrue(stopped["automation"]["emergency_stopped"])
                self.assertFalse(stopped["running"])
                await timed("restart_blocked", "POST", "/api/coordinator/start", 409)
                await timed("inbound_stopped", "POST", "/api/candidate-inquiries", 409, json={
                    "account_id": operators[0], "telegram_user_id": user(operators[0]),
                    "telegram_message_id": 2, "consent_confirmed": True,
                })

        async with self.sessions() as db:
            self.assertEqual(await db.scalar(select(func.count()).select_from(MonitoredPost)), split - 2)
            self.assertEqual(await db.scalar(select(func.count()).select_from(CoordinatorTask)), split)
        with closing(sqlite3.connect(self.db_path)) as db:
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone(), ("ok",))
        wall = perf_counter() - start
        cpu_seconds = process_time() - cpu
        print(json.dumps({
            "accounts": total, "latency": {k: summarize(v) for k, v in latencies.items()}, "http": dict(codes),
            "wall_s": round(wall, 2), "cpu_s": round(cpu_seconds, 2), "cpu_core_percent": round(100 * cpu_seconds / wall, 1),
            "peak_mib": peak_mib(), "mixed_wave_s": round(work_seconds, 2),
            "monitoring_start_from_wave": summarize([t - wave for t in start_posts.values()]),
            "monitoring_success_from_wave": summarize([t - wave for t in finished_posts.values()]),
            "sampled_pending": peak_pending, "sampled_running": peak_running, "fake_monitor_parallel": peak_parallel,
            "monitor_completed": stats["completed"], "monitor_failed_injected": stats["failed"],
            "monitor_blocked_disabled": stats["pending"], "monitor_calls": sum(posts.values()),
            "unique_inquiries": len(set(received)), "sqlite_integrity": "ok",
        }), flush=True)


if __name__ == "__main__":
    import unittest

    benchmark = AccountBenchmark("measure")
    benchmark.total = int(sys.argv[1])
    if benchmark.total not in (25, 50, 75, 100):
        raise SystemExit("Expected 25, 50, 75, or 100")
    result = unittest.TextTestRunner().run(unittest.TestSuite([benchmark]))
    raise SystemExit(not result.wasSuccessful())
