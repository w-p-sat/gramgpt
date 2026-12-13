"""Серверний захист від випадкового повторного створення записів.

Проміжний шар працює на рівні ASGI і не змінює бізнес-логіку маршрутів:

* запит POST із заголовком ``Idempotency-Key`` виконується один раз; повтор із тим самим ключем
  отримує збережену відповідь, а повтор з іншими даними відхиляється;
* для маршрутів створення записів ідентичний запит інтерфейсу (заголовок ``X-GramGPT-Client``, той самий
  шлях і те саме тіло) протягом короткого вікна не створює другий запис: він чекає завершення першого й
  отримує його відповідь. Інші клієнти API (скрипти, тести) отримують звичайну відповідь маршруту,
  зокрема 409 від його власної перевірки дублікатів, і можуть використовувати ``Idempotency-Key``.

Зберігаються лише успішні відповіді, тому після помилки перевірки чи збою запит можна повторити.
Застосунок працює в одному процесі uvicorn, тому достатньо сховища в пам’яті процесу.
"""

import asyncio
import hashlib
import json
import re
import time
from collections import OrderedDict

REPLAY_HEADER = b"x-idempotent-replay"
CLIENT_HEADER = b"x-gramgpt-client"
MAX_BODY = 1024 * 1024
MAX_ENTRIES = 2000

# Маршрути, де повторний ідентичний запит майже напевно є випадковим подвійним створенням.
CREATE_ROUTES = tuple(re.compile(pattern) for pattern in (
    r"^/api/accounts$",
    r"^/api/neuro-presets$",
    r"^/api/channels$",
    r"^/api/comment-drafts$",
    r"^/api/coordinator/schedules$",
    r"^/api/coordinator/groups$",
    r"^/api/vacancies$",
    r"^/api/publication-(templates|drafts|plans|sources)$",
    r"^/api/group-search/presets$",
    r"^/api/chat-mailings/profiles$",
    r"^/api/chat-mailings/profiles/\d+/copy$",
    r"^/api/chat-mailings/dialogue-presets/custom$",
    r"^/api/chat-mailings/exclusions$",
    r"^/api/candidate-inquiries$",
    r"^/api/candidates/\d+/reply-drafts$",
    r"^/api/parsers/profiles$",
))


class _Entry:
    __slots__ = ("digest", "done", "response", "expires")

    def __init__(self, digest, expires):
        self.digest = digest
        self.done = asyncio.Event()
        self.response = None
        self.expires = expires


class IdempotencyMiddleware:
    def __init__(self, app, *, window=10.0, key_ttl=24 * 3600.0, routes=CREATE_ROUTES, clock=time.monotonic):
        self.app = app
        self.window = window
        self.key_ttl = key_ttl
        self.routes = routes
        self.clock = clock
        self.entries = OrderedDict()

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["method"] != "POST":
            return await self.app(scope, receive, send)
        headers = dict(scope.get("headers") or [])
        key = headers.get(b"idempotency-key", b"").decode("latin-1").strip()[:200]
        path = scope["path"]
        creates = bool(headers.get(CLIENT_HEADER)) and any(route.match(path) for route in self.routes)
        content_type = headers.get(b"content-type", b"").decode("latin-1")
        if not key and (not creates or content_type.startswith("multipart/")):
            return await self.app(scope, receive, send)
        body, more = await _read_body(receive)
        if more:
            # Завеликий запит не буферизуємо повністю: передаємо його без захисту від повтору.
            return await self.app(scope, _replay(body, receive, more=True), send)
        digest = hashlib.sha256(b"\0".join((path.encode(), scope.get("query_string", b""), body))).hexdigest()
        identity = ("key", path, key) if key else ("body", digest)
        now = self.clock()
        self._prune(now)
        entry = self.entries.get(identity)
        if entry is not None and key and entry.digest != digest:
            return await _json(send, 422, {"detail": "Ключ повторного запиту вже використано з іншими даними."})
        if entry is not None:
            await entry.done.wait()
            if entry.response is not None:
                return await _send_replay(send, entry.response)
        entry = _Entry(digest, now + (self.key_ttl if key else self.window))
        self.entries[identity] = entry
        captured = {"status": 500, "headers": [], "body": []}

        async def capture(message):
            if message["type"] == "http.response.start":
                captured["status"] = message["status"]
                captured["headers"] = list(message.get("headers") or [])
            elif message["type"] == "http.response.body":
                captured["body"].append(message.get("body", b""))
            await send(message)

        try:
            await self.app(scope, _replay(body, receive), capture)
        finally:
            if 200 <= captured["status"] < 300:
                entry.response = (captured["status"], captured["headers"], b"".join(captured["body"]))
                entry.expires = self.clock() + (self.key_ttl if key else self.window)
            else:
                self.entries.pop(identity, None)
            entry.done.set()

    def _prune(self, now):
        for identity in [identity for identity, entry in self.entries.items()
                         if entry.done.is_set() and entry.expires <= now]:
            del self.entries[identity]
        while len(self.entries) > MAX_ENTRIES:
            identity, entry = next(iter(self.entries.items()))
            if not entry.done.is_set():
                break
            del self.entries[identity]


async def _read_body(receive):
    chunks, size = [], 0
    while True:
        message = await receive()
        if message["type"] != "http.request":
            return b"".join(chunks), False
        chunk = message.get("body", b"")
        chunks.append(chunk)
        size += len(chunk)
        if not message.get("more_body"):
            return b"".join(chunks), False
        if size > MAX_BODY:
            return b"".join(chunks), True


def _replay(body, receive, *, more=False):
    sent = False

    async def replay():
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": body, "more_body": more}
        return await receive()

    return replay


async def _send_replay(send, response):
    status, headers, body = response
    headers = [(name, value) for name, value in headers if name.lower() != REPLAY_HEADER]
    await send({"type": "http.response.start", "status": status, "headers": [*headers, (REPLAY_HEADER, b"1")]})
    await send({"type": "http.response.body", "body": body})


async def _json(send, status, payload):
    body = json.dumps(payload, ensure_ascii=False).encode()
    await send({"type": "http.response.start", "status": status,
                "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())]})
    await send({"type": "http.response.body", "body": body})
