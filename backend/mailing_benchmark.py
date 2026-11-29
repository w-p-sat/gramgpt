"""Synthetic campaign benchmark used by the isolated Chrome fixture."""

import asyncio
import ctypes
import json
import os
from ctypes import wintypes
from time import perf_counter, process_time

from models import TelegramAccountChat, TelegramChat


def memory_status():
    class Memory(ctypes.Structure):
        _fields_ = [("length", wintypes.DWORD), ("load", wintypes.DWORD)] + [
            (name, ctypes.c_ulonglong) for name in ("total", "available", "page", "free_page", "virtual", "free_virtual", "extended")
        ]
    status = Memory()
    status.length = ctypes.sizeof(status)
    if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
        raise ctypes.WinError()
    return status.total


def working_set():
    class Counters(ctypes.Structure):
        _fields_ = [("cb", wintypes.DWORD), ("faults", wintypes.DWORD)] + [
            (name, ctypes.c_size_t) for name in ("peak", "working", "paged_peak", "paged", "nonpaged_peak",
                                               "nonpaged", "pagefile", "peak_pagefile")
        ]
    data = Counters()
    size = ctypes.sizeof(data)
    if not ctypes.windll.psapi.GetProcessMemoryInfo(wintypes.HANDLE(-1), ctypes.byref(data), size):
        raise ctypes.WinError()
    return data.working


async def measure(page, fixture, client, base):
    print(json.dumps({"ram_gib": round(memory_status() / 2**30, 2), "logical_cpu": os.cpu_count(),
                      "windows_build": os.sys.getwindowsversion().build}), flush=True)
    await page.call("Page.navigate", url=base + "/index.html")
    await fixture.request(client, "PUT", "/coordinator/automation", base="/api", json={"enabled": True})
    for count in (25, 50, 75, 100):
        peak = working_set()

        async def sample():
            nonlocal peak
            while True:
                peak = max(peak, working_set())
                await asyncio.sleep(0.05)

        ram = asyncio.create_task(sample())
        begin, cpu = perf_counter(), process_time()
        try:
            groups = [-50000 - count * 10 - i for i in range(8)]
            now = fixture.aware_now().replace(tzinfo=None)
            rights = {"can_read": True, "can_send_text": True}
            tick = perf_counter()
            async with fixture.sessions() as db:
                db.add_all(TelegramChat(telegram_chat_id=i, title=f"Benchmark {i}", chat_type="group", observed_at=now)
                           for i in groups)
                await db.flush()
                db.add_all(TelegramAccountChat(account_id=a, telegram_chat_id=i, active=True, rights=rights, last_seen_at=now)
                           for i in groups for a in range(1, count + 1))
                await db.commit()
            sql = perf_counter() - tick
            for chat in groups:
                policy = await fixture.request(client, "PUT", f"/publication-sources/{chat}", base="/api",
                                               json=fixture.policy_data)
                await fixture.request(client, "PUT", f"/sources/{chat}/approval",
                                      json={"enabled": True, "rules_reviewed_at": policy["updated_at"]})
            name = f"Benchmark {count} accounts"
            profile = await fixture.profile(client, name=name, chat_ids=groups, account_ids=list(range(1, count + 1)), enabled=True)
            tick = perf_counter()
            run = await fixture.start(client, profile)
            planning = perf_counter() - tick
            tick = perf_counter()
            await fixture.make_due(run["id"])
            await fixture.request(client, "POST", "/coordinator/start", base="/api")
            async with asyncio.timeout(40):
                while (await fixture.request(client, "GET", f"/runs/{run['id']}"))["processed"] < len(groups):
                    await asyncio.sleep(0.05)
            queue = perf_counter() - tick
            await fixture.request(client, "POST", "/coordinator/stop", base="/api")
            tick = perf_counter()
            await page.click("Розсилки в чати")
            await page.wait(f"[...document.querySelectorAll('strong')].some(e => e.textContent === {json.dumps(name)})")
            await page.evaluate(f"[...document.querySelectorAll('strong')].find(e => e.textContent === {json.dumps(name)}).closest('button').click()")
            await page.click("Telegram-акаунти")
            await page.contains(f"{count} / 100")
            await page.evaluate("new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(() => resolve(true))))")
            ui = perf_counter() - tick
            await page.click("Готово")
            await page.click("Головна")
            exports = {}
            for kind in ("csv", "xlsx"):
                tick = perf_counter()
                response = await client.get("/api/chat-mailings/reports", params={"format": kind, "run_id": run["id"]})
                response.raise_for_status()
                exports[kind] = round((perf_counter() - tick) * 1000, 1)
            print(json.dumps({
                "accounts": count, "ram_mib": round(peak / 2**20, 1),
                "cpu_one_core_percent": round(100 * (process_time() - cpu) / (perf_counter() - begin), 1),
                "sqlite_ms": round(sql * 1000, 1), "rows_per_second": round(len(groups) * (count + 1) / sql),
                "planning_ms": round(planning * 1000, 1), "queue_seconds": round(queue, 2),
                "ui_ms": round(ui * 1000, 1), "csv_ms": exports["csv"], "xlsx_ms": exports["xlsx"],
            }), flush=True)
        finally:
            ram.cancel()
            await asyncio.gather(ram, return_exceptions=True)
    fixture.sender.assert_not_awaited()
