"""Chrome-сценарій «--messenger»: приймальна перевірка модуля «Повідомлення».

Тимчасова SQLite фікстури, підмінний Telegram (test_messenger.FakeTelegram) і підмінний AI: реальних звернень
до Telegram чи AI немає, нічого не надсилається. Знімки екрана — у MAILING_SCREENSHOTS.
"""
import asyncio
import json
from datetime import datetime
import struct
import zlib
from pathlib import Path
from unittest.mock import AsyncMock, patch

from browser_operations_smoke import resize

PHONE = "0000001"  # Recruiter 1 у фікстурі browser_mailing_smoke (seed: телефони 000{i:04d})
SECOND = "0000002"
THIRD = "0000003"
CROWD = "0000004"


def png(size, color):
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)
    raw = b"".join(b"\x00" + bytes(color) * size for _ in range(size))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


def build_fake():
    from test_messenger import FakeTelegram, message

    class BrowserTelegram(FakeTelegram):
        """Підмінний Telegram для браузера: аватари й медіа — синтетичні файли, невідомий акаунт — без діалогів."""

        avatars = {(PHONE, 501): (163, 255, 18), (PHONE, 502): (90, 140, 255), (SECOND, 601): (255, 170, 60)}

        async def read_dialogs(self, phone, *, avatar_dir=None, known_photos=None, own_photo=None):
            result = await super().read_dialogs(phone, avatar_dir=avatar_dir, known_photos=known_photos, own_photo=own_photo)
            for row in result["dialogs"]:
                color = self.avatars.get((phone, row["peer_id"]))
                if color and avatar_dir:
                    name = f"{phone}-{row['peer_id']}.png"
                    Path(avatar_dir).mkdir(parents=True, exist_ok=True)
                    (Path(avatar_dir) / name).write_bytes(png(64, color))
                    row["photo_id"] = row["peer_id"]
                    result["avatars"][row["peer_id"]] = name
            if phone == PHONE and avatar_dir:
                (Path(avatar_dir) / "own-1.png").write_bytes(png(64, (240, 200, 40)))
                result["me"].update(avatar_file="own-1.png", photo_id=1)
            return result

        async def set_dialog_flag(self, phone, peer_id, flag, value):
            await super().set_dialog_flag(phone, peer_id, flag, value)
            # Як у Telegram: стан зберігається й повертається наступною синхронізацією.
            self.accounts[phone]["dialogs"][peer_id][{"unread": "unread_mark"}.get(flag, flag)] = value


        async def download_media(self, phone, peer_id, message_id, destination, *, thumb=False):
            self.calls.append(("download", phone, peer_id, message_id, thumb))
            row = next(item for item in self.accounts[phone]["dialogs"][peer_id]["messages"] if item["telegram_id"] == message_id)
            kind = row["media_kind"]
            if kind in ("photo", "video", "sticker", "round") or thumb:
                path, data = Path(destination + ".png"), png(160, (40 + message_id * 13 % 200, 120, 200 - message_id * 7 % 150))
            elif kind == "document":
                path, data = Path(destination + ".pdf"), b"%PDF-1.4\n% synthetic\n"
            else:
                path, data = Path(destination + ".ogg"), b"OggS synthetic"
            path.write_bytes(data)
            return str(path)

    fake = BrowserTelegram()
    for index in range(1, 102):
        fake.add(f"000{index:04d}", 9000 + index, f"recruiter_{index}")

    def at(minutes):
        return {"minutes": minutes}

    olena = [
        message(1, "Доброго дня! Бачила вашу вакансію водія.", **at(-2900)),
        message(2, "Вітаю! Так, вакансія актуальна. Надішлю деталі.", out=True, **at(-2890)),
        message(3, "Олена Коваль приєдналася до Telegram", media_kind="service", media={"action": "joined"}, **at(-1500)),
        message(4, "Моє посвідчення водія", media_kind="photo", media={"width": 800, "height": 600, "size": 120000}, **at(-1400)),
        message(5, "", media_kind="video", media={"duration": 15, "width": 640, "height": 360, "size": 2000000, "name": "dorogha.mp4"}, **at(-1390)),
        message(6, "Моє резюме", media_kind="document", media={"name": "CV_Olena_Koval.pdf", "size": 245000, "mime": "application/pdf"}, **at(-1380)),
        message(7, "", media_kind="voice", media={"duration": 12, "size": 20000}, **at(-1370)),
        message(8, "", media_kind="sticker", media={"emoji": "👍", "animated": True}, **at(-1360)),
        message(9, "Ось мій профіль https://example.com/olena", media_kind="link", links=["https://example.com/olena"],
                media={"url": "https://example.com/olena", "title": "Профіль Олени", "site": "example.com",
                       "description": "Досвід водіння 7 років"}, **at(-1350)),
        message(10, "Переслане оголошення про роботу в Польщі", forward_from="Ірина Мельник", **at(-1340)),
        message(11, "Дякую, резюме отримав.", out=True, reply_to_id=6,
                reactions=[{"emoji": "❤️", "count": 1, "chosen": False}], **at(-1330)),
        message(12, "Скажіть, будь ласка, який графік роботи?", **at(-5)),
        message(13, "І чи є житло?", **at(-3)),
    ]
    fake.dialog(PHONE, 501, "Олена Коваль", olena, unread=2, username="olena_k", read_outbox=11)
    fake.dialog(PHONE, 502, "Ігор Петренко", [message(1, "Привіт", **at(-200)), message(2, "Добре, дякую", out=True, **at(-190))],
                read_outbox=2, username="igor_p")
    fake.dialog(PHONE, 503, "Бот вакансій", [message(1, "Меню", **at(-100))], is_bot=True, unread=1)
    fake.dialog(SECOND, 601, "Марта Дорош", [message(i, f"Повідомлення {i}", out=i % 5 == 0 and i < 120, **at(-1000 + i * 5)) for i in range(1, 121)],
                unread=3)
    fake.dialog(SECOND, 602, "Архівний контакт", [message(1, "Старе", **at(-5000))], archived=True)
    fake.dialog(THIRD, 701, "Piotr Nowak", [message(1, "Dzień dobry, czy oferta pracy jest nadal aktualna?", **at(-30))], unread=1)
    # Багато діалогів в одному акаунті: перевірка віртуалізації списку.
    for index in range(300):
        fake.dialog(CROWD, 10000 + index, f"Кандидат {index:03d}", [message(1, f"Запит {index}", **at(-3000 - index))])
    return fake, message


async def api(page, path, method="GET", body=None, contract=True):
    headers = {"Content-Type": "application/json"}
    if contract:
        headers["X-Messenger-Contract"] = "1"
    options = {"method": method, "headers": headers}
    if body is not None:
        options["body"] = json.dumps(body)
    return json.loads(await page.evaluate(
        f"fetch('/api/messenger/{path}', {json.dumps(options)}).then(async r => JSON.stringify({{status: r.status, body: await r.json().catch(() => null)}}))"))


def js(value):
    return json.dumps(value, ensure_ascii=False)


async def click_label(page, label, scope="document"):
    selector = (f"[...{scope}.querySelectorAll('button,a,[role=tab]')].find(e => !e.disabled && e.getClientRects().length && "
                f"e.getAttribute('aria-label') === {js(label)})")
    await page.wait(f"Boolean({selector})")
    await page.evaluate(f"void setTimeout(() => ({selector}).click(), 0)")


async def click_text(page, text, selector="button", scope="document"):
    found = (f"[...{scope}.querySelectorAll({js(selector)})].find(e => !e.disabled && e.getClientRects().length && "
             f"e.innerText.trim() === {js(text)})")
    await page.wait(f"Boolean({found})")
    await page.evaluate(f"void setTimeout(() => ({found}).click(), 0)")


async def tab(page, text, scope="document"):
    found = (f"[...{scope}.querySelectorAll('[role=tab]')].find(e => e.getClientRects().length && "
             f"(e.firstChild?.textContent.trim() === {js(text)} || e.innerText.trim() === {js(text)}))")
    await page.wait(f"Boolean({found})")
    await page.evaluate(f"({found}).click()")
    await page.wait(f"({found}).getAttribute('aria-selected') === 'true'")


async def type_into(page, selector, text):
    """Введення як користувач: фокус і вставка тексту через Input.insertText (події beforeinput/input)."""
    await page.wait(f"Boolean(document.querySelector({js(selector)}))")
    await page.evaluate(f"(e => {{ e.focus(); e.select?.(); return true }})(document.querySelector({js(selector)}))")
    await page.call("Input.insertText", text=text)


async def set_field(page, selector, value):
    await page.wait(f"Boolean(document.querySelector({js(selector)}))")
    await page.evaluate(f"""(() => {{ const e = document.querySelector({js(selector)});
      Object.getOwnPropertyDescriptor(Object.getPrototypeOf(e), 'value').set.call(e, {js(value)});
      e.dispatchEvent(new Event(e.tagName === 'SELECT' ? 'change' : 'input', {{ bubbles: true }})); }})()""")


