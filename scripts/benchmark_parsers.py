"""Measure Parsers offline on Windows using a separate temporary DB per run."""
import asyncio
import ctypes
import json
import statistics
import sys
import time
import unittest
from ctypes import wintypes
from datetime import timedelta
from pathlib import Path
from urllib.parse import urlencode

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

from test_parsers_api import ParsersAPITests, main
from models import TelegramChat
from parser_models import ParserRun, ParserRunSource, ParserStorageSettings
from parser_service import ParserService, utcnow, write_transaction


class MemoryCounters(ctypes.Structure):
    _fields_ = [("cb", wintypes.DWORD), ("page_faults", wintypes.DWORD)] + [
        (field, ctypes.c_size_t) for field in (
            "peak_working_set", "working_set", "peak_paged_pool", "paged_pool",
            "peak_nonpaged_pool", "nonpaged_pool", "pagefile", "peak_pagefile",
        )
    ]


def peak_rss_mib():
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.GetCurrentProcess.restype = wintypes.HANDLE
    counters = MemoryCounters()
    counters.cb = ctypes.sizeof(counters)
    status = ctypes.WinDLL("psapi", use_last_error=True).GetProcessMemoryInfo(
        wintypes.HANDLE(kernel.GetCurrentProcess()), ctypes.byref(counters), counters.cb,
    )
    if not status:
        raise ctypes.WinError(ctypes.get_last_error())
    return round(counters.peak_working_set / 2**20, 2)


def timing(wall, cpu):
    return {"wall_s": round(time.perf_counter() - wall, 4), "cpu_s": round(time.process_time() - cpu, 4)}


async def stream_export(run_id, kind):
    path = f"/api/parsers/runs/{run_id}/export"
    scope = {
        "type": "http", "asgi": {"version": "3.0", "spec_version": "2.4"},
        "http_version": "1.1", "method": "GET", "scheme": "http", "path": path,
        "raw_path": path.encode(), "query_string": urlencode({"format": kind}).encode(),
        "headers": [(b"host", b"127.0.0.1")], "client": ("127.0.0.1", 1234), "server": ("127.0.0.1", 8000),
    }
    size = chunks = 0
    status = None
    received = False

    async def receive():
        nonlocal received
        if received:
            await asyncio.Future()
        received = True
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        nonlocal size, chunks, status
        if message["type"] == "http.response.start":
            status = message["status"]
        elif body := message.get("body"):
            size += len(body)
            chunks += 1

    async with asyncio.timeout(180):
        await main.app(scope, receive, send)
    assert status == 200 and size > 0
    return size, chunks


class ParserBenchmark(ParsersAPITests):
    async def measure(self):
        count = int(sys.argv[1])
        asyncio.get_running_loop().set_debug(False)
        first = time.perf_counter()
        first_cpu = time.process_time()
        service = ParserService(main.account_coordinator)
        async with self.backend() as (client, _):
            await self.seed(1)
            source_count = (count + 999) // 1000
            chats = [-1000 - index for index in range(source_count)]
            async with self.sessions() as db:
                db.add_all(TelegramChat(telegram_chat_id=chat, title=f"Fixture {chat}",
                                        chat_type="group", observed_at=self.now) for chat in chats)
                db.add(ParserStorageSettings(id=1, max_messages=max(50_000, count),
                                             max_text_bytes=128 * 2**20, max_result_links=200_000))
                await db.commit()
            for chat in chats:
                response = await client.put(f"/api/chats/{chat}/permissions/parser_read", json={"allowed": True})
                self.assertEqual(response.status_code, 200)
            profile = await self.profile(client, account_ids=[1], chat_ids=chats)
            run_id = await self.start(client, profile)

            wall, cpu = time.perf_counter(), time.process_time()
            remaining = count
            for chat in chats:
                end = min(1000, remaining)
                for start in range(end, 0, -50):
                    async with self.sessions() as db:
                        await write_transaction(db)
                        run = await db.get(ParserRun, run_id)
                        source = await db.get(ParserRunSource, (run_id, chat))
                        page = [self.message(
                            identity,
                            ("Driver opening. " if identity % 20 == 0 else "Workshop notes. ")
                            + ("Synthetic text for a stable historical message in the benchmark. " * 2),
                            date=self.now - timedelta(seconds=end - identity),
                        ) for identity in range(start, max(0, start - 50), -1)]
                        await service._save_page(db, source, run, page, len(page))
                        await db.commit()
                remaining -= end
            results = {"messages": count, "write": timing(wall, cpu)}
            results["write"]["rows_s"] = round(count / results["write"]["wall_s"])
            print(f"{count}: SQLite writes complete", file=sys.stderr, flush=True)

            for key, query in (
                ("search", {"q": "driver opening", "limit": 50}),
                ("page", {"offset": count - 50, "limit": 50}),
            ):
                samples = []
                wall, cpu = time.perf_counter(), time.process_time()
                for _ in range(7):
                    started = time.perf_counter()
                    payload = await self.api(client, "GET", f"/runs/{run_id}/results", params=query)
                    self.assertEqual(payload["total"], count // 20 if key == "search" else count)
                    self.assertEqual(len(payload["items"]), 50)
                    samples.append((time.perf_counter() - started) * 1000)
                results[key] = {**timing(wall, cpu), "median_ms": round(statistics.median(samples), 2)}
            for kind in ("csv", "xlsx", "json"):
                wall, cpu = time.perf_counter(), time.process_time()
                size, chunks = await stream_export(run_id, kind)
                if kind != "xlsx":
                    self.assertEqual(chunks, count + (1 if kind == "csv" else 2))
                results[kind] = {**timing(wall, cpu), "bytes": size}
                print(f"{count}: {kind} complete", file=sys.stderr, flush=True)
            results["overall"] = timing(first, first_cpu)
            results["peak_rss_mib"] = peak_rss_mib()
            results["db_mib"] = round(self.db_path.stat().st_size / 2**20, 2)
            self.read.assert_not_awaited()
            self.classify.assert_not_called()
            print(json.dumps(results), flush=True)


if __name__ == "__main__":
    if len(sys.argv) != 2 or sys.argv[1] not in {"1000", "10000", "50000", "100000"}:
        raise SystemExit("Choose 1000, 10000, 50000 or 100000 synthetic messages")
    suite = unittest.TestSuite([ParserBenchmark("measure")])
    sys.exit(not unittest.TextTestRunner().run(suite).wasSuccessful())
