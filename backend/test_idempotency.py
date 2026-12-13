import asyncio
import re
import unittest

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel

from idempotency import IdempotencyMiddleware
from test_classification_queue_api import ASGITransport, AsyncClient


class Item(BaseModel):
    name: str


def build(clock=None):
    app = FastAPI()
    created = []
    gate = asyncio.Event()
    gate.set()

    @app.post("/api/items", status_code=201)
    async def create(item: Item):
        await gate.wait()
        if item.name == "invalid":
            raise HTTPException(422, "Назва недійсна")
        created.append(item.name)
        return {"id": len(created), "name": item.name}

    @app.post("/api/items/action")
    async def action(item: Item):
        created.append(item.name)
        return {"id": len(created)}

    options = {"routes": (re.compile(r"^/api/items$"),)}
    if clock:
        options["clock"] = clock
    app.add_middleware(IdempotencyMiddleware, **options)
    return app, created, gate


class IdempotencyTests(unittest.IsolatedAsyncioTestCase):
    async def client(self, app):
        # Так позначає свої запити інтерфейс GramGPT (installClientHeader у buttonActions.js).
        return AsyncClient(transport=ASGITransport(app=app), base_url="http://test",
                           headers={"X-GramGPT-Client": "web"})

    async def test_api_clients_without_ui_marker_keep_route_behaviour(self):
        app, created, _ = build()
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            first = await client.post("/api/items", json={"name": "Скрипт"})
            second = await client.post("/api/items", json={"name": "Скрипт"})
        self.assertEqual((first.json()["id"], second.json()["id"]), (1, 2))
        self.assertIsNone(second.headers.get("x-idempotent-replay"))
        self.assertEqual(created, ["Скрипт", "Скрипт"])

    async def test_identical_create_within_window_returns_first_record(self):
        app, created, _ = build()
        async with await self.client(app) as client:
            first = await client.post("/api/items", json={"name": "Вакансія"})
            second = await client.post("/api/items", json={"name": "Вакансія"})
        self.assertEqual((first.status_code, second.status_code), (201, 201))
        self.assertEqual(first.json(), second.json())
        self.assertEqual(second.headers.get("x-idempotent-replay"), "1")
        self.assertEqual(created, ["Вакансія"])

    async def test_concurrent_identical_creates_produce_one_record(self):
        app, created, gate = build()
        gate.clear()
        async with await self.client(app) as client:
            requests = [asyncio.create_task(client.post("/api/items", json={"name": "Двічі"})) for _ in range(3)]
            await asyncio.sleep(0.05)
            gate.set()
            responses = await asyncio.gather(*requests)
        self.assertEqual({response.json()["id"] for response in responses}, {1})
        self.assertEqual(created, ["Двічі"])

    async def test_window_expiry_allows_intentional_repeat(self):
        now = [0.0]
        app, created, _ = build(clock=lambda: now[0])
        async with await self.client(app) as client:
            await client.post("/api/items", json={"name": "Шаблон"})
            now[0] = 11
            await client.post("/api/items", json={"name": "Шаблон"})
        self.assertEqual(created, ["Шаблон", "Шаблон"])

    async def test_different_payloads_and_failures_are_not_replayed(self):
        app, created, _ = build()
        async with await self.client(app) as client:
            await client.post("/api/items", json={"name": "Перша"})
            await client.post("/api/items", json={"name": "Друга"})
            failed = await client.post("/api/items", json={"name": "invalid"})
            again = await client.post("/api/items", json={"name": "invalid"})
        self.assertEqual(created, ["Перша", "Друга"])
        self.assertEqual((failed.status_code, again.status_code), (422, 422))
        self.assertIsNone(again.headers.get("x-idempotent-replay"))

    async def test_explicit_key_protects_any_post_and_rejects_reuse_with_other_data(self):
        app, created, _ = build()
        async with await self.client(app) as client:
            headers = {"Idempotency-Key": "action-1"}
            first = await client.post("/api/items/action", json={"name": "Дія"}, headers=headers)
            repeat = await client.post("/api/items/action", json={"name": "Дія"}, headers=headers)
            other = await client.post("/api/items/action", json={"name": "Інша"}, headers=headers)
            unkeyed = await client.post("/api/items/action", json={"name": "Дія"}, headers={"Idempotency-Key": ""})
        self.assertEqual(first.json(), repeat.json())
        self.assertEqual(other.status_code, 422)
        self.assertIn("іншими даними", other.json()["detail"])
        self.assertEqual(created, ["Дія", "Дія"])
        self.assertEqual(unkeyed.json(), {"id": 2})


if __name__ == "__main__":
    unittest.main()