async def press_enter(page, shift=False):
    for kind in ("keyDown", "keyUp"):
        await page.call("Input.dispatchKeyEvent", type=kind, key="Enter", code="Enter", windowsVirtualKeyCode=13,
                        modifiers=8 if shift else 0, **({"text": "\r"} if kind == "keyDown" else {}))


async def titles(page):
    return await page.evaluate("[...document.querySelectorAll('.msg-dialog .msg-dialog-title')].map(e => e.textContent)")


async def open_dialog(page, title):
    row = f"[...document.querySelectorAll('.msg-dialog')].find(e => e.querySelector('.msg-dialog-title')?.textContent === {js(title)})"
    await page.wait(f"Boolean({row})")
    await page.evaluate(f"({row}).click()")
    await page.wait(f"document.querySelector('.msg-chat-title strong')?.textContent === {js(title)} && "
                    "!document.querySelector('.msg-history')?.getAttribute('aria-busy')")


async def context_menu(page, element):
    """Права кнопка миші: подія contextmenu з координатами центру елемента."""
    await page.wait(f"Boolean({element})")
    await page.evaluate(f"""(e => {{ e.scrollIntoView({{block: 'center'}}); const r = e.getBoundingClientRect();
      e.dispatchEvent(new MouseEvent('contextmenu', {{bubbles: true, cancelable: true, clientX: r.left + r.width / 2, clientY: r.top + r.height / 2}}));
      return true }})({element})""")
    await page.wait("Boolean(document.querySelector('.msg-menu[role=menu]'))")


async def menu_item(page, text):
    await click_text(page, text, "[role=menuitem]")
    await page.wait("!document.querySelector('.msg-menu[role=menu]') || " +
                    f"![...document.querySelectorAll('[role=menuitem]')].some(e => e.innerText.trim() === {js(text)})")


def dialog_row(title):
    return f"[...document.querySelectorAll('.msg-dialog')].find(e => e.querySelector('.msg-dialog-title')?.textContent === {js(title)})"


async def layout(page, name):
    # Розкладка панелей анімується (.22 с): вимірювання й знімок — після завершення переходу.
    await page.evaluate("new Promise(resolve => setTimeout(() => resolve(true), 300))")
    report = json.loads(await page.evaluate("""JSON.stringify((() => {
      const box = s => { const e = document.querySelector(s); if (!e) return null; const r = e.getBoundingClientRect();
        return { w: Math.round(r.width), h: Math.round(r.height), bottom: Math.round(r.bottom), right: Math.round(r.right) } };
      return { scroll: document.documentElement.scrollWidth > innerWidth + 1, width: innerWidth, height: innerHeight,
        page: box('.msg'), body: box('.msg-body'), chat: box('.msg-chat'), composer: box('.msg-composer'),
        modal: (e => e && (r => ({ left: Math.round(r.left), right: Math.round(document.documentElement.clientWidth - r.right), top: Math.round(r.top),
          bottom: Math.round(document.documentElement.clientHeight - r.bottom) }))(e.getBoundingClientRect()))(document.querySelector('dialog[open].msg-modal')),
        hiddenTabs: [...document.querySelectorAll('.msg-tabs [role=tab], .msg-side-tabs [role=tab]')].filter(t => t.checkVisibility({ visibilityProperty: true })).filter(t => { const r = t.getBoundingClientRect();
          const p = t.parentElement.getBoundingClientRect(); return r.right > p.right + 1 || r.left < p.left - 1 }).map(t => t.innerText),
        chatHead: (e => Boolean(e && e.getBoundingClientRect().width > 40))(document.querySelector('.msg-chat-title strong')) } })())"""))
    assert not report["scroll"], (name, report)
    assert not report["hiddenTabs"], (name, report)
    if report["modal"]:
        modal = report["modal"]
        assert abs(modal["left"] - modal["right"]) <= 8 and abs(modal["top"] - modal["bottom"]) <= 8, ("вікно по центру", name, report)
    if report["chat"] and report["composer"] and not report["modal"] and report["width"] >= 1366:
        assert report["chat"]["w"] >= 420 and report["chatHead"], ("переписка не стискається", name, report)
    if report["page"]:
        assert report["page"]["right"] <= report["width"] + 1, (name, report)
    return report


async def shot(page, name, sizes=((1536, 864),)):
    reports = {}
    for width, height in sizes:
        if len(sizes) > 1 or (width, height) != (1536, 864):
            await resize(page, width, height)
        reports[f"{width}"] = await layout(page, name)
        await page.capture(f"messenger-{name}" + (f"-{width}x{height}" if len(sizes) > 1 else ""))
    if len(sizes) > 1 or sizes[0] != (1536, 864):
        await resize(page, 1536, 864)
    return reports


async def calls(fake, kind):
    return [call for call in fake.calls if call[0] == kind]


async def exercise_messenger(page, base, fixture, client):
    import sqlite3
    from contextlib import closing

    import main
    import messenger_sync
    from messenger_ai import Assistant
    from messenger_api import messenger_router
    from messenger_telegram import MessengerRejected
    from telegram_service import DialogSyncError
    from test_messenger import FakeAI

    fake, message = build_fake()
    ai = FakeAI()
    media = fixture.db_path.parent / "messenger"
    fixture.enterContext(patch.object(messenger_sync, "PAUSE", 0))

    def mount():
        """Новий екземпляр маршрутизатора з тією самою базою — як після перезапуску сервера."""
        router = messenger_router(fixture.sessions, adapter=fake, assistant=Assistant(ai), media_dir=media, pause=0, stagger=0)
        original = main.app.router.routes[:]
        main.app.include_router(router)
        main.app.router.routes[:] = main.app.router.routes[len(original):] + original
        return router

    router = mount()
    # Робочий фоновий синхронізатор main.messenger_api теж не має дістатися реального Telegram чи робочої теки медіа.
    fixture.enterContext(patch.object(main.messenger_api.sync, "adapter", fake))
    fixture.enterContext(patch.object(main.messenger_api.sync, "media_dir", media))
    fixture.enterContext(patch.object(main.messenger_api.sync, "tick", AsyncMock(return_value=False)))
    with closing(sqlite3.connect(fixture.db_path, timeout=30)) as db, db:
        db.execute("INSERT INTO telegram_accounts(id, name, phone, status, enabled, created_at) "
                   "VALUES (500, 'Відключений акаунт', '0000500', 'not_connected', 1, CURRENT_TIMESTAMP)")
        db.execute("UPDATE telegram_accounts SET name='Recruiter 1 · Київ' WHERE id=1")

    downloads = fixture.db_path.parent / "downloads"
    downloads.mkdir(exist_ok=True)
    upload = fixture.db_path.parent / "passport-photo.png"
    upload.write_bytes(png(120, (200, 80, 160)))

    await page.call("Page.enable")
    await page.call("DOM.enable")
    # Помилки JS збираються; підмінні відповіді (застарілий сервер, недоступність, порожній список акаунтів) вмикає sessionStorage.
    await page.call("Page.addScriptToEvaluateOnNewDocument", source="""window.smokeErrors = [];
      window.addEventListener('error', event => window.smokeErrors.push(String(event.error?.stack ?? event.message)));
      window.addEventListener('unhandledrejection', event => window.smokeErrors.push(String(event.reason?.stack ?? event.reason)));
      const realFetch = window.fetch.bind(window);
      window.fetch = async (input, init) => {
        const url = String(input?.url ?? input);
        const mode = sessionStorage.getItem('smokeMode');
        if (mode === 'offline' && url.includes('/api/messenger/info')) throw new TypeError('Failed to fetch');
        const response = await realFetch(input, init);
        if (mode === 'stale' && url.includes('/api/messenger/info')) {
          const data = await response.clone().json();
          return new Response(JSON.stringify({ ...data, contract: 999 }), { status: 200, headers: { 'Content-Type': 'application/json' } });
        }
        if (mode === 'empty' && /\\/api\\/messenger\\/accounts($|\\?)/.test(url)) {
          return new Response('[]', { status: 200, headers: { 'Content-Type': 'application/json' } });
        }
        return response;
      };
      window.confirm = () => true;
      window.smokeClipboard = [];
      try { Object.defineProperty(navigator, 'clipboard', { value: { writeText: async text => { window.smokeClipboard.push(text) } } }) } catch {}""")
    await page.call("Browser.setDownloadBehavior", behavior="allow", downloadPath=str(downloads))
    await resize(page, 1536, 864)
    await page.call("Page.navigate", url=base + "/index.html")
    await page.evaluate("window.confirm = () => true; true")

    # 1. Вхід у модуль: до першої синхронізації — чесний порожній стан, показники з сервера.
    await page.click("Повідомлення")
    await page.wait("Boolean(document.querySelector('section.msg'))")
    await page.contains("Особисті діалоги підключених акаунтів завантажуються автоматично.")
    info = (await api(page, "info"))["body"]
    assert info["contract"] == 1 and info["totals"]["accounts_connected"] == 101, info["totals"]
    # Автоматичне отримання типово ввімкнене, але приймач фікстури ще не запущено; AI типово вимкнений.
    assert info["sync"]["auto"] and not info["receiver"]["enabled"] and info["ai"]["provider"] == "off", info
    await page.wait("document.querySelector('.msg-metric strong')?.textContent === '101'")
    await page.contains("Не синхронізовано")
    assert not fake.calls, "до натискання «Оновити» Telegram не викликається"
    await shot(page, "00-before-sync")

    # 2. Синхронізація всіх акаунтів кнопкою «Оновити»; відключений акаунт не використовується.
    await click_label(page, "Оновити")
    await page.wait("document.querySelector('.msg-sync')?.textContent.startsWith('Оновлено о')")
    assert ("dialogs", "0000500") not in fake.calls
    assert len(await calls(fake, "dialogs")) == 101, len(await calls(fake, "dialogs"))
    info = (await api(page, "info"))["body"]
    totals = info["totals"]
    # Непрочитані без архіву: Олена 2 + бот 1 + Марта 3 + Piotr 1 = 7; без відповіді: Олена, Марта, Piotr і 300 кандидатів.
    assert totals["unread"] == 7 and totals["unanswered"] == 303, totals
    await page.wait(f"[...document.querySelectorAll('.msg-metric strong')].map(e => e.textContent).join(',') === '101,7,303'")
    await page.wait("document.querySelector('.msg-dialogs')?.dataset.total === '305'")
    rendered = await page.evaluate("document.querySelectorAll('.msg-dialog').length")
    assert 0 < rendered < 60, f"віртуалізація: у DOM {rendered} рядків із 305"
    # Нові діалоги зверху: Олена (3 хв тому) — перша.
    assert (await titles(page))[0] == "Олена Коваль", await titles(page)
    await page.wait("[...document.querySelectorAll('.msg-avatar')].some(e => e.tagName === 'IMG' && e.complete && e.naturalWidth > 0)")
    await shot(page, "01-main", sizes=((1366, 768), (1536, 864), (1920, 1080)))

    # 3. Акаунти: пошук, сортування, вибір акаунта фільтрує діалоги, згортання панелі.
    accounts_panel = "document.querySelector('[aria-label=\"Telegram-акаунти\"]')"
    await page.wait(f"{accounts_panel}.innerText.includes('Відключений акаунт')")
    await type_into(page, "input[aria-label='Пошук акаунтів']", "Recruiter 2")
    await page.wait(f"[...{accounts_panel}.querySelectorAll('.msg-account-name')].map(e => e.textContent).filter(t => t !== 'Усі акаунти')"
                    ".every(t => t.startsWith('Recruiter 2'))")
    await set_field(page, "input[aria-label='Пошук акаунтів']", "")
    await set_field(page, "select[aria-label='Сортування акаунтів']", "name")
    await set_field(page, "select[aria-label='Сортування акаунтів']", "unread")
    await page.wait(f"[...{accounts_panel}.querySelectorAll('.msg-account-name')].slice(1, 3).map(e => e.textContent).sort().join() === "
                    "'Recruiter 1 · Київ,Recruiter 2'")
    account_button = (f"[...{accounts_panel}.querySelectorAll('button.msg-account')].find(e => "
                      "e.querySelector('.msg-account-name')?.textContent === 'Recruiter 1 · Київ')")
    await page.wait(f"Boolean({account_button})")
    await page.evaluate(f"({account_button}).click()")
    await page.wait("document.querySelector('.msg-dialogs')?.dataset.total === '3'")
    assert set(await titles(page)) == {"Бот вакансій", "Ігор Петренко", "Олена Коваль"}, await titles(page)
    await page.wait(f"({account_button}).getAttribute('aria-pressed') === 'true'")
    await shot(page, "02-account-selected")
    await click_label(page, "Згорнути панель акаунтів")
    await page.wait("document.querySelector('.msg-body').dataset.accounts === 'collapsed'")
    await shot(page, "02b-accounts-collapsed")
    await click_label(page, "Розгорнути панель акаунтів")
    await page.wait("document.querySelector('.msg-body').dataset.accounts === 'expanded'")
    all_accounts = f"[...{accounts_panel}.querySelectorAll('button.msg-account')].find(e => e.querySelector('.msg-account-name')?.textContent === 'Усі акаунти')"
    await page.evaluate(f"({all_accounts}).click()")
    await page.wait("document.querySelector('.msg-dialogs')?.dataset.total === '305'")

    # 4. Вкладки й пошук діалогів.
    await tab(page, "Непрочитані")
    await page.wait("document.querySelector('.msg-dialogs')?.dataset.total === '4'")
    assert set(await titles(page)) == {"Piotr Nowak", "Бот вакансій", "Марта Дорош", "Олена Коваль"}, await titles(page)
    await tab(page, "Без відповіді")
    await page.wait("document.querySelector('.msg-dialogs')?.dataset.total === '303'")
    await tab(page, "Важливі")
    await page.contains("Важливих діалогів немає")
    await tab(page, "Архів")
    await page.wait("document.querySelector('.msg-dialogs')?.dataset.total === '1'")
    assert await titles(page) == ["Архівний контакт"]
    await tab(page, "Чернетки")
    await page.contains("Чернеток немає")
    await tab(page, "Усі")
    await type_into(page, "input[aria-label='Пошук діалогів']", "олена")
    await page.wait("document.querySelector('.msg-dialogs')?.dataset.total === '1'")
    await set_field(page, "input[aria-label='Пошук діалогів']", "@igor_p")
    await page.wait("[...document.querySelectorAll('.msg-dialog .msg-dialog-title')].map(e => e.textContent).join() === 'Ігор Петренко'")
    await set_field(page, "input[aria-label='Пошук діалогів']", "zzzz-немає")
    await page.contains("Нічого не знайдено")
    await shot(page, "03-search-empty")
    await set_field(page, "input[aria-label='Пошук діалогів']", "")
    await page.wait("document.querySelector('.msg-dialogs')?.dataset.total === '305'")

    # 5. Відкритий діалог: усі типи вмісту, статуси доставки, рознесення вхідних і вихідних.
    await page.contains("Діалог не вибрано")
    await open_dialog(page, "Олена Коваль")
    await page.wait("document.querySelectorAll('.msg-history [data-message]').length === 13")
    # Відкритий і показаний діалог позначається прочитаним автоматично: readHistory у Telegram до показаного
    # повідомлення, зелений лічильник зникає, лічильники вкладки, акаунта й верхньої панелі перераховуються.
    await page.wait(f"!({dialog_row('Олена Коваль')})?.querySelector('.msg-count[aria-label=\"Непрочитані\"]')")
    async with asyncio.timeout(15):
        while ("read", PHONE, 501, 13) not in fake.calls:
            await asyncio.sleep(.1)
    assert fake.accounts[PHONE]["dialogs"][501]["unread_count"] == 0
    await page.wait("[...document.querySelectorAll('.msg-metric')].find(e => e.innerText.startsWith('Непрочитані'))?.querySelector('strong')?.textContent === '5'")
    olena_view = [row for row in (await api(page, "dialogs?tab=all&limit=500"))["body"]["rows"] if row["title"] == "Олена Коваль"][0]
    assert olena_view["unread"] == 0 and olena_view["reply_state"] == "unanswered", olena_view
    checks = json.loads(await page.evaluate("""JSON.stringify((() => {
      const h = document.querySelector('.msg-history');
      return { days: h.querySelectorAll('.msg-day').length, service: h.querySelectorAll('.msg-service').length,
        photo: Boolean(h.querySelector('img.msg-media-img[alt="Фото"]')), video: Boolean(h.querySelector('.msg-media-video')),
        file: [...h.querySelectorAll('.msg-file-name')].map(e => e.textContent), audio: h.querySelectorAll('audio').length,
        sticker: Boolean(h.querySelector('[aria-label="Стікер"]')), link: Boolean(h.querySelector('a.msg-link-card')),
        inline: Boolean(h.querySelector('.msg-text a[href="https://example.com/olena"]')),
        forward: h.querySelector('.msg-forward')?.textContent, quote: h.querySelector('.msg-quote')?.textContent,
        reactions: h.querySelector('.msg-reaction')?.textContent, read: h.querySelectorAll('[data-status="read"]').length,
        outgoing: h.querySelectorAll('.msg-row[data-out="true"]').length, incoming: h.querySelectorAll('.msg-row[data-out="false"]').length,
        head: document.querySelector('.msg-chat-head').innerText } })())"""))
    assert checks["days"] >= 3 and checks["service"] >= 1, checks
    assert checks["photo"] and checks["video"] and checks["sticker"] and checks["link"] and checks["inline"], checks
    assert checks["file"] == ["CV_Olena_Koval.pdf"] and checks["audio"] == 1, checks
    assert checks["forward"] == "↪ Переслано від Ірина Мельник" and "Моє резюме" in checks["quote"], checks
    assert checks["reactions"] == "❤️ 1" and checks["read"] == 2 and checks["outgoing"] == 2 and checks["incoming"] == 10, checks
    assert "@olena_k" in checks["head"] and "Recruiter 1 · Київ" in checks["head"], checks
    await page.wait("[...document.querySelectorAll('.msg-history img.msg-media-img')].every(e => e.complete && e.naturalWidth > 0)")
    assert await page.evaluate("document.querySelector('.msg-history').scrollHeight - document.querySelector('.msg-history').scrollTop "
                               "- document.querySelector('.msg-history').clientHeight < 5"), "історія відкривається внизу"
    await shot(page, "04-open-chat", sizes=((1366, 768), (1536, 864), (1920, 1080)))
    # Цитата веде до повідомлення, на яке відповіли.
    await page.evaluate("document.querySelector('.msg-quote').click()")
    await page.wait("document.querySelector('[data-highlight]')?.innerText.includes('CV_Olena_Koval.pdf')")

    # 6. Перегляд медіа на весь екран: стрілки й Escape.
    await page.evaluate("document.querySelector('.msg-history img.msg-media-img[alt=\"Фото\"]').click()")
    await page.wait("Boolean(document.querySelector('.msg-viewer img')?.naturalWidth)")
    await page.contains("1 / 2")
    await shot(page, "05-media-viewer")
    await click_label(page, "Наступне")
    await page.contains("2 / 2")
    await page.call("Input.dispatchKeyEvent", type="keyDown", key="Escape", code="Escape", windowsVirtualKeyCode=27)
    await page.wait("!document.querySelector('.msg-viewer')")

    # 7. Контекстне меню діалогу: усі дії; Telegram-дії підтверджуються Telegram, «Важливі» — локально.
    await context_menu(page, dialog_row("Ігор Петренко"))
    labels = await page.evaluate("[...document.querySelectorAll('.msg-menu [role=menuitem]')].map(e => e.innerText.trim())")
    assert labels == ["Позначити прочитаним", "Позначити непрочитаним", "Закріпити", "Додати до важливих", "Архівувати",
                      "Вимкнути сповіщення", "Додати тег…"], labels
    assert await page.evaluate("document.querySelector('.msg-menu [role=menuitem]').disabled"), "прочитаний діалог не можна позначити прочитаним"
    await shot(page, "06-dialog-context-menu")
    await menu_item(page, "Додати до важливих")
    await page.wait(f"Boolean(({dialog_row('Ігор Петренко')})?.querySelector('[aria-label=\"Важливий\"]'))")
    await context_menu(page, dialog_row("Ігор Петренко"))
    await menu_item(page, "Закріпити")
    await page.wait(f"Boolean(({dialog_row('Ігор Петренко')})?.querySelector('[aria-label=\"Закріплено\"]'))")
    assert ("flag", PHONE, 502, "pinned", True) in fake.calls
    assert (await titles(page))[0] == "Ігор Петренко", "закріплений діалог — угорі"
    await context_menu(page, dialog_row("Ігор Петренко"))
    await menu_item(page, "Вимкнути сповіщення")
    await page.wait(f"Boolean(({dialog_row('Ігор Петренко')})?.querySelector('[aria-label=\"Сповіщення вимкнено\"]'))")
    assert ("flag", PHONE, 502, "muted", True) in fake.calls
    await context_menu(page, dialog_row("Ігор Петренко"))
    await menu_item(page, "Позначити непрочитаним")
    await page.wait(f"Boolean(({dialog_row('Ігор Петренко')})?.querySelector('.msg-count[aria-label=\"Непрочитані\"]'))")
    assert ("flag", PHONE, 502, "unread", True) in fake.calls
    await context_menu(page, dialog_row("Ігор Петренко"))
    await menu_item(page, "Позначити прочитаним")
    await page.wait(f"!({dialog_row('Ігор Петренко')})?.querySelector('.msg-count[aria-label=\"Непрочитані\"]')")
    assert [call for call in fake.calls if call[:3] == ("read", PHONE, 502)]
    await tab(page, "Важливі")
    await page.wait("document.querySelector('.msg-dialogs')?.dataset.total === '1'")
    await tab(page, "Усі")
    # Тег через підменю: створення нового тегу й призначення.
    await context_menu(page, dialog_row("Олена Коваль"))
    await menu_item(page, "Додати тег…")
    await page.wait("Boolean(document.querySelector('.msg-menu input[aria-label=\"Назва нового тегу\"]'))")
    await type_into(page, ".msg-menu input[aria-label='Назва нового тегу']", "Новий кандидат")
    await page.evaluate("document.querySelector('.msg-menu button[aria-label=\"Створити тег\"]').click()")
    await page.wait(f"({dialog_row('Олена Коваль')})?.querySelector('.msg-chip')?.textContent === 'Новий кандидат'")
    await page.wait("[...document.querySelectorAll('.msg-tagbar .msg-chip')].some(e => e.textContent === 'Новий кандидат')")
    # Архівування й повернення з архіву.
    await context_menu(page, dialog_row("Бот вакансій"))
    await menu_item(page, "Архівувати")
    await page.wait(f"!({dialog_row('Бот вакансій')})")
    assert ("flag", PHONE, 503, "archived", True) in fake.calls
    await tab(page, "Архів")
    await page.wait("document.querySelector('.msg-dialogs')?.dataset.total === '2'")
    await context_menu(page, dialog_row("Бот вакансій"))
    await menu_item(page, "Повернути з архіву")
    await page.wait("document.querySelector('.msg-dialogs')?.dataset.total === '1'")
    await tab(page, "Усі")
    # Помилка Telegram: стан не змінюється, показано зрозуміле повідомлення.
    fake.fail("set_dialog_flag", DialogSyncError("network"))
    await context_menu(page, dialog_row("Марта Дорош"))
    await menu_item(page, "Закріпити")
    await page.wait("Boolean(document.querySelector('.msg-banner[data-tone=danger]'))")
    assert not await page.evaluate(f"Boolean(({dialog_row('Марта Дорош')})?.querySelector('[aria-label=\"Закріплено\"]'))")
    await page.evaluate("[...document.querySelectorAll('.msg-banner button')].find(e => e.textContent === 'Закрити').click()")
    await page.wait("!document.querySelector('.msg-banner[data-tone=danger]')")

    # 8. Меню «Додаткові дії» в заголовку чату й пошук у діалозі.
    await click_label(page, "Додаткові дії")
    await page.wait("document.querySelector('.msg-menu')?.getAttribute('aria-label') === 'Додаткові дії з діалогом'")
    await shot(page, "07-chat-more-menu")
    await menu_item(page, "Оновити історію з Telegram")
    await click_label(page, "Пошук у діалозі")
    await type_into(page, ".msg-chatsearch input", "резюме")
    await click_text(page, "Знайти")
    await page.wait("document.querySelectorAll('[aria-label=\"Результати пошуку в діалозі\"] .msg-list-item').length === 2")
    await page.evaluate("document.querySelector('[aria-label=\"Результати пошуку в діалозі\"] .msg-list-item').click()")
    await page.wait("Boolean(document.querySelector('[data-highlight]'))")
    await click_label(page, "Закрити пошук")

    # 9. Поле введення: чернетка зберігається й відновлюється після перезавантаження сторінки.
    await type_into(page, "textarea.msg-input", "Графік 5/2, житло надаємо")
    await page.contains("Чернетку збережено")
    await page.wait(f"({dialog_row('Олена Коваль')})?.querySelector('.msg-dialog-preview')?.innerText.startsWith('Чернетка:')")
    await page.call("Page.reload")
    await page.wait("document.querySelector('.msg-chat-title strong')?.textContent === 'Олена Коваль'")
    await page.wait("document.querySelector('textarea.msg-input')?.value === 'Графік 5/2, житло надаємо'")
    await page.evaluate("window.confirm = () => true; true")
    await tab(page, "Чернетки")
    await page.wait("document.querySelector('.msg-dialogs')?.dataset.total === '1'")
    await tab(page, "Усі")
    # Shift+Enter — новий рядок, Enter — надсилання від акаунта діалогу.
    await page.evaluate("(e => { e.focus(); e.selectionStart = e.selectionEnd = e.value.length; return true })(document.querySelector('textarea.msg-input'))")
    await press_enter(page, shift=True)
    await page.call("Input.insertText", text="Чекаємо на вас!")
    await page.wait("document.querySelector('textarea.msg-input').value === 'Графік 5/2, житло надаємо\\nЧекаємо на вас!'")
    assert not await calls(fake, "send"), "Shift+Enter не надсилає"
    await press_enter(page)
    await page.wait("document.querySelector('textarea.msg-input').value === ''")
    await page.wait("[...document.querySelectorAll('.msg-row[data-out=true]')].some(e => e.innerText.includes('Чекаємо на вас!') && e.querySelector('[data-status=sent]'))")
    assert (await calls(fake, "send"))[-1] == ("send", PHONE, 501, "Графік 5/2, житло надаємо\nЧекаємо на вас!", None)
    await page.wait(f"({dialog_row('Олена Коваль')})?.querySelector('.msg-reply-state')?.dataset.state === 'answered'")
    # Відповідь на повідомлення через контекстне меню повідомлення.
    incoming = "[...document.querySelectorAll('.msg-row[data-out=false]')].find(e => e.innerText.includes('І чи є житло?'))"
    await context_menu(page, incoming)
    labels = await page.evaluate("[...document.querySelectorAll('.msg-menu [role=menuitem]')].map(e => e.innerText.trim())")
    assert labels == ["Відповісти", "Копіювати текст", "Перекласти"], labels
    await shot(page, "08-message-context-menu")
    await menu_item(page, "Відповісти")
    await page.wait("document.querySelector('.msg-replying')?.innerText.includes('І чи є житло?')")
    await type_into(page, "textarea.msg-input", "Так, житло є.")
    await click_label(page, "Надіслати")
    await page.wait("[...document.querySelectorAll('.msg-row[data-out=true]')].some(e => e.innerText.includes('Так, житло є.') && e.querySelector('.msg-quote') && e.querySelector('[data-status=sent]'))")
    assert (await calls(fake, "send"))[-1] == ("send", PHONE, 501, "Так, житло є.", 13), await calls(fake, "send")
    # Копіювання тексту повідомлення.
    await context_menu(page, incoming)
    await menu_item(page, "Копіювати текст")
    await page.wait("window.smokeClipboard.includes('І чи є житло?')")
    # Помилка надсилання: чесний статус «Не надіслано», «Повторити» й «Видалити».
    fake.fail("send_text", MessengerRejected("privacy"))
    await type_into(page, "textarea.msg-input", "Повідомлення з помилкою")
    await press_enter(page)
    failed = "[...document.querySelectorAll('.msg-row')].find(e => e.innerText.includes('Повідомлення з помилкою'))"
    await page.wait(f"Boolean(({failed})?.querySelector('[data-status=failed]')) && ({failed}).innerText.includes('Повторити')")
    assert not await page.evaluate(f"Boolean(({failed}).querySelector('[data-status=sent],[data-status=read]'))")
    await shot(page, "09-send-failed")
    await page.evaluate(f"[...({failed}).querySelectorAll('button')].find(e => e.textContent === 'Повторити').click()")
    await page.wait(f"Boolean(({failed})?.querySelector('[data-status=sent]'))")
    fake.fail("send_text", DialogSyncError("network"))
    await type_into(page, "textarea.msg-input", "Ще одна помилка")
    await press_enter(page)
    second = "[...document.querySelectorAll('.msg-row')].find(e => e.innerText.includes('Ще одна помилка'))"
    await page.wait(f"Boolean(({second})?.querySelector('[data-status=failed]'))")
    await page.evaluate(f"[...({second}).querySelectorAll('button')].find(e => e.textContent === 'Видалити').click()")
    await page.wait(f"!({second})")
    await page.evaluate("[...document.querySelectorAll('.msg-banner button')].filter(e => e.textContent === 'Закрити').forEach(e => e.click())")
    # Емодзі.
    await click_label(page, "Емодзі")
    await page.wait("Boolean(document.querySelector('.msg-emoji'))")
    await shot(page, "10-emoji")
    await page.evaluate("document.querySelector('.msg-emoji button').click()")
    await page.wait("document.querySelector('textarea.msg-input').value.length > 0")
    await set_field(page, "textarea.msg-input", "")

    # 10. Вкладення: меню, вибір файлу, попередній перегляд із підписом, надсилання; drag & drop і видалення.
    await click_label(page, "Вкладення")
    await page.wait("document.querySelectorAll('[aria-label=\"Меню вкладень\"] button').length === 4")
    items = await page.evaluate("[...document.querySelectorAll('[aria-label=\"Меню вкладень\"] button')].map(e => e.innerText.trim())")
    assert items == ["Фото", "Відео", "Документ", "Аудіофайл"], items
    await shot(page, "11-attach-menu")
    await page.call("Page.setInterceptFileChooserDialog", enabled=True)
    await click_text(page, "Фото", "button", "document.querySelector('[aria-label=\"Меню вкладень\"]')")
    await page.wait("document.querySelector('input[aria-label=\"Вибір файлу\"]')?.accept === 'image/*'")
    root = (await page.call("DOM.getDocument", depth=0))["root"]["nodeId"]
    node = (await page.call("DOM.querySelector", nodeId=root, selector="input[aria-label='Вибір файлу']"))["nodeId"]
    await page.call("DOM.setFileInputFiles", nodeId=node, files=[str(upload)])
    await page.wait("Boolean(document.querySelector('dialog[open][aria-label=\"Попередній перегляд вкладень\"] img'))")
    await page.contains("passport-photo.png")
    await type_into(page, "dialog[open] textarea[aria-label='Підпис до вкладення']", "Фото паспорта")
    await shot(page, "12-attach-preview")
    await click_text(page, "Надіслати (1)")
    await page.wait("!document.querySelector('dialog[open]')")
    sent_file = (await calls(fake, "send_file"))[-1]
    assert sent_file[:6] == ("send_file", PHONE, 501, "photo", "Фото паспорта", "passport-photo.png"), sent_file[:6]
    assert sent_file[6] == upload.read_bytes()
    # Список діалогів оновлюється одразу після надсилання вкладення, без очікування опитування.
    await page.wait(f"({dialog_row('Олена Коваль')})?.querySelector('.msg-dialog-preview')?.innerText === 'Ви: Фото · Фото паспорта'")
    await page.wait("[...document.querySelectorAll('.msg-row[data-out=true]')].some(e => e.innerText.includes('Фото паспорта') && e.querySelector('[data-status=sent]'))")
    await page.evaluate("""(() => { const dt = new DataTransfer();
      dt.items.add(new File(['%PDF-1.4 synthetic'], 'contract.pdf', { type: 'application/pdf' }));
      const chat = document.querySelector('.msg-chat'); const history = document.querySelector('.msg-history');
      chat.dispatchEvent(new DragEvent('dragenter', { bubbles: true, cancelable: true, dataTransfer: dt }));
      history.dispatchEvent(new DragEvent('drop', { bubbles: true, cancelable: true, dataTransfer: dt })); return true })()""")
    await page.wait("document.querySelector('dialog[open]')?.innerText.includes('contract.pdf')")
    await page.contains("Документ")
    await click_label(page, "Видалити вкладення contract.pdf", "document.querySelector('dialog[open]')")
    await page.wait("!document.querySelector('dialog[open]')")
    assert len(await calls(fake, "send_file")) == 1, "видалене вкладення не надсилається"
    # Помилка завантаження вкладення — чесне повідомлення в попередньому перегляді.
    fake.fail("send_file", MessengerRejected("media_invalid"))
    await click_label(page, "Вкладення")
    await click_text(page, "Документ", "button", "document.querySelector('[aria-label=\"Меню вкладень\"]')")
    await page.call("DOM.setFileInputFiles", nodeId=(await page.call("DOM.querySelector", nodeId=(await page.call("DOM.getDocument", depth=0))["root"]["nodeId"],
                                                                      selector="input[aria-label='Вибір файлу']"))["nodeId"], files=[str(upload)])
    await click_text(page, "Надіслати (1)")
    await page.wait("Boolean(document.querySelector('dialog[open] [role=alert]'))")
    await click_text(page, "Скасувати")
    await page.wait("!document.querySelector('dialog[open]')")
    await page.call("Page.setInterceptFileChooserDialog", enabled=False)
    await page.evaluate("[...document.querySelectorAll('.msg-banner button')].filter(e => e.textContent === 'Закрити').forEach(e => e.click())")

    # 11. Права панель «Інформація»: профіль, медіа, файли, посилання, нотатки, теги.
    await click_label(page, "Інформація")
    await page.wait("document.querySelector('.msg-body').dataset.side === 'open'")
    await page.contains("Telegram ID")
    profile = await page.evaluate("document.querySelector('.msg-facts').innerText")
    assert "501" in profile and "@olena_k" in profile and "Recruiter 1 · Київ" in profile, profile
    await shot(page, "13-contact-profile")
    await tab(page, "Медіа", "document.querySelector('.msg-side')")
    await page.wait("document.querySelectorAll('.msg-grid button').length === 3")
    await page.evaluate("document.querySelector('.msg-grid button').click()")
    await page.wait("Boolean(document.querySelector('.msg-viewer'))")
    await click_label(page, "Закрити перегляд")
    await page.wait("!document.querySelector('.msg-viewer')")
    await shot(page, "14-contact-media")
    await tab(page, "Файли", "document.querySelector('.msg-side')")
    await page.wait("document.querySelector('[aria-label=\"Файли діалогу\"]')?.innerText.includes('CV_Olena_Koval.pdf')")
    await tab(page, "Посилання", "document.querySelector('.msg-side')")
    await page.wait("document.querySelector('[aria-label=\"Посилання діалогу\"]')?.innerText.includes('https://example.com/olena')")
    await tab(page, "Нотатки", "document.querySelector('.msg-side')")
    await page.contains("У Telegram не надсилаються.")
    await type_into(page, "textarea[aria-label='Нова нотатка']", "Має посвідчення категорії C. Передзвонити в понеділок.")
    await click_text(page, "Додати нотатку")
    await page.wait("document.querySelector('[aria-label=\"Нотатки\"]')?.innerText.includes('категорії C')")
    await click_label(page, "Редагувати нотатку")
    await set_field(page, "textarea[aria-label='Редагування нотатки']", "Має посвідчення категорії C і CE.")
    await click_text(page, "Зберегти нотатку")
    await page.wait("document.querySelector('[aria-label=\"Нотатки\"]')?.innerText.includes('C і CE')")
    await type_into(page, "textarea[aria-label='Нова нотатка']", "Тимчасова нотатка")
    await click_text(page, "Додати нотатку")
    await page.wait("document.querySelectorAll('[aria-label=\"Нотатки\"] .msg-list-item').length === 2")
    await page.evaluate("[...document.querySelectorAll('[aria-label=\"Нотатки\"] .msg-list-item')].find(e => e.innerText.includes('Тимчасова'))"
                        ".querySelector('[aria-label=\"Видалити нотатку\"]').click()")
    await page.wait("document.querySelectorAll('[aria-label=\"Нотатки\"] .msg-list-item').length === 1")
    assert not [call for call in fake.calls if call[0] in ("send", "send_file") and "категорії" in str(call)], "нотатки не надсилаються"
    await shot(page, "15-notes")
    await tab(page, "Теги", "document.querySelector('.msg-side')")
    for name, color in (("Зацікавлений", 2), ("Потрібно передзвонити", 4)):
        await type_into(page, "input[aria-label='Назва тегу']", name)
        await page.evaluate(f"document.querySelectorAll('[aria-label=\"Колір тегу\"] button')[{color}].click()")
        await click_text(page, "Створити тег")
        await page.wait(f"document.querySelector('input[aria-label=\"Тег {name}\"]')?.checked === true")
    await page.evaluate("document.querySelector('input[aria-label=\"Тег Новий кандидат\"]').click()")
    await page.wait("document.querySelector('input[aria-label=\"Тег Новий кандидат\"]')?.checked === false")
    await page.wait(f"[...({dialog_row('Олена Коваль')}).querySelectorAll('.msg-chip')].map(e => e.textContent).join(',') === 'Зацікавлений,Потрібно передзвонити'")
    await shot(page, "16-tags")
    # Фільтр списку за тегом.
    await page.evaluate("[...document.querySelectorAll('.msg-tagbar .msg-chip')].find(e => e.textContent === 'Зацікавлений').click()")
    await page.wait("document.querySelector('.msg-dialogs')?.dataset.total === '1'")
    await page.evaluate("[...document.querySelectorAll('.msg-tagbar .msg-chip')].find(e => e.textContent === 'Зацікавлений').click()")
    await page.wait("document.querySelector('.msg-dialogs')?.dataset.total === '305'")

    # 12. AI вимкнено типово: чесний стан і перехід до налаштувань. Підключення — лише вибором користувача.
    await page.evaluate("[...document.querySelectorAll('.msg-side [role=tab]')].find(e => e.innerText.includes('AI-помічник')).click()")
    await page.contains("AI не підключено")
    await shot(page, "17-ai-off")
    await click_text(page, "Налаштувати AI")
    await page.wait("document.querySelector('dialog[open] [role=tab][aria-selected=true]')?.innerText.trim() === 'AI'")
    await shot(page, "18-settings-ai-off")
    await set_field(page, "dialog[open] #msg-provider", "openai")
    await set_field(page, "dialog[open] #msg-url", "http://127.0.0.1:9/v1")
    await set_field(page, "dialog[open] #msg-model", "synthetic-model")
    await set_field(page, "dialog[open] #msg-key", "synthetic-local-key")
    await set_field(page, "dialog[open] #msg-instructions", "Звертайся на «ви».")
    await click_text(page, "Перевірити підключення", "button", "document.querySelector('dialog[open]')")
    await page.contains("Підключення до AI працює.")
    settings = (await api(page, "settings"))["body"]["ai"]
    assert settings["provider"] == "openai" and settings["api_key_set"] and "api_key" not in settings, settings
    assert "synthetic-local-key" not in json.dumps((await api(page, "settings"))["body"]) + json.dumps((await api(page, "info"))["body"])
    await page.wait("document.querySelector('#msg-key')?.value === ''")
    await shot(page, "19-settings-ai")
    await click_label(page, "Закрити", "document.querySelector('dialog[open]')")
    await page.wait("!document.querySelector('dialog[open]')")

    # 13. AI-помічник: варіанти відповіді, редактор, перекладач, аналіз. Нічого не надсилається без користувача.
    before = len(await calls(fake, "send"))
    files_before = len(await calls(fake, "send_file"))
    await tab(page, "Відповідь", "document.querySelector('.msg-side')")
    await click_text(page, "Згенерувати")
    await page.wait("document.querySelectorAll('.msg-variant').length === 3")
    await click_text(page, "Перегенерувати")
    await page.wait("document.querySelectorAll('.msg-variant').length === 3")
    await page.evaluate("[...document.querySelectorAll('.msg-variant')][0].querySelectorAll('button')[0].click()")  # Скоротити
    await page.wait("!document.querySelector('.msg-variant')?.innerText.includes('Оновлення варіанта')")
    await page.evaluate("[...document.querySelectorAll('.msg-variant')][1].querySelectorAll('button')[1].click()")  # Деталізувати
    await page.wait("!document.querySelectorAll('.msg-variant')[1]?.innerText.includes('Оновлення варіанта')")
    await page.evaluate("document.querySelectorAll('.msg-variant')[2].querySelector('[aria-label=\"Копіювати варіант\"]').click()")
    await page.wait("window.smokeClipboard.includes('Так, звісно.')")
    await shot(page, "20-ai-reply")
    await page.evaluate("[...document.querySelectorAll('.msg-variant')[2].querySelectorAll('button')].find(e => e.textContent === 'Вставити в повідомлення').click()")
    await page.wait("document.querySelector('textarea.msg-input').value === 'Так, звісно.'")
    assert len(await calls(fake, "send")) == before, "AI не надсилає повідомлення"
    await tab(page, "Редактор", "document.querySelector('.msg-side')")
    for mode in ("Зробити професійним", "Змінити тон", "Власна інструкція"):
        await page.evaluate(f"[...document.querySelectorAll('[aria-label=\"Режим редагування\"] label')].find(e => e.innerText.trim() === {js(mode)}).click()")
    await set_field(page, "textarea[aria-label='Власна інструкція']", "Додай подяку")
    await click_text(page, "Покращити текст")
    await page.wait("document.querySelector('.msg-side .msg-variant')?.innerText.includes('Відредагований текст')")
    await shot(page, "21-ai-editor")
    await click_text(page, "Вставити в повідомлення", "button", "document.querySelector('.msg-side')")
    await page.wait("document.querySelector('textarea.msg-input').value === 'Відредагований текст'")
    # Перекладач: отримане повідомлення через меню «Перекласти».
    await context_menu(page, "[...document.querySelectorAll('.msg-row[data-out=false]')].find(e => e.innerText.includes('який графік роботи'))")
    await menu_item(page, "Перекласти")
    await page.wait("document.querySelector('textarea[aria-label=\"Текст для перекладу\"]')?.value === 'Скажіть, будь ласка, який графік роботи?'")
    await set_field(page, ".msg-side select[aria-label='Мова перекладу']", "en")
    await click_text(page, "Перекласти", "button", "document.querySelector('.msg-side')")
    await page.wait("document.querySelector('.msg-side .msg-variant')?.innerText.includes('Hello')")
    await page.contains("Мова оригіналу: українська")
    await shot(page, "22-ai-translator")
    await tab(page, "Аналіз діалогу", "document.querySelector('.msg-side')")
    await click_text(page, "Проаналізувати діалог")
    await page.wait("document.querySelector('[aria-label=\"Аналіз діалогу\"]')?.innerText.includes('Надіслати умови')")
    await shot(page, "23-ai-analysis")
    assert len(await calls(fake, "send")) == before and len(await calls(fake, "send_file")) == files_before, "AI нічого не надсилає"
    # Переклад власної чернетки з поля введення.
    await click_label(page, "Переклад")
    await set_field(page, "[aria-label='Переклад чернетки'] select", "en")
    await click_text(page, "Перекласти", "button", "document.querySelector('[aria-label=\"Переклад чернетки\"]')")
    await page.wait("document.querySelector('textarea.msg-input').value === 'Hello'")
    await set_field(page, "textarea.msg-input", "")
    await click_label(page, "Закрити панель")
    await page.wait("document.querySelector('.msg-body').dataset.side === 'closed'")

    # 14. Шаблони: категорії, створення зі змінними, обране, пошук, дублювання, видалення, вставлення без надсилання.
    await click_label(page, "Шаблони", "document.querySelector('.msg-top')")
    await page.wait("Boolean(document.querySelector('dialog[open][aria-label=\"Керування шаблонами\"]'))")
    await page.contains("Шаблонів ще немає")
    await type_into(page, "dialog[open] input[aria-label='Назва нової категорії']", "Рекрутинг")
    await click_label(page, "Створити категорію", "document.querySelector('dialog[open]')")
    await page.wait("[...document.querySelectorAll('dialog[open] .msg-cat')].some(e => e.textContent === 'Рекрутинг' && e.getAttribute('aria-pressed') === 'true')")
    await click_label(page, "Новий шаблон", "document.querySelector('dialog[open]')")
    await type_into(page, "dialog[open] #msg-tpl-title", "Привітання")
    await type_into(page, "dialog[open] #msg-tpl-text", "Вітаю, ")
    await page.evaluate("[...document.querySelectorAll('dialog[open] [aria-label=\"Змінні\"] button')].find(e => e.textContent === '{{first_name}}').click()")
    await page.wait("document.querySelector('dialog[open] #msg-tpl-text').value === 'Вітаю, {{first_name}}'")
    await set_field(page, "dialog[open] #msg-tpl-text", "Вітаю, {{first_name}}! Дякуємо за інтерес до вакансії.")
    await page.wait("document.querySelector('dialog[open] [aria-label=\"Попередній перегляд шаблону\"]').innerText === 'Вітаю, Олена! Дякуємо за інтерес до вакансії.'")
    await click_text(page, "Створити шаблон", "button", "document.querySelector('dialog[open]')")
    await page.contains("Шаблон створено")
    await click_text(page, "Дублювати", "button", "document.querySelector('dialog[open]')")
    await page.contains("Створено копію")
    await page.wait("document.querySelectorAll('dialog[open] .msg-tpl').length === 2")
    await click_text(page, "Видалити", "button", "document.querySelector('dialog[open] section[aria-label=\"Редактор шаблону\"]')")
    await page.wait("document.querySelectorAll('dialog[open] .msg-tpl').length === 1")
    await click_label(page, "Додати Привітання до обраних", "document.querySelector('dialog[open]')")
    await page.wait("Boolean(document.querySelector('dialog[open] [aria-label=\"Прибрати Привітання з обраних\"]'))")
    await click_text(page, "Обрані", "button.msg-cat", "document.querySelector('dialog[open]')")
    await page.wait("document.querySelectorAll('dialog[open] .msg-tpl').length === 1")
    await type_into(page, "dialog[open] input[aria-label='Пошук шаблонів']", "немає такого")
    await page.contains("Нічого не знайдено")
    await set_field(page, "dialog[open] input[aria-label='Пошук шаблонів']", "")
    await click_label(page, "Перейменувати категорію Рекрутинг", "document.querySelector('dialog[open]')")
    await set_field(page, "dialog[open] input[aria-label='Нова назва категорії']", "Рекрутинг · водії")
    await click_text(page, "Зберегти", "button", "document.querySelector('dialog[open]')")
    await page.contains("Категорію перейменовано")
    await page.evaluate("document.querySelector('dialog[open] .msg-tpl').click()")
    await page.wait("document.querySelector('dialog[open] #msg-tpl-title').value === 'Привітання'")
    await shot(page, "24-template-editor")
    await click_text(page, "Вставити в повідомлення", "button", "document.querySelector('dialog[open]')")
    await page.wait("!document.querySelector('dialog[open]')")
    await page.wait("document.querySelector('textarea.msg-input').value === 'Вітаю, Олена! Дякуємо за інтерес до вакансії.'")
    await set_field(page, "textarea.msg-input", "")
    # Швидкі шаблони з поля введення.
    await click_label(page, "Шаблони", "document.querySelector('.msg-composer')")
    await page.wait("document.querySelectorAll('.msg-quickpanel .msg-tpl').length === 1")
    await shot(page, "25-quick-templates")
    await page.evaluate("document.querySelector('.msg-quickpanel .msg-tpl').click()")
    await page.wait("document.querySelector('textarea.msg-input').value === 'Вітаю, Олена! Дякуємо за інтерес до вакансії.'")
    assert len(await calls(fake, "send")) == before, "шаблон лише вставляється"
    await set_field(page, "textarea.msg-input", "")

    # 15. Налаштування: усі вкладки, збереження, діагностика й перевірка підключення акаунта.
    await click_label(page, "Налаштування", "document.querySelector('.msg-top')")
    await page.wait("Boolean(document.querySelector('dialog[open] #msg-font'))")
    await set_field(page, "dialog[open] #msg-font", "15")
    await set_field(page, "dialog[open] #msg-density", "compact")
    await shot(page, "26-settings-general")
    await click_text(page, "Зберегти загальні налаштування", "button", "document.querySelector('dialog[open]')")
    await page.wait("document.querySelector('section.msg').dataset.density === 'compact'")
    await page.wait("getComputedStyle(document.querySelector('section.msg')).getPropertyValue('--msg-font').trim() === '15px'")
    await tab(page, "Сповіщення", "document.querySelector('dialog[open]')")
    await page.contains("Сповіщення окремих акаунтів")
    await click_text(page, "Перевірити сповіщення", "button", "document.querySelector('dialog[open]')")
    await page.contains("Сповіщення показано.")
    await page.evaluate("document.querySelector('dialog[open] input[aria-label=\"Recruiter 2\"]').click()")
    await page.wait("document.querySelector('dialog[open] input[aria-label=\"Recruiter 2\"]').checked === false")
    assert not [row for row in (await api(page, "accounts"))["body"] if row["id"] == 2][0]["notify"]
    await shot(page, "27-settings-notifications")
    await tab(page, "Синхронізація", "document.querySelector('dialog[open]')")
    await page.wait("Boolean(document.querySelector('dialog[open] [aria-label=\"Статуси синхронізації акаунтів\"]'))")
    await page.contains("Версія контракту")
    await page.wait("document.querySelector('dialog[open] [aria-label=\"Діагностика\"]')?.innerText.includes('актуальний')")
    first = "[...document.querySelectorAll('dialog[open] [aria-label=\"Статуси синхронізації акаунтів\"] .msg-list-item')].find(e => e.innerText.includes('Recruiter 1 · Київ'))"
    await page.evaluate(f"[...({first}).querySelectorAll('button')].find(e => e.innerText.trim() === 'Перевірити підключення').click()")
    await page.wait(f"({first}).innerText.includes('Підключення працює') || ({first}).innerText.includes('синхронізовано')")
    disconnected = "[...document.querySelectorAll('dialog[open] [aria-label=\"Статуси синхронізації акаунтів\"] .msg-list-item')].find(e => e.innerText.includes('Відключений акаунт'))"
    assert await page.evaluate(f"[...({disconnected}).querySelectorAll('button')].every(e => e.disabled || e.getAttribute('aria-disabled') === 'true')")
    await page.evaluate(f"[...({first}).querySelectorAll('button')].find(e => e.innerText.trim() === 'Оновити історію').click()")
    # Автоматичне отримання типово ввімкнене; стан з'єднання кожного акаунта видно в списку.
    assert await page.evaluate("document.querySelector('dialog[open] input[aria-label=\"Автоматичне отримання повідомлень\"]').checked")
    await page.wait(f"({first}).innerText.includes('отримання не запущено')")
    await page.evaluate("document.querySelector('dialog[open] input[aria-label=\"Автоматичне отримання повідомлень\"]').click()")
    await set_field(page, "dialog[open] #msg-interval", "300")
    await shot(page, "28-settings-sync")
    await click_text(page, "Зберегти синхронізацію", "button", "document.querySelector('dialog[open]')")
    await page.wait("Boolean(document.querySelector('dialog[open]'))")
    for _ in range(40):
        if (await api(page, "settings"))["body"]["sync"] == {"auto": False, "interval": 300}:
            break
        await page.evaluate("new Promise(resolve => setTimeout(() => resolve(true), 100))")
    sync_settings = (await api(page, "settings"))["body"]["sync"]
    assert sync_settings == {"auto": False, "interval": 300}, sync_settings
    await page.wait("document.querySelector('.msg-sync').title.includes('вимкнено')")
    await page.evaluate("document.querySelector('dialog[open] input[aria-label=\"Автоматичне отримання повідомлень\"]').click()")
    await click_text(page, "Зберегти синхронізацію", "button", "document.querySelector('dialog[open]')")
    for _ in range(40):
        if (await api(page, "settings"))["body"]["sync"]["auto"]:
            break
        await page.evaluate("new Promise(resolve => setTimeout(() => resolve(true), 100))")
    assert (await api(page, "settings"))["body"]["sync"]["auto"], "отримання знову ввімкнено"
    await tab(page, "AI", "document.querySelector('dialog[open]')")
    await page.wait("document.querySelector('dialog[open] #msg-provider')?.value === 'openai'")
    await click_label(page, "Закрити", "document.querySelector('dialog[open]')")
    await page.wait("!document.querySelector('dialog[open]')")

    # 16. Нове вхідне повідомлення приходить саме — через постійне з'єднання (приймач), без натискання «Оновити»:
    # сповіщення, лічильники, вкладка «Непрочитані».
    from test_messenger import START
    await router.sync.wait()
    receiver = router.receiver
    receiver.start()
    async with asyncio.timeout(60):
        while not (receiver.summary()["total"] and receiver.summary()["online"] == receiver.summary()["total"]
                   and all(gate.is_set() for gate in receiver.ready.values())):
            await asyncio.sleep(.1)
    assert ("listen", THIRD) in fake.calls and ("listen", "0000500") not in fake.calls, "відключений акаунт без з'єднання"
    await page.wait("/На зв'язку \\d+\\/\\d+/.test(document.querySelector('.msg-sync').innerText)")
    refreshes = len(await calls(fake, "dialogs"))
    now = (datetime.utcnow() - START).total_seconds() / 60 or .01
    row = fake.append(THIRD, 701, "Czy mogę przyjść jutro na rozmowę?", minutes=now)
    fake.accounts[THIRD]["dialogs"][701]["unread_count"] = 2
    fake.push(THIRD, {"type": "message", "peer_id": 701, "message": row, "user": None})
    # Вимкнений діалог (Ігор) не сповіщає, навіть коли приходить нове повідомлення.
    row = fake.append(PHONE, 502, "Повідомлення у вимкненому діалозі", minutes=now)
    fake.accounts[PHONE]["dialogs"][502]["unread_count"] = 1
    fake.push(PHONE, {"type": "message", "peer_id": 502, "message": row, "user": None})
    await page.wait("[...document.querySelectorAll('.msg-toast')].some(e => e.innerText.includes('jutro na rozmowę'))")
    await page.wait(f"({dialog_row('Piotr Nowak')})?.querySelector('.msg-count')?.textContent === '2'")
    await page.wait(f"({dialog_row('Ігор Петренко')})?.querySelector('.msg-count')?.textContent === '1'")
    assert not await page.evaluate("[...document.querySelectorAll('.msg-toast')].some(e => e.innerText.includes('вимкненому'))")
    assert len(await calls(fake, "dialogs")) == refreshes, "нове повідомлення прийшло подією, без повторної звірки"
    await shot(page, "29-incoming-toast")
    await page.evaluate("[...document.querySelectorAll('.msg-toast')].find(e => e.innerText.includes('jutro na rozmowę')).click()")
    await page.wait("document.querySelector('.msg-chat-title strong')?.textContent === 'Piotr Nowak'")
    await page.wait("[...document.querySelectorAll('.msg-row')].some(e => e.innerText.includes('jutro na rozmowę'))")
    # Відкритий зі сповіщення діалог прочитано автоматично.
    async with asyncio.timeout(15):
        while not [call for call in fake.calls if call[:3] == ("read", THIRD, 701)]:
            await asyncio.sleep(.1)
    # Нове повідомлення в активний відкритий діалог: показане користувачу — одразу прочитане в Telegram.
    live = fake.append(THIRD, 701, "Dziękuję, będę o 10:00", minutes=now)
    fake.accounts[THIRD]["dialogs"][701]["unread_count"] = 1
    fake.push(THIRD, {"type": "message", "peer_id": 701, "message": live, "user": None})
    await page.wait("[...document.querySelectorAll('.msg-row')].some(e => e.innerText.includes('będę o 10:00'))")
    async with asyncio.timeout(15):
        while ("read", THIRD, 701, live["telegram_id"]) not in fake.calls:
            await asyncio.sleep(.1)
    await page.wait(f"!({dialog_row('Piotr Nowak')})?.querySelector('.msg-count[aria-label=\"Непрочитані\"]')")
    piotr = [row for row in (await api(page, "dialogs?tab=unread&limit=500"))["body"]["rows"] if row["title"] == "Piotr Nowak"]
    assert not piotr, "прочитаний діалог зник із «Непрочитаних»"
    await receiver.stop()  # далі — детерміновані сценарії без живих подій

    # 17. Довга історія: поступове завантаження старіших повідомлень під час прокручування вгору й кнопка «вниз».
    await open_dialog(page, "Марта Дорош")
    await page.wait("document.querySelectorAll('.msg-history [data-message]').length === 30")
    history = "document.querySelector('.msg-history')"
    for expected in (80, 120):
        await page.evaluate(f"({history}).scrollTop = 0; ({history}).dispatchEvent(new Event('scroll')); true")
        await page.wait(f"document.querySelectorAll('.msg-history [data-message]').length === {expected}")
    await page.wait("document.querySelector('.msg-history').innerText.includes('Початок переписки')")
    await page.evaluate(f"({history}).scrollTop = 0; ({history}).dispatchEvent(new Event('scroll')); true")
    await page.wait("Boolean(document.querySelector('.msg-jump'))")
    await shot(page, "30-long-history")
    await click_label(page, "До останнього повідомлення")
    await page.wait("!document.querySelector('.msg-jump')")
    sent_ids = sorted(int(text) for text in await page.evaluate(
        "[...document.querySelectorAll('.msg-history .msg-text')].map(e => e.textContent.replace('Повідомлення ', ''))"))
    assert sent_ids == list(range(1, 121)), "без дублікатів і пропусків"

    # 18. Обмеження Telegram і недоступність: чесні статуси, без обходу FloodWait.
    await router.sync.wait()
    fake.fail("read_dialogs", DialogSyncError("rate_limit", 600, scope="account"))
    await click_label(page, "Оновити")
    await page.wait("document.querySelector('.msg-sync')?.textContent.startsWith('Помилки синхронізації: 1')")
    restricted = [row for row in (await api(page, "accounts"))["body"] if row["status"] == "restricted"]
    assert len(restricted) == 1 and restricted[0]["retry_at"], restricted
    await page.wait(f"[...document.querySelectorAll('.msg-account')].some(e => e.innerText.includes({js(restricted[0]['name'])}) && e.innerText.includes('Обмеження Telegram'))"
                    f" || [...document.querySelectorAll('.msg-account')].some(e => e.innerText.includes({js(restricted[0]['name'])}) && e.querySelector('[data-tone=warn]'))")
    flood_calls = len(fake.calls)  # позиція в повному журналі викликів (не лише «dialogs»)
    await router.sync.wait()
    await api(page, "sync", "POST")
    await router.sync.wait()
    assert ("dialogs", f"000{restricted[0]['id']:04d}") not in fake.calls[flood_calls:], "акаунт із FloodWait пропускається"
    await shot(page, "31-flood-wait")

    # 19. Захист від розбіжності версій: застарілий контракт блокує надсилання; сервер відхиляє запит без контракту.
    check = await api(page, "dialogs/1/draft", "PUT", {"text": "x"}, contract=False)
    assert check["status"] == 409 and check["body"]["detail"]["code"] == "contract_mismatch", check
    await page.evaluate("sessionStorage.setItem('smokeMode', 'stale'); location.reload(); true")
    await page.wait("Boolean(document.querySelector('.msg-banner[data-tone=danger]'))")
    await page.contains("Перезапустіть GramGPT")
    await page.wait("document.querySelector('textarea.msg-input')?.disabled === true")
    assert await page.evaluate("document.querySelector('button[aria-label=\"Оновити\"]').disabled")
    await shot(page, "32-stale-contract")
    # Сервер недоступний: банер і кнопка «Повторити».
    await page.evaluate("sessionStorage.setItem('smokeMode', 'offline'); location.reload(); true")
    await page.contains("Сервер GramGPT недоступний.")
    await shot(page, "33-offline")
    await page.evaluate("sessionStorage.removeItem('smokeMode'); true")
    await click_text(page, "Повторити")
    await page.wait("!document.body.innerText.includes('Сервер GramGPT недоступний.')")
    # Немає підключених акаунтів.
    await page.evaluate("sessionStorage.setItem('smokeMode', 'empty'); location.reload(); true")
    await page.contains("Немає підключених Telegram-акаунтів")
    await shot(page, "34-no-accounts")
    await page.evaluate("sessionStorage.removeItem('smokeMode'); true")

    connected_before = (await api(page, "info"))["body"]["totals"]["accounts_connected"]
    # 20. Збереження після перезапуску сервера: новий маршрутизатор, та сама база; дані й налаштування на місці.
    router = mount()
    await page.call("Page.reload")
    await page.wait("document.querySelector('.msg-chat-title strong')?.textContent === 'Марта Дорош'")
    info = (await api(page, "info"))["body"]
    assert info["revision"] == 0 and info["totals"]["accounts_connected"] == connected_before, info
    olena = (await api(page, "dialogs?search=олена"))["body"]["rows"][0]
    assert olena["tags"] and len(olena["tags"]) == 2, olena
    notes = (await api(page, f"dialogs/{olena['id']}/notes"))["body"]
    assert [row["text"] for row in notes] == ["Має посвідчення категорії C і CE."], notes
    templates = (await api(page, "templates"))["body"]
    assert [row["title"] for row in templates["templates"]] == ["Привітання"] and templates["templates"][0]["favorite"], templates
    assert [row["name"] for row in templates["categories"]] == ["Рекрутинг · водії"], templates["categories"]
    settings = (await api(page, "settings"))["body"]
    assert settings["general"]["density"] == "compact" and settings["ai"]["provider"] == "openai" and settings["ai"]["api_key_set"], settings
    await page.wait("document.querySelector('section.msg').dataset.density === 'compact'")
    await page.wait("document.querySelector('.msg-dialogs')?.dataset.total === '305'")
    important = (await api(page, "dialogs?tab=important"))["body"]["rows"]
    assert [row["title"] for row in important] == ["Ігор Петренко"], important
    await shot(page, "35-after-restart")

    errors = await page.evaluate("window.smokeErrors")
    assert not errors, errors
    assert not [call for call in fake.calls if call[0] in ("send", "send_file") and call[1] != PHONE], "надсилання лише від акаунта діалогу"
    print(json.dumps({"telegram_calls": len(fake.calls), "sent": len(await calls(fake, "send")),
                      "files": len(await calls(fake, "send_file")), "ai_prompts": len(ai.prompts)}, ensure_ascii=False))
