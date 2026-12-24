"""Run Chat Mailings in installed Chrome against isolated FastAPI fixtures."""

import asyncio
import base64
import gc
import io
import json
import os
import sqlite3
import subprocess
import sys
import unittest
from contextlib import closing
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from zipfile import ZipFile

import uvicorn
import websockets
from sqlalchemy import select
from starlette.staticfiles import StaticFiles
from telethon.errors import FloodWaitError, SlowModeWaitError

from test_classification_queue_api import AsyncClient, main
from test_mailing_api import CHAT, MailingAPITests, mp4_fixture, png_fixture
from mailing_models import MailingMedia
from models import CoordinatorRestriction, CoordinatorTask, PublicationTemplate, TelegramChat, Vacancy


async def seed_catalog(fixture, client):
    video = await fixture.request(client, "POST", "/media", 201, content=mp4_fixture())
    now = fixture.aware_now().replace(tzinfo=None)
    async with fixture.sessions() as db:
        db.add_all(Vacancy(
            fingerprint=f"fixture-{i}", title=f"Vacancy {i}", country="Poland", description="Synthetic",
            source=f"urn:test:catalog:{i}", valid_until=date(2099, 12, 31), status="verified",
            verified_at=now, created_at=now, updated_at=now,
        ) for i in range(201))
        db.add_all(PublicationTemplate(name=f"A {i:03d}", name_key=f"a {i:03d}", body="{title}", updated_at=now)
                   for i in range(201))
        db.add_all(MailingMedia(id=f"{i:032x}", kind="photo", suffix=".png", sha256="0" * 64,
                               size=1, uploaded_at=now + timedelta(seconds=1))
                   for i in range(201))
        await db.commit()
    return video


class ChromePage:
    visible = """e.getClientRects().length &&
        [...document.querySelectorAll('details:not([open])')].every(
            panel => !panel.contains(e) || panel.firstElementChild.contains(e))"""

    def __init__(self, socket):
        self.socket = socket
        self.sequence = 0
        self.pending = {}
        self.dialogs = 0
        self.api_statuses = {}
        self.exceptions = []
        self.reader = asyncio.create_task(self.read())

    async def read(self):
        async for packet in self.socket:
            message = json.loads(packet)
            if "id" in message:
                future = self.pending.pop(message["id"], None)
                if future is not None and not future.done():
                    future.set_result(message)
            elif message.get("method") == "Page.javascriptDialogOpening":
                self.dialogs += 1
                asyncio.create_task(self.call("Page.handleJavaScriptDialog", accept=True))
            elif message.get("method") == "Runtime.exceptionThrown":
                self.exceptions.append(message["params"]["exceptionDetails"]["text"])
            elif message.get("method") == "Network.responseReceived":
                response = message["params"]["response"]
                if "/api/chat-mailings/" in response["url"]:
                    status = int(response["status"])
                    self.api_statuses[status] = self.api_statuses.get(status, 0) + 1

    async def call(self, method, timeout=20, **params):
        self.sequence += 1
        number = self.sequence
        future = asyncio.get_running_loop().create_future()
        self.pending[number] = future
        await self.socket.send(json.dumps({"id": number, "method": method, "params": params}))
        try:
            packet = await asyncio.wait_for(future, timeout)
        finally:
            self.pending.pop(number, None)
        if "error" in packet:
            raise AssertionError(packet["error"])
        return packet["result"]

    async def evaluate(self, source, timeout=20):
        result = await self.call("Runtime.evaluate", timeout=timeout, expression=source, returnByValue=True, awaitPromise=True)
        if "exceptionDetails" in result:
            raise AssertionError(result["result"])
        return result["result"].get("value")

    async def wait(self, expression):
        try:
            async with asyncio.timeout(25):
                while not (value := await self.evaluate(expression)):
                    await asyncio.sleep(0.15)
                return value
        except TimeoutError:
            context = await self.evaluate("""JSON.stringify({
                feedback: [...document.querySelectorAll('[role=alert], [role=status]')].map(node => node.textContent),
                errors: window.smokeErrors,
                view: document.body.innerText.slice(-2200)
            })""")
            raise AssertionError(f"Missing {expression}\n{context}") from None

    async def contains(self, text):
        await self.wait(f"document.body.innerText.includes({json.dumps(text)})")

    @staticmethod
    def advanced(check, exact=False):
        """Вираз: як користувач, відкрити «Додаткові налаштування», якщо потрібний елемент лише там."""
        return (f"(panel => {{ if (panel && !panel.open && [...panel.querySelectorAll('summary,button,label')]"
                f".some(e => (e.textContent ?? '').trim(){' === ' + check if exact else '.startsWith(' + check + ')'}))"
                " panel.open = true; return true; })"
                "(document.getElementById('mailing-advanced'))")

    async def click(self, name):
        opener = self.advanced(json.dumps(name), exact=True)
        selector = (f"[...(document.querySelector('dialog[open]') ?? document).querySelectorAll('button,a,summary')]"
                    f".find(e => !e.disabled && {self.visible} && "
                    f"(e.innerText.trim() === {json.dumps(name)} || e.getAttribute('aria-label') === {json.dumps(name)}))")
        await self.wait(f"{opener} && Boolean({selector})")
        await self.evaluate(f"void setTimeout(() => ({selector}).click(), 0)")

    async def fill(self, label, value):
        opener = self.advanced(json.dumps(label))
        selector = (
            f"(() => {{const label = [...(document.querySelector('dialog[open]') ?? document).querySelectorAll('label')]"
            f".find(e => {self.visible} && [...e.childNodes].filter(n => n.nodeType===3)"
            f".map(n => n.textContent).join('').trim() === {json.dumps(label)}); "
            "return label?.control ?? label?.querySelector('input,select,textarea');})()"
        )
        await self.wait(f"{opener} && (() => {{const e = {selector}; return Boolean(e && (e.tagName !== 'SELECT' || "
                        f"[...e.options].some(option => option.value === {json.dumps(value)})));}})()")
        await self.evaluate(f"""(() => {{
          const element = {selector};
          if (element.type === 'checkbox') {{
            if (element.checked !== {json.dumps(value)}) setTimeout(() => element.click(), 0);
          }} else {{
            Object.getOwnPropertyDescriptor(Object.getPrototypeOf(element), 'value').set.call(element, {json.dumps(value)});
            element.dispatchEvent(new Event(element.tagName === 'SELECT' ? 'change' : 'input', {{ bubbles: true }}));
          }}
        }})()""")

    async def fill_named(self, name, value):
        """Заповнює поле за доступною назвою (aria-label), коли видимий підпис повторюється."""
        selector = (f"[...(document.querySelector('dialog[open]') ?? document).querySelectorAll('input,select,textarea')]"
                    f".find(e => {self.visible} && e.getAttribute('aria-label') === {json.dumps(name)})")
        await self.wait(f"Boolean({selector})")
        await self.evaluate(f"""(() => {{
          const element = {selector};
          if (element.type === 'checkbox') {{
            if (element.checked !== {json.dumps(value)}) setTimeout(() => element.click(), 0);
          }} else {{
            Object.getOwnPropertyDescriptor(Object.getPrototypeOf(element), 'value').set.call(element, {json.dumps(value)});
            element.dispatchEvent(new Event(element.tagName === 'SELECT' ? 'change' : 'input', {{ bubbles: true }}));
          }}
        }})()""")

    async def pick_account(self, account_id, checked=True):
        await self.fill("Назва, номер, ID або username", str(account_id))
        token = json.dumps(f"#{account_id}")
        option = ("[...document.querySelectorAll('dialog[open] .account-option')]"
                  f".find(row => row.querySelector('span').textContent.split(' · ').includes({token}))")
        await self.wait(f"Boolean({option})")
        await self.evaluate(f"(() => {{const box = ({option}).querySelector('input'); "
                             f"if (box.checked !== {json.dumps(checked)}) box.click()}})()")
        await self.wait(f"({option})?.querySelector('input').checked === {json.dumps(checked)}")

    async def request(self, path, method="GET", timeout=20):
        return await self.evaluate(f"fetch({json.dumps('/api/' + path)}, {{method: {json.dumps(method)}}}).then(r => r.json())", timeout)

    async def capture(self, name):
        target = os.environ.get("MAILING_SCREENSHOTS")
        if target:
            await self.evaluate("new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(() => resolve(true))))")
            png = await self.call("Page.captureScreenshot", format="png")
            directory = Path(target)
            directory.mkdir(parents=True, exist_ok=True)
            (directory / f"{name}.png").write_bytes(base64.b64decode(png["data"]))


async def exercise(page, fixture, base_url, downloads, video):
    await page.call("Page.enable")
    await page.call("Emulation.setDeviceMetricsOverride", width=1536, height=1000, deviceScaleFactor=1, mobile=False)
    await page.call("Browser.setDownloadBehavior", behavior="allow", downloadPath=str(downloads))
    await page.call("Page.navigate", url=base_url + "/index.html")
    await page.click("Розсилки в чати")
    await page.contains("Збережені кампанії")
    # Чотири вкладки; блоки кампанії йдуть згори донизу, рідкісні параметри — у «Додаткових налаштуваннях».
    await page.wait("""(() => {
      const ids = ['mailing-step-accounts', 'mailing-sources', 'mailing-editor', 'mailing-schedule', 'mailing-control'];
      const tops = ids.map(id => document.getElementById(id)?.getBoundingClientRect().top);
      return tops.every((top, index) => Number.isFinite(top) && (!index || top > tops[index - 1]))
        && [...document.querySelectorAll('.mailing-tabs [role=tab]')].map(tab => tab.innerText.trim()).join('|')
            === 'Кампанія|Стан акаунтів|Поточна розсилка|Статистика'
        && !document.getElementById('mailing-advanced').open;
    })()""")
    await page.capture("01-workspace")
    await page.fill("Назва кампанії", "Браузерна кампанія")
    await page.click("Вибрати акаунти")
    await page.wait("document.querySelectorAll('dialog[open] .account-option').length === 25")
    await page.click("Вибрати всі")
    await page.contains("Вибрано 101")
    await page.pick_account(1, checked=False)
    await page.contains("Вибрано 100")
    await page.capture("02-account-picker")
    await page.click("Зберегти акаунти")
    await page.click("Групи за посиланням, імпорт і каталог")
    await page.click("З каталогу")
    await page.wait("Boolean(document.querySelector('#source-import'))")
    await page.evaluate("""(() => {
      const item = document.querySelector('#source-import');
      Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value').set.call(item, '@fixture_group\n-10021');
      item.dispatchEvent(new Event('input', { bubbles: true }));
    })()""".replace("'@fixture_group\n-10021'", "'@fixture_group\\n-10021'"))
    await page.wait("Boolean(document.querySelector('#source-import').form.querySelector('button[type=submit]:not(:disabled)'))")
    await page.evaluate("document.querySelector('#source-import').form.requestSubmit()")
    # Під час автозбереження вибір груп у каталозі тимчасово вимкнено.
    await page.wait("(state => state && !state.textContent.includes('Незбережені зміни'))(document.querySelector('.mailing-profile-state'))")
    await page.fill(f"Fixture {CHAT}", True)
    await page.wait("document.querySelector('#mailing-sources .mailing-count')?.textContent === '1'")
    await page.click(f"Права та правила Fixture {CHAT}")
    await page.fill("Правила конкретної групи", "Погоджено в синтетичній групі")
    await page.fill("Дозволити рекрутингові публікації у спільному каталозі", True)
    await page.fill("Підтверджую окреме погодження рекламних публікацій", True)
    await page.fill("Правила дозволяють фото", True)
    await page.click("Зберегти правила й погодження")
    await page.contains("Рекламні публікації погоджено")
    # Новий профіль за замовчуванням використовує бібліотеку; цей сценарій перевіряє шаблон і вакансію з каталогу.
    assert not await page.evaluate("document.body.innerText.includes('Перевірена вакансія')")
    await page.evaluate("document.querySelectorAll('input[name=mailing-material-mode]')[1].click()")
    await page.click("Вакансія, шаблон, фото та файли")
    for label in ("Перевірена вакансія", "Текстовий шаблон", "Збережене вкладення"):
        for _ in range(8):
            await page.click(f"Наступна сторінка — {label}")
    await page.fill("Збережене вкладення", video["id"])
    await page.wait("Boolean(document.querySelector('video[aria-label]'))")
    await page.contains("Driver · Switzerland")
    await page.fill("Перевірена вакансія", str(fixture.vacancy))
    await page.click("AI-підготовка тексту")
    await page.capture("07-ai-message")
    await page.click("Створити AI-чернетку")
    await page.contains("Чернетку створено.")
    await page.wait("[...document.querySelectorAll('textarea')].some(e => e.value.includes('Synthetic vacancy'))")
    await page.click("Мій текст / шаблон")
    await page.fill("Текстовий шаблон", str(fixture.template))
    await page.fill("Текст шаблону", "{title} — {country}")
    await page.click("Оновити спільний шаблон")
    await page.contains("Шаблон збережено.")
    image = downloads.parent / "fixture.png"
    image.write_bytes(png_fixture())
    file_input = await page.call("Runtime.evaluate",
                                 expression="document.querySelector('#mailing-editor input[type=file][accept*=\"video/mp4\"]')")
    await page.call("DOM.setFileInputFiles", objectId=file_input["result"]["objectId"], files=[str(image)])
    await page.click("Завантажити вкладення")
    await page.contains("Розмір вкладення")
    await page.click("Ланцюжок повідомлень (0)")
    await page.click("Додати повідомлення")
    await page.contains("Додаткових матеріалів 1")
    await page.evaluate("[...document.querySelectorAll('summary')].find(e=>e.textContent.includes('Матеріал 1')).parentElement.open=true")
    await page.fill("Група матеріалу", str(CHAT))
    await page.click("Копіювати")
    await page.contains("Додаткових матеріалів 2")
    await page.evaluate("document.querySelector('#mailing-editor').scrollIntoView()")
    await page.capture("03-message-editor")
    for remaining in (1, 0):
        await page.evaluate("""(() => {
          const card = [...document.querySelectorAll('summary')].find(e=>e.textContent.includes('Матеріал 1')).parentElement;
          [...card.querySelectorAll('button')].find(e=>e.textContent.trim()==='Видалити').click();
        })()""")
        if remaining:
            await page.contains(f"Додаткових матеріалів {remaining}")
        else:
            await page.wait("!document.body.innerText.includes('Додаткових матеріалів')")
    value = await page.evaluate("new Date(Date.now() + 3600000).toISOString().slice(0,16)")
    await page.fill("Коли почати розсилку?", value)
    await page.contains("Вкажіть ліміти груп і публікацій на акаунт")
    await page.fill("Скільки груп може обробити один акаунт?", "100")
    await page.fill("Скільки повідомлень може надіслати акаунт за день?", "100")
    await page.wait("!document.body.innerText.includes('Вкажіть ліміти груп і публікацій на акаунт')")
    await page.evaluate("document.querySelector('#mailing-schedule').scrollIntoView({block: 'start'})")
    await page.capture("04-schedule")
    await page.click("Попередній перегляд")
    await page.fill("Джерело попереднього перегляду", str(CHAT))
    await page.contains("Driver — Switzerland")
    await page.click("Нейродіалоги")
    await page.click("Текст")
    await page.fill("Текст стандартної відповіді", "Синтетична відповідь")
    await page.contains("Синтетична відповідь")
    await page.evaluate("document.querySelector('#mailing-dialogues').scrollIntoView({block: 'center'})")
    await page.capture("08-text-dialogues")
    await page.click("Режим AI-діалогів")
    await page.capture("09-ai-dialogues")
    await page.click("Власні пресети й інструкція")
    await page.click("Новий власний пресет")
    await page.fill("Назва власного пресету", "Офлайн-пресет")
    await page.fill("Власний промпт", "Стислий український вступ")
    await page.click("Створити AI-пресет")
    await page.contains("AI-пресет збережено.")
    await page.click("Архівувати AI-пресет")
    await page.contains("AI-пресет архівовано.")
    await page.click("Вимкнено")
    await page.click("Зберегти кампанію")
    await page.contains("Кампанію збережено.")
    await page.fill("Джерело попереднього перегляду", str(CHAT))
    await page.click("Переглянути матеріал і правила")
    await page.contains("Driver — Switzerland")
    await page.click("Усі кампанії: пошук, копія, архів")
    await page.fill("Пошук кампаній", "БРАУЗЕРНА")
    await page.contains("Вимкнено · Тестовий режим")
    await page.fill("Назва копії", "Копія кампанії")
    await page.click("Копіювати кампанію")
    await page.contains("Вимкнену тестову копію створено.")
    await page.click("Архівувати кампанію")
    await page.contains("Кампанію архівовано.")
    await page.wait("[...document.querySelectorAll('button')].some(e=>e.querySelector('strong')?.textContent==='Браузерна кампанія')")
    await page.evaluate("[...document.querySelectorAll('button')].find(e=>e.querySelector('strong')?.textContent==='Браузерна кампанія').click()")
    await page.fill("Кампанію увімкнено", True)
    # Зберегти вручну або дочекатися автозбереження — залежно від того, що станеться раніше.
    await page.evaluate("""(() => {
      const save = [...document.querySelectorAll('button')].find(e => e.innerText.trim() === 'Зберегти кампанію');
      if (save && !save.disabled) save.click();
    })()""")
    await page.wait("""fetch('/api/chat-mailings/profiles?q=Браузерна').then(r => r.json()).then(rows =>
      rows.some(row => row.name === 'Браузерна кампанія' && row.enabled)
        && !document.querySelector('.mailing-profile-state')?.textContent.includes('Незбережені зміни'))""")
    await page.click("Перевірити готовність")
    await page.contains("Умови виконано")
    await page.click("Запустити розсилку")
    await page.contains("Запуск додано до спільного календаря.")
    await page.click("Пауза кампанії")
    await page.contains("На паузі")
    await page.click("Продовжити кампанію")
    await page.contains("Виконується")
    runs = await page.request("chat-mailings/runs")
    await fixture.make_due(runs[0]["id"])
    await page.click("Стан акаунтів")
    await page.contains("Завершення обмеження")
    await page.wait("document.querySelectorAll('[data-account-row]').length > 0")
    await page.capture("10-accounts-state")
    await page.click("Увімкнути спільну автоматизацію")
    await page.click("Запустити координатор")
    await page.contains("Координатор працює")
    await page.click("Поточна розсилка")
    await page.contains("симуляцій 1")  # лічильник у заголовку акаунта в журналі
    await page.click("Розгорнути всі")
    await page.contains("Симуляцію виконано")
    async with asyncio.timeout(15):
        while (await page.request(f"chat-mailings/runs/{runs[0]['id']}"))["status"] != "completed":
            await asyncio.sleep(0.1)
    await page.wait("""document.querySelector('[data-run-fact="processed"] dd').textContent === '1 із 1'
        && document.querySelector('.mailing-run-progress strong').textContent === '100%'""")
    await page.capture("06-statistics")
    fixture.sender.assert_not_awaited()
    await page.click("Кампанія")
    await page.click("Перевірити готовність")
    await page.contains("Умови виконано")
    await page.click("Запустити розсилку")
    await page.click("Зупинити кампанію")
    await page.contains("Зупинено")
    await page.click("Історія розсилок")
    await page.fill("Пошук у завданнях", "браузерна")
    await page.click("Застосувати пошук і період")
    await page.contains("Симуляцію виконано")
    # Файл читається за посиланням самої кнопки: службові завантаження Chrome (CRX) у тій самій теці блокують звичайні.
    for ext in ("csv", "xlsx"):
        link = f"[...document.querySelectorAll('dialog[open] a')].find(e => e.innerText.trim() === 'Експорт {ext.upper()}')"
        await page.wait(f"Boolean({link})")
        disposition, content = await page.evaluate(f"""fetch({link}.href).then(async r => [r.headers.get('content-disposition') ?? '',
            btoa(String.fromCharCode(...new Uint8Array(await r.arrayBuffer())))])""")
        assert f"chat-mailings.{ext}" in disposition, disposition
        (downloads / f"chat-mailings.{ext}").write_bytes(base64.b64decode(content))
    assert "simulated" in (downloads / "chat-mailings.csv").read_text(encoding="utf-8-sig")
    with ZipFile(io.BytesIO((downloads / "chat-mailings.xlsx").read_bytes())) as sheet:
        assert b"simulated" in sheet.read("xl/worksheets/sheet1.xml")
    await page.click("Закрити історію розсилок")
    await page.click("Кампанія")
    await page.fill("Тестовий режим без надсилання", False)
    await page.click("Зберегти кампанію")
    await page.contains("Кампанію збережено.")
    fixture.sender.side_effect = [
        FloodWaitError(request=None, capture=60), SlowModeWaitError(request=None, capture=60),
        TimeoutError("Synthetic Telegram outcome"),
    ]
    await page.click("Перевірити готовність")
    await page.contains("Умови виконано")
    await page.fill("Підтверджую цей матеріал, групи й час публікації", True)
    await page.fill("Підтверджую, що вибрані акаунти належать справжнім рекрутерам", True)
    await page.click("Запустити розсилку")
    await page.contains("Запуск додано до спільного календаря.")
    runs = await page.request("chat-mailings/runs")
    await fixture.make_due(runs[0]["id"])
    from unittest.mock import AsyncMock, patch
    recovered = fixture.enterContext(patch("coordinator_service.check_telegram_account",
                                           new_callable=AsyncMock, return_value={"connected": True}))
    limits = (("Telegram FloodWait", "account"), ("Повільний режим Telegram (Slow Mode)", "chat_operation"))
    for attempt, (label, scope) in enumerate(limits, 1):
        await page.contains(label)
        assert not (await page.request("coordinator/status"))["paused"]
        assert fixture.sender.await_count == attempt
        now = fixture.aware_now().replace(tzinfo=None) - timedelta(seconds=1)
        async with fixture.sessions() as db:
            restriction = await db.scalar(select(CoordinatorRestriction).where(CoordinatorRestriction.scope == scope))
            assert restriction is not None and restriction.retry_at > now
            task = await db.get(CoordinatorTask, restriction.task_id)
            assert task.status == "pending" and task.available_at > now
            restriction.retry_at = now
            task.available_at = now
            await db.commit()
    await page.click("Розгорнути всі")
    await page.contains("Потребує звірки")
    recovered.assert_awaited_once()
    await page.contains("Вичерпано час очікування")
    # Ручне введення ID доступне лише після автоматичної звірки, яка не дала достовірного результату.
    await page.contains("Спершу виконайте автоматичну звірку з історією групи")
    history = fixture.enterContext(patch("mailing_api.find_own_publications", AsyncMock(return_value=[])))
    await page.click("Звірити з історією груп (1)")
    await page.contains("Звірку завершено: знайдено й підтверджено — 0, не знайдено — 1")
    assert history.await_count == 1
    await page.contains("Автозвірка: у історії групи повідомлення не знайдено")
    await page.fill("ID знайденого повідомлення", "42")
    await page.click("Підтвердити публікацію")
    await page.contains("Результат звірки збережено.")
    assert fixture.sender.await_count == 3
    assert len({call.args[0] for call in fixture.sender.await_args_list}) == 1
    await page.click("Кампанія")
    await page.click("Перевірити готовність")
    await page.contains("Вакансія вже запланована або опублікована в цій групі")
    await page.click("Поточна розсилка")
    await page.click("Аварійна зупинка")
    await page.contains("Діє аварійна зупинка")
    await page.click("Кампанія")
    await page.click("Чорний список груп")
    await page.fill("Групи для виключення", str(CHAT))
    await page.click("До чорного списку")
    await page.contains("Знайдено груп у каталозі: 1")
    await page.evaluate("document.querySelector('#mailing-blacklist').scrollIntoView({block: 'start'})")
    await page.capture("05-excluded-groups")
    await page.click("Вилучити")
    await page.contains("Групу вилучено.")
    await page.call("Page.reload")
    await page.click("Розсилки в чати")
    await page.contains("Браузерна кампанія")
    await page.call("Emulation.setDeviceMetricsOverride", width=390, height=844, deviceScaleFactor=1, mobile=True)
    await page.wait("""(() => {
      const groups = document.querySelector('#mailing-sources').getBoundingClientRect();
      const editor = document.querySelector('#mailing-editor').getBoundingClientRect();
      return Math.abs(groups.left - editor.left) < 2 && editor.top > groups.top
        && document.documentElement.scrollWidth <= innerWidth + 1;
    })()""")
    await page.call("Emulation.setDeviceMetricsOverride", width=1536, height=1000, deviceScaleFactor=1, mobile=False)
    print("Chrome: profiles, 100 accounts, access, 200+ records, media, simulation, controls, FloodWait/Slow Mode, review, reports, deduplication, reload.", flush=True)


async def check_sections(page, url, *, buttons=False):
    await page.call("Page.navigate", url=url)
    sections = ("Головна", "Аналітика", "Акаунти", "Канали та чати", "AI-коментування",
                "Парсер", "Розсилки в чати", "Вакансії", "Кандидати", "Менеджер завдань",
                "AI-помічник", "Моніторинг активності", "AI-спілкування в чатах", "AI-діалоги",
                "Особисті розсилки", "Масові реакції", "Масові перегляди", "Налаштування")
    for title in sections:
        await page.click(title)
        heading = "Парсер груп" if title == "Парсер" else title
        await page.wait(f"[...document.querySelectorAll('h1,h2')].some(e => e.textContent.trim() === {json.dumps(heading)})")
        if buttons:
            assert await page.evaluate("!document.querySelector('button:not(.action-button)')"), title
        assert await page.evaluate(r"""(() => {
          const texts = [...document.querySelectorAll('main input[placeholder], main [title], main [aria-label]')]
            .flatMap(e => ['placeholder', 'title', 'aria-label'].map(attr => e.getAttribute(attr) || ''));
          texts.push(document.body.innerText);
          return texts.every(t => !/\b(?:CONTROL CENTER|Local Workspace|This module will|Add account|Refresh|No accounts yet|Generate AI Comment|Save Coordinator Settings|By quantity|Working hours|API DISCONNECTED)\b/.test(t));
        })()""")
    print(f"Chrome: {len(sections)} sections at {url}", flush=True)


async def exercise_action_feedback(page, base, fixture):
    from group_discovery_models import DiscoveredGroup
    from group_discovery_service import now
    from models import TelegramAccount

    async with fixture.sessions() as db:
        db.add(TelegramAccount(id=9000, name="Тест авторизації", phone="00009000", status="not_connected"))
        db.add(DiscoveredGroup(id=-9000, title="Тестова група", search_title="тестова група",
                               username="fixture_feedback_group", kind="supergroup", status="open",
                               metadata_json={"id": -9000, "title": "Тестова група", "public_access": True},
                               first_seen_at=now().isoformat(),
                               checked_at=now().isoformat()))
        await db.commit()
    await page.call("Emulation.setDeviceMetricsOverride", width=1440, height=900, deviceScaleFactor=1, mobile=False)
    await check_sections(page, base + "/index.html", buttons=True)
    await page.call("Page.enable")  # «Оновити статуси» просить підтвердження перевірки через @SpamBot.
    await page.click("Головна")
    await page.contains("Оновити статуси")
    await page.evaluate("""(() => {
        const fetch = window.fetch.bind(window);
        window.actionTest = {calls: 0};
        window.fetch = (input, options) => {
            const test = window.actionTest;
            const path = new URL(input, location.href).pathname;
            if (!test.match || path !== test.match || (options?.method ?? 'GET') !== test.method)
                return fetch(input, options);
            test.calls++;
            return new Promise(resolve => {
                test.release = () => {
                    test.match = null;
                    if (test.reply) resolve(new Response(JSON.stringify(test.reply),
                        {headers: {'Content-Type': 'application/json'}}));
                    else if (test.fail) resolve(new Response(JSON.stringify({detail: 'Акаунт тимчасово недоступний.'}),
                        {status: 409, headers: {'Content-Type': 'application/json'}}));
                    else resolve(fetch(input, options));
                };
            });
        };
    })()""")

    async def expect_pending(title, path, method, label, *, fail, reply=None):
        setup = {"match": path, "method": method, "calls": 0, "fail": fail, "release": None, "reply": reply}
        await page.evaluate("Object.assign(window.actionTest, " + json.dumps(setup) + ")")
        await page.wait(f"Boolean([...document.querySelectorAll('button')].find(e=>e.innerText.trim()==={json.dumps(title)} && !e.disabled))")
        await page.evaluate(f"void (window.actionTarget=[...document.querySelectorAll('button')].find(e=>e.innerText.trim()==={json.dumps(title)} && !e.disabled))")
        point = await page.evaluate("""(() => {
            actionTarget.scrollIntoView({block:'center'});
            const rect=actionTarget.getBoundingClientRect();
            return {x:rect.x+rect.width/2,y:rect.y+rect.height/2};
        })()""")
        for event in ("mousePressed", "mouseReleased"):
            await page.call("Input.dispatchMouseEvent", type=event, button="left", clickCount=1, **point)
        await page.wait(f"""actionTarget.dataset.actionState === 'pending' && actionTarget.disabled &&
                       actionTarget.innerText.trim() === {json.dumps(label)} &&
                       getComputedStyle(actionTarget.querySelector('.action-button-spinner')).animationName !== 'none'""")
        await page.evaluate("actionTarget.click()")
        assert await page.evaluate("actionTest.calls === 1")
        await page.evaluate("actionTest.release()")

    # «Оновити статуси» запускає перевірку через @SpamBot; відповідь сервера підмінена, Telegram не викликається.
    await expect_pending("Оновити статуси", "/api/account-status/check", "POST", "Оновлення…", fail=False, reply={
        "id": "x", "status": "finished", "total": 0, "done": 0, "current": None, "results": {}, "summary": {},
        "started_at": None, "finished_at": None})
    await page.wait("actionTarget.dataset.actionState === 'success' && actionTarget.innerText.trim() === 'Оновлено ✓'")
    await page.wait("!actionTarget.dataset.actionState && actionTarget.innerText.trim() === 'Оновити статуси'")
    await page.click("Аналітика")
    csv_button = "Експортувати CSV"
    csv_path = "/api/analytics/reports"
    await page.evaluate("""(() => {
        window.csvDownloads = 0;
        const click = HTMLAnchorElement.prototype.click;
        HTMLAnchorElement.prototype.click = function () {
            if (this.download.endsWith('-report.csv')) window.csvDownloads++;
            return click.call(this);
        };
    })()""")
    await expect_pending(csv_button, csv_path, "GET", "Експорт…", fail=False)
    await page.wait("actionTarget.dataset.actionState === 'success' && actionTarget.innerText.trim() === 'Експортовано ✓' && csvDownloads === 1")
    await page.wait("!actionTarget.dataset.actionState")
    await expect_pending(csv_button, csv_path, "GET", "Експорт…", fail=True)
    await page.wait("actionTarget.dataset.actionState === 'error' && actionTarget.innerText.includes('Не вдалося експортувати звіт.') && csvDownloads === 1")
    await page.wait("!actionTarget.dataset.actionState")
    await page.call("Network.enable")
    try:
        await page.call("Network.emulateNetworkConditions", offline=True, latency=0,
                        downloadThroughput=0, uploadThroughput=0)
        await expect_pending(csv_button, csv_path, "GET", "Експорт…", fail=False)
        await page.wait("actionTarget.dataset.actionState === 'error' && actionTarget.innerText.includes('Не вдалося з’єднатися') && csvDownloads === 1")
    finally:
        await page.call("Network.emulateNetworkConditions", offline=False, latency=0,
                        downloadThroughput=-1, uploadThroughput=-1)
    await page.wait("!actionTarget.dataset.actionState && actionTarget.innerText.trim() === 'Експортувати CSV'")
    await expect_pending(csv_button, csv_path, "GET", "Експорт…", fail=False)
    await page.wait("actionTarget.dataset.actionState === 'success' && csvDownloads === 2")
    print("Chrome: CSV download, HTTP error, offline error, blocked repeat clicks and successful retry.", flush=True)
    await page.call("Emulation.setDeviceMetricsOverride", width=390, height=844, deviceScaleFactor=1, mobile=True)
    await page.click("Відкрити меню")
    await page.click("Закрити меню")
    await page.wait("document.querySelector('aside').classList.contains('-translate-x-full')")
    await page.call("Emulation.setDeviceMetricsOverride", width=1440, height=900, deviceScaleFactor=1, mobile=False)
    await page.click("Акаунти")
    await page.click("Додати акаунт")
    await page.fill("Назва акаунта", "Тест кнопки")
    await page.fill("Номер телефону", "+49000000001")
    await expect_pending("Зберегти акаунт", "/api/accounts", "POST", "Збереження…", fail=True)
    await page.wait("actionTarget.dataset.actionState === 'error' && actionTarget.innerText.includes('Акаунт тимчасово недоступний.')")
    await page.wait("!actionTarget.dataset.actionState && actionTarget.innerText.trim() === 'Зберегти акаунт'")
    # Повідомлення, яке зникло з кнопки, залишається в історії сповіщень.
    await page.wait("Boolean(document.querySelector('.ui-bell-badge'))")
    await page.evaluate("document.querySelector('.ui-bell-button').click()")
    await page.wait("[...document.querySelectorAll('.ui-bell-panel li')].some(item => item.dataset.type === 'error' && item.innerText.includes('Акаунт тимчасово недоступний.') && item.innerText.includes('Зберегти акаунт'))")
    await page.wait("!document.querySelector('.ui-bell-badge')")
    await page.evaluate("document.querySelector('.ui-bell-button').click()")
    await page.wait("!document.querySelector('.ui-bell-panel')")
    await page.click("Скасувати")
    await page.evaluate("""Object.assign(actionTest, {match:'/api/accounts/9000/connect',method:'POST',
        fail:false, release:null, reply:{status:'code_sent'}})""")
    await page.click("Підключити")
    await page.wait("Boolean(actionTest.release)")
    await page.evaluate("actionTest.release(); actionTest.reply=null")
    await page.contains("Авторизація в Telegram")
    await page.fill("Код входу", "12345")
    await page.wait("Boolean(document.querySelector('input[autocomplete=one-time-code]').closest('form').querySelector('.action-button'))")
    await page.evaluate("document.querySelector('input[autocomplete=one-time-code]').closest('form').parentElement.querySelector('button').click()")
    await page.click("AI-коментування")
    await page.wait("[...document.querySelectorAll('label')].some(e=>e.textContent.includes('Імпортувати JSON'))")
    await page.evaluate("""(() => {
        const label = [...document.querySelectorAll('label')].find(e=>e.textContent.includes('Імпортувати JSON'));
        const input = label.querySelector('input[type=file]');
        const file = new File([JSON.stringify([{name:'UI fixture',settings:{}}])], 'preset.json', {type:'application/json'});
        const data = new DataTransfer(); data.items.add(file); input.files = data.files;
        input.dispatchEvent(new Event('change', {bubbles:true}));
    })()""")
    await page.contains("Попередній перегляд імпорту")
    await page.click("Підтвердити імпорт")
    await page.wait("!document.body.innerText.includes('Попередній перегляд імпорту')")
    if await page.evaluate("document.body.innerText.includes('Відкрити список пресетів')"):
        await page.click("Відкрити список пресетів")
    await page.click("Застосувати")
    await page.click("ОК")
    print("Chrome: account registration, authorization and preset dialogs.", flush=True)
    await page.click("Розсилки в чати")
    await page.click("Поточна розсилка")
    await page.click("Історія розсилок")
    await page.wait("Boolean(document.querySelector('dialog[open] .action-button'))")
    await page.click("Закрити історію розсилок")
    await page.click("Парсер")
    await parser_tab(page, "Каталог груп")
    journal = ("[...document.querySelectorAll('summary')].find(e=>"
               "e.innerText.trim()==='Журнал знайдених спільнот і експорт')")
    await page.wait(f"Boolean({journal})")
    await page.wait("""(() => {
        const select = [...document.querySelectorAll('label')]
            .find(label => label.textContent.startsWith('Показати'))?.querySelector('select');
        if (!select) return false;
        select.closest('details').open = true;
        if (select.value !== 'all') {
            select.value = 'all';
            select.dispatchEvent(new Event('change', {bubbles:true}));
        }
        return true;
    })()""")
    await page.contains("Тестова група")
    await page.click("Деталі")
    await page.wait("Boolean(document.querySelector('dialog[open] .action-button'))")
    await page.click("Закрити")
    await page.click("Менеджер завдань")
    assert await page.evaluate("""fetch('/api/coordinator/automation', {
        method:'PUT',headers:{'Content-Type':'application/json'},body:JSON.stringify({enabled:true})}).then(r=>r.ok)""")
    await expect_pending("Запустити", "/api/coordinator/start", "POST", "Запуск…", fail=False)
    await page.wait("actionTarget.dataset.actionState === 'success' && actionTarget.innerText.trim() === 'Запущено ✓'")
    assert (await page.request("coordinator/status"))["running"]
    await expect_pending("Зупинити", "/api/coordinator/stop", "POST", "Зупинення…", fail=False)
    await page.wait("actionTarget.dataset.actionState === 'success' && actionTarget.innerText.trim() === 'Зупинено ✓'")
    assert not (await page.request("coordinator/status"))["running"]
    print("Chrome: physical click, pending spinner, duplicate guard, server success, localized modal error and reset.", flush=True)


async def check_locale(page, url):
    await page.call("Emulation.setDeviceMetricsOverride", width=1440, height=900, deviceScaleFactor=1, mobile=False)
    await check_sections(page, url)
    assert await page.evaluate("document.documentElement.lang === 'uk'")
    await page.click("Акаунти")
    await page.click("Додати акаунт")
    await page.contains("Додати акаунт Telegram")
    await page.fill("Назва акаунта", "Зразок")
    await page.click("Скасувати")
    await page.click("AI-коментування")
    await page.contains("AI-коментування")
    assert await page.evaluate("""[...document.querySelectorAll('aside button')].every(e => e.scrollWidth <= e.clientWidth + 1)""")
    await page.call("Emulation.setDeviceMetricsOverride", width=390, height=844, deviceScaleFactor=1, mobile=True)
    await page.call("Page.reload")
    await page.click("Відкрити меню")
    await page.click("AI-спілкування в чатах")
    await page.contains("Недоступно · ще не реалізовано")
    assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
    await page.click("Відкрити меню")
    assert await page.evaluate("""[...document.querySelectorAll('aside button')].every(e => e.scrollWidth <= e.clientWidth + 1)""")
    print(f"Chrome: Ukrainian interface at 1440 and 390 pixels at {url}", flush=True)


async def parser_tab(page, name):
    selector = f"[...document.querySelectorAll('.group-search-tabs [role=tab]')].find(e => e.textContent === {json.dumps(name)})"
    await page.wait(f"Boolean({selector})")
    await page.evaluate(f"void setTimeout(() => ({selector}).click(), 0)")
    await page.wait(f"({selector}).getAttribute('aria-selected') === 'true' && "
                    f"!document.querySelector('[role=tabpanel][aria-label={json.dumps(name)}]').hidden")


async def parser_accounts(page):
    await parser_tab(page, "Джерела")
    await page.evaluate("[...document.querySelectorAll('#parser-source-native summary')]"
                        ".find(e => e.textContent.startsWith('Акаунти, навантаження')).parentElement.open = true")


async def exercise_group_search(page, base):
    await page.call("Page.enable")
    await page.call("Emulation.setDeviceMetricsOverride", width=1500, height=1320, deviceScaleFactor=1, mobile=False)
    await page.call("Page.navigate", url=base + "/index.html")
    await page.click("Парсер")
    await page.contains("Парсер груп")
    await parser_accounts(page)
    await page.click("Вибрати акаунти")
    await page.pick_account(2)
    await page.click("Зберегти")
    await page.wait("fetch('/api/group-search/web/settings').then(r=>r.json()).then(x=>x.options.native_accounts.includes(2))")
    # The parser account table lists only the chosen accounts until «Усі акаунти» is pressed.
    card = "[...document.querySelectorAll('section')].find(s => s.querySelector('h2')?.textContent === 'Акаунти парсера')"
    rows = f"[...({card}).querySelectorAll('tbody tr')].map(r => r.cells[0].textContent)"
    chosen = "fetch('/api/group-search/web/settings').then(r=>r.json()).then(x=>x.options.native_accounts)"
    connected = "fetch('/api/accounts').then(r=>r.json()).then(x=>x.filter(a=>a.status==='connected').length)"
    await page.wait(f"{chosen}.then(ids => {rows}.length === Math.min(ids.length, 25) && ids.length > 0)")
    await page.click("Усі акаунти")
    await page.wait(f"{connected}.then(n => {rows}.length === Math.min(n, 25))")
    assert await page.evaluate(f"[...({card}).querySelectorAll('button')].find(b => b.textContent === 'Усі акаунти').getAttribute('aria-pressed') === 'true'")
    await page.click("Вибрані акаунти")
    await page.wait(f"{chosen}.then(ids => {rows}.length === Math.min(ids.length, 25))")
    # Block 06 has its own verification accounts and a maximum of simultaneously active accounts.
    settings = "fetch('/api/group-search/web/settings').then(r=>r.json()).then(x=>x.options)"
    await parser_tab(page, "Перевірка")
    await page.click("Вибрати акаунти для перевірки")
    await page.pick_account(2)
    await page.click("Зберегти")
    await page.wait(f"{settings}.then(x => x.verification_accounts.includes(2))")
    await page.fill("Максимальна кількість одночасно активних акаунтів", "1")
    await page.click("Зберегти максимум")
    await page.wait(f"{settings}.then(x => x.verification_concurrency === 1)")
    await page.contains("Черга не змінилася")
    verifying = PARSER_CARD.format("Акаунти перевірки")
    await page.wait(f"{settings}.then(x => [...({verifying}).querySelectorAll('tbody tr')].length "
                    "=== Math.min(x.verification_accounts.length, 25))")
    await parser_tab(page, "Пресети")
    await page.fill("Один запит на рядок", "Вакансії\nРобота")
    await parser_tab(page, "Джерела")
    if not (await page.request("coordinator/status"))["running"]:
        await page.click("Увімкнути координатор")
    await page.click("Почати пошук")
    await page.wait("document.querySelector('progress')?.value === 2")
    await parser_tab(page, "Каталог груп")
    await page.contains("Відкрита синтетична група")
    assert not await page.evaluate("document.body.innerText.includes('Закрита синтетична група')")
    await page.fill("Показати", "all")
    await page.contains("Закрита синтетична група")
    await page.fill("Показати", "open")
    await page.wait("!document.body.innerText.includes('Закрита синтетична група')")
    await page.capture("group-discovery")
    await page.click("Деталі")
    await page.contains("Загальні права учасників")
    await page.contains("Пишуть лише адміністратори")
    await page.click("Закрити")
    await parser_tab(page, "Журнал")
    await page.click("Історія запусків")
    await page.wait("Boolean([...document.querySelectorAll('.group-search summary')].find(el => el.textContent.startsWith('№')))")
    await page.evaluate("[...document.querySelectorAll('.group-search summary')].find(el => el.textContent.startsWith('№')).click()")
    await page.contains("Результатів на запит: 20")
    await page.call("Emulation.setDeviceMetricsOverride", width=390, height=844, deviceScaleFactor=1, mobile=True)
    await page.wait("document.documentElement.scrollWidth <= innerWidth + 1")
    await page.call("Emulation.setDeviceMetricsOverride", width=1500, height=1100, deviceScaleFactor=1, mobile=False)


PARSER_CARD = "[...document.querySelectorAll('section')].find(s => s.querySelector('h2')?.textContent === '{}')"


async def parser_control(page, label):
    card = PARSER_CARD.format("Керування пошуком")
    button = f"[...({card}).querySelectorAll('button')].find(b => b.textContent === {json.dumps(label)} && !b.disabled)"
    await page.wait(f"Boolean({button})")
    await page.evaluate(f"void setTimeout(() => ({button}).click(), 0)")


async def parser_feedback(page, text):
    card = PARSER_CARD.format("Керування пошуком")
    await page.wait(f"[...({card}).querySelectorAll('[role=status],[role=alert]')].some(e => e.textContent.includes({json.dumps(text)}))")


async def parser_runs(page, preset):
    return await page.request(f"group-search/runs?preset_id={preset}&limit=50")


async def exercise_parser_picker(page, base):
    """Вікно вибору акаунтів перевірки: відкриття, вибір, скасування, збереження, стан вкладок і розміри екрана."""
    errors = "window.smokeErrors"
    watch = """window.smokeErrors = []; window.parserWrites = [];
        window.addEventListener('error', e => window.smokeErrors.push(e.error?.stack ?? e.message));
        window.addEventListener('unhandledrejection', e => window.smokeErrors.push(String(e.reason)));
        const plain = window.fetch;
        window.fetch = (input, init) => {
            const method = init?.method ?? 'GET';
            if (method !== 'GET') window.parserWrites.push(method + ' ' + new URL(input instanceof Request ? input.url : input, location.href).pathname);
            return plain(input, init);
        };"""
    opened = "Boolean(document.querySelector('dialog[open]'))"
    picked = "[...document.querySelectorAll('dialog[open] .account-option input')].filter(e => e.checked).length"
    total = "document.querySelectorAll('dialog[open] .account-option').length"
    saved = "fetch('/api/group-search/web/settings').then(r=>r.json()).then(x=>x.options.verification_accounts)"
    name = "Назва, номер, ID або username"
    await page.call("Page.enable")
    await page.call("Page.addScriptToEvaluateOnNewDocument", source=watch)
    await page.call("Emulation.setDeviceMetricsOverride", width=1366, height=768, deviceScaleFactor=1, mobile=False)
    await page.call("Page.navigate", url=base + "/index.html")
    await page.click("Парсер")
    await parser_tab(page, "Перевірка")

    async def open_picker():
        # Справжній клік мишею: перевіряє, що кнопку нічого не перекриває.
        point = await page.wait("""(() => {
            const button = [...document.querySelectorAll('button')].find(e => e.innerText.trim() === 'Вибрати акаунти для перевірки' && !e.disabled);
            if (!button) return null;
            button.scrollIntoView({block: 'center'});
            const rect = button.getBoundingClientRect();
            return rect.width ? {x: rect.x + rect.width / 2, y: rect.y + rect.height / 2} : null;
        })()""")
        for event in ("mousePressed", "mouseReleased"):
            await page.call("Input.dispatchMouseEvent", type=event, button="left", clickCount=1, **point)
        await page.wait(opened)
        await page.wait(f"{total} > 2")

    async def visible_buttons():
        # Усі головні дії вікна видимі без прокручування.
        assert await page.evaluate("""['Закрити', 'Вибрати всі', 'Вибрати доступні', 'Зняти вибір', 'Скасувати', 'Зберегти'].every(name => {
            const button = [...document.querySelectorAll('dialog[open] button')].find(e => e.innerText.trim() === name);
            const rect = button?.getBoundingClientRect();
            return rect && rect.top >= 0 && rect.bottom <= innerHeight && rect.left >= 0 && rect.right <= innerWidth;
        })""")

    await open_picker()
    assert await page.evaluate("document.querySelector('dialog[open] h2').textContent === 'Акаунти для перевірки груп'")
    await visible_buttons()
    await page.capture("parser-picker-1366")
    await page.click("Зняти вибір")
    await page.wait(f"{picked} === 0")
    await page.click("Вибрати всі")
    await page.wait(f"{picked} === {total}")
    await page.click("Вибрати доступні")
    await page.click("Зняти вибір")
    await page.wait(f"{picked} === 0")
    for identity in (2, 3):
        await page.pick_account(identity)
    await page.pick_account(3, False)
    await page.pick_account(3)
    await page.fill(name, "немає такого акаунта")
    await page.wait(f"{total} === 0")
    await page.fill(name, "")
    await page.click("Зберегти")
    await page.wait(f"!{opened}")
    await page.wait(f"{saved}.then(ids => JSON.stringify(ids) === '[2,3]')")
    # Скасування нічого не застосовує.
    await open_picker()
    await page.wait(f"{picked} === 2")
    await page.click("Зняти вибір")
    await page.click("Скасувати")
    await page.wait(f"!{opened}")
    assert await page.evaluate(saved) == [2, 3]
    # Вибір і вкладка переживають інший розділ та перезавантаження.
    await page.click("Повідомлення")
    await page.wait("!document.querySelector('.group-search')")
    await page.click("Парсер")
    await page.wait("document.querySelector('.group-search-tabs [aria-selected=true]')?.textContent === 'Перевірка'")
    await open_picker()
    await page.wait(f"{picked} === 2")
    await page.click("Закрити")
    writes = await page.evaluate("window.parserWrites.filter(item => item.includes('/group-search/'))")
    assert writes == ["PUT /api/group-search/web/settings"], writes
    assert await page.evaluate(errors) == [], await page.evaluate(errors)
    await page.call("Page.reload")
    await page.wait("document.querySelector('.group-search-tabs [aria-selected=true]')?.textContent === 'Перевірка'")
    # Вікно відкривається незалежно від стану перевірки.
    await page.evaluate("""fetch('/api/coordinator/automation', {method:'PUT',
        headers:{'Content-Type':'application/json'},body:'{"enabled":true}'}).then(r=>r.ok)""")
    for action in ("start", "pause", "resume", "stop"):
        assert await page.evaluate(f"fetch('/api/group-search/web/verification/{action}', {{method:'POST', "
                                   "headers:{'Content-Type':'application/json'}, body:'{}'}).then(r=>r.ok)"), action
        await open_picker()
        await page.wait(f"{picked} === 2")
        await page.click("Скасувати")
        await page.wait(f"!{opened}")
    # Вимикач джерела переживає перехід між вкладками; новий пресет застосовується на «Огляді».
    preset = await save_parser_preset(page, "Перевірка вигляду", "альфа клуб")
    await parser_tab(page, "Огляд")
    toggle = "document.querySelector('.group-search-toggle input')"
    await page.wait(f"({toggle})?.checked && !({toggle}).disabled")
    await page.evaluate(f"({toggle}).click()")
    await page.wait(f"!({toggle}).checked")
    await page.call("Page.reload")
    await page.wait(f"({toggle})?.disabled === false && !({toggle})?.checked")
    await page.evaluate(f"({toggle}).click()")
    assert (await page.request("group-search/web/settings"))["options"]["preset_id"] == preset
    for width, height in ((1366, 768), (1920, 1080)):
        await page.call("Emulation.setDeviceMetricsOverride", width=width, height=height, deviceScaleFactor=1, mobile=False)
        for index, label in enumerate(("Огляд", "Пресети", "Джерела", "Перевірка", "Каталог груп", "Журнал"), 1):
            await parser_tab(page, label)
            await asyncio.sleep(.6)
            assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth"), (width, label)
            # Видимі вимкнені кнопки пояснюють причину; підписи кнопок не обрізані.
            bad = await page.evaluate("""[...document.querySelectorAll('[role=tabpanel]:not([hidden]) button')].filter(e =>
                e.getClientRects().length && (e.scrollWidth > e.clientWidth + 1
                || e.disabled && !(e.title || e.getAttribute('aria-describedby') || e.closest('[title]')))).map(e => e.innerText)""")
            print(width, label, "buttons:", bad, flush=True)
            await page.evaluate("scrollTo(0, 0)")
            await page.capture(f"parser-{width}-{index}")
        await parser_tab(page, "Перевірка")
        await open_picker()
        await visible_buttons()
        await page.capture(f"parser-picker-{width}")
        await page.click("Скасувати")
        await page.wait(f"!{opened}")
    # Прокручування не скидається під час автооновлення даних.
    await parser_tab(page, "Джерела")
    await page.evaluate("scrollTo(0, 400)")
    before = await page.evaluate("scrollY")
    await asyncio.sleep(6)
    assert before and await page.evaluate("scrollY") == before
    assert await page.evaluate(errors) == [], await page.evaluate(errors)
    print("Chrome parser picker: open, search, all/available/clear, cancel, save, module change, reload, states, two screens.", flush=True)


async def save_parser_preset(page, name, queries):
    await parser_tab(page, "Пресети")
    await page.fill("Редагувати пресет", "0")
    await page.fill("Один запит на рядок", queries)
    await page.fill("Назва пресету", name)
    await page.click("Зберегти пресет")
    await page.contains("Пресет збережено.")
    await page.click("Застосувати пресет")
    await page.contains("Пресет застосовано.")
    settings = await page.request("group-search/web/settings")
    assert settings["options"]["preset_name"] == name, settings["options"]["preset_name"]
    return settings["options"]["preset_id"]


async def exercise_parser_cycle(page, base, gate):
    """Preset → accounts → launch → queue → results → pause/resume → stop → relaunch → new preset."""
    rows = f"[...({PARSER_CARD.format('Акаунти парсера')})?.querySelectorAll('tbody tr') ?? []].length"
    await page.call("Page.enable")
    await page.call("Emulation.setDeviceMetricsOverride", width=1500, height=1300, deviceScaleFactor=1, mobile=False)
    await page.call("Page.navigate", url=base + "/index.html")
    await page.click("Парсер")
    await page.contains("Парсер груп")
    await parser_tab(page, "Пресети")
    first = await save_parser_preset(page, "Перший цикл", "альфа клуб\nбета клуб")
    # The chosen preset survives a visit to another section of GramGPT.
    edited = ("[...document.querySelectorAll('label')].find(e => e.textContent.trim().startsWith('Редагувати пресет'))"
              "?.querySelector('select')?.value")
    assert await page.evaluate(edited) == str(first)
    await page.click("Повідомлення")
    await page.wait("!document.body.innerText.includes('Парсер груп')")
    await page.click("Парсер")
    await page.contains("Парсер груп")
    await page.wait(f"{edited} === {json.dumps(str(first))}")
    await parser_accounts(page)
    await page.click("Вибрати акаунти")
    await page.pick_account(2)
    await page.pick_account(3)
    await page.click("Зберегти")
    await page.wait(f"{rows} === 2")
    if not (await page.request("coordinator/status"))["running"]:
        await page.click("Увімкнути координатор")
    await page.wait("fetch('/api/coordinator/status').then(r=>r.json()).then(x=>x.running && x.automation.enabled)")

    # Launch: the queue is split between the two chosen accounts only; Telegram answers wait on the gate.
    gate.clear()
    await parser_control(page, "Запустити пошук Telegram")
    await parser_feedback(page, "Пошук запущено: запуск №")
    runs = await parser_runs(page, first)
    assert {run["account_id"] for run in runs} <= {2, 3} and runs, runs
    # A repeated launch request returns the active run instead of creating another.
    again = await page.evaluate(f"fetch('/api/group-search/presets/{first}/run?coordinated=true&continuous=true',{{method:'POST'}}).then(r=>r.json())")
    assert again["id"] in {run["id"] for run in runs}, again
    assert len(await parser_runs(page, first)) == len(runs)

    await page.wait(f"fetch('/api/group-search/runs?preset_id={first}&active_only=true').then(r=>r.json()).then(x=>x.some(r=>r.counters.dispatched_at))")
    await parser_control(page, "Пауза")
    await parser_feedback(page, "Пошук призупинено.")
    await page.wait(f"fetch('/api/group-search/runs?preset_id={first}&active_only=true').then(r=>r.json()).then(x=>x.every(r=>r.status==='paused'))")
    gate.set()
    await parser_control(page, "Відновити")
    await parser_feedback(page, "Пошук відновлено.")
    summary = f"fetch('/api/group-search/presets/{first}/search-summary').then(r=>r.json())"
    await page.wait(f"{summary}.then(x => x.completed === 2 && x.total === 2 && x.waiting_reason === 'no_new_queries')")
    await page.wait("/^Очікує (нових фраз|наступного циклу)$/.test(document.querySelector('#parser-source-native .group-search-pill').textContent)")
    await page.wait("/Очікує (нових фраз|наступного циклу) · 2\\/2/.test(document.body.innerText)")
    stats = await page.request(f"group-search/presets/{first}/search-summary")
    assert stats["history_queries"] == 2 and stats["new_groups"] >= 1, stats

    await parser_control(page, "Зупинити")
    await parser_feedback(page, "Пошук зупинено.")
    await page.wait(f"fetch('/api/group-search/runs?preset_id={first}&active_only=true').then(r=>r.json()).then(x=>!x.length)")
    # The exhausted preset explains why nothing starts instead of silently resetting the button.
    await parser_control(page, "Запустити пошук Telegram")
    await parser_feedback(page, "Пошук не запущено: для активного пресету не залишилося нових пошукових фраз")
    count = len(await parser_runs(page, first))

    # A new preset starts after the finished cycle without clearing anything and keeps the chosen accounts.
    second = await save_parser_preset(page, "Другий цикл", "гамма клуб\nдельта клуб")
    assert (await page.request("group-search/web/settings"))["options"]["native_accounts"] == [2, 3]
    await parser_tab(page, "Джерела")
    await page.wait(f"{rows} === 2")
    await parser_control(page, "Запустити пошук Telegram")
    await parser_feedback(page, "Пошук запущено: запуск №")
    await page.wait(f"fetch('/api/group-search/presets/{second}/search-summary').then(r=>r.json()).then(x => x.completed === 2 && x.waiting_reason === 'no_new_queries')")
    assert {run["account_id"] for run in await parser_runs(page, second)} <= {2, 3}
    assert len(await parser_runs(page, first)) == count
    await parser_control(page, "Зупинити")
    await parser_feedback(page, "Пошук зупинено.")
    # «Повторити пошук» after a stop tells the same specific reason for an exhausted preset.
    await parser_control(page, "Повторити пошук")
    await parser_feedback(page, "Пошук не запущено")
    print(f"Chrome parser cycle: presets {first} and {second}, launch, pause, resume, stop, relaunch.", flush=True)
    return first, second, count


async def exercise_parser_after_restart(page, base, first, second, count):
    rows = f"[...({PARSER_CARD.format('Акаунти парсера')})?.querySelectorAll('tbody tr') ?? []].length"
    await page.call("Page.navigate", url=base + "/index.html")
    await page.click("Парсер")
    await parser_accounts(page)
    settings = await page.request("group-search/web/settings")
    assert (settings["options"]["preset_id"], settings["options"]["native_accounts"]) == (second, [2, 3]), settings["options"]
    await page.wait(f"{rows} === 2")
    assert len(await parser_runs(page, first)) == count
    for preset in (first, second):
        stats = await page.request(f"group-search/presets/{preset}/search-summary")
        assert stats["history_queries"] == 2, (preset, stats)
    names = {item["name"] for item in await page.request("group-search/presets")}
    assert {"Перший цикл", "Другий цикл"} <= names
    print("Chrome parser cycle: presets, accounts, history and statistics survived a server restart.", flush=True)


async def exercise_account_dashboard(page, base, fixture):
    from sqlalchemy import insert
    from time import perf_counter
    from models import CoordinatorRestriction, TelegramAccount, TelegramAccountAvailability

    moment = fixture.aware_now().replace(tzinfo=None)
    async with fixture.sessions() as db:
        await db.execute(insert(TelegramAccount), [
            {"id": identity, "name": f"Акаунт {identity}", "phone": f"0000{identity:08}",
             "username": f"fixture_{identity}", "status": "connected" if identity % 3 else "not_connected",
             "mailing_country": "Україна" if identity % 2 else "Польща"}
            for identity in range(102, 5001)
        ])
        db.add(CoordinatorRestriction(scope="account", subject_id=5000, operation="", reason="rate_limit",
                                      retry_at=moment + timedelta(hours=4)))
        db.add(TelegramAccountAvailability(account_id=5000, state="available", checked_at=moment))
        await db.commit()
    await page.call("Page.enable")
    await page.call("Emulation.setDeviceMetricsOverride", width=1440, height=1020, deviceScaleFactor=1, mobile=False)
    started = perf_counter()
    await page.call("Page.navigate", url=base + "/index.html")
    await page.wait("document.body?.innerText.includes('із 5000')")
    dashboard_ms = (perf_counter() - started) * 1000
    await page.capture("account-dashboard-v2")
    async with fixture.sessions() as db:
        db.add(CoordinatorRestriction(scope="account", subject_id=4999, operation="", reason="rate_limit",
                                      retry_at=moment + timedelta(hours=5)))
        await db.commit()
    await page.wait("""[...document.querySelectorAll('.account-cards button')]
        .find(node => node.textContent.includes('Тимчасово обмежені'))?.querySelector('strong').textContent === '2'""")
    await page.evaluate("[...document.querySelectorAll('.account-cards button')].find(x=>x.textContent.includes('Тимчасово обмежені')).click()")
    await page.contains("@fixture_5000")
    await page.click("Акаунт 5000")
    await page.contains("Історія технічних статусів")
    await page.click("Закрити деталі")
    await page.click("Розсилки в чати")
    started = perf_counter()
    await page.click("Вибрати акаунти")
    await page.wait("document.querySelectorAll('dialog[open] .account-option').length === 25")
    await page.wait("document.querySelector('dialog[open]')?.innerText.includes('із 5000')")
    picker_ms = (perf_counter() - started) * 1000
    await page.click("Вибрати всі")
    await page.contains("Вибрано 5000")
    await page.click("Зняти весь вибір")
    await page.fill("Назва, номер, ID або username", "@fixture_5000")
    await page.wait("document.querySelectorAll('dialog[open] .account-option').length === 1")
    await page.evaluate("document.querySelector('dialog[open] .account-option span').click()")
    await page.wait("document.querySelector('dialog[open] input[type=checkbox]').checked")
    await page.contains("Вибрано 1")
    await page.capture("account-picker-v2")
    heap = await page.call("Runtime.getHeapUsage")
    print(f"Dashboard 5000: {dashboard_ms:.0f} ms; picker: {picker_ms:.0f} ms; JS heap: "
          f"{heap['usedSize'] / 1024**2:.1f} MiB.", flush=True)
    fixture.sender.assert_not_awaited()


async def exercise_candidate_verification(page, base, client, web, catalog):
    from parser_web_api import apply_checks
    from parser_web_search import capture, configure, connect, control, now

    configure({"verification_account": 1, "minutes": 60}, web)
    control("paused", web)
    with closing(connect(web)) as db, db:
        db.execute("INSERT INTO request(id,provider,query,at,cycle,status) VALUES(1,'wikimedia','fixture',?,'fixture','ok')",
                   (now().isoformat(),))
        names = capture(db, 1, ["https://t.me/group_101", "https://t.me/group_102"], {})
        db.executemany("INSERT INTO pending(request_id,username) VALUES(1,?)", ((name,) for name in names))
        db.execute("UPDATE pending SET run_id=1 WHERE username='group_101'")
    apply_checks(web, catalog, 1, {}, {"group_101": {"outcome": "channel", "reason": "telegram_broadcast_channel"}})
    response = await client.put("/api/coordinator/automation", json={"enabled": True})
    assert response.status_code == 200
    try:
        await page.call("Page.enable")
        await page.call("Page.navigate", url=base + "/index.html")
        await page.click("Парсер")
        await parser_tab(page, "Перевірка")
        panel = "document.querySelector('section[aria-label=\"Перевірка та фільтрація\"]')"
        for label in ("Кандидати в черзі", "Опрацьовані кандидати", "Підтверджені цільові групи", "Відхилені кандидати",
                      "Перевірок за хвилину", "Орієнтовний час завершення", "Telegram підтвердив канал"):
            await page.contains(label)
        await page.click("Ефективність джерел")
        await page.wait(f"[...({panel}).querySelectorAll('tbody tr')].some(row => "
                        "row.cells[0].textContent === 'wikimedia' && row.cells[1].textContent === '2' && "
                        "row.cells[3].textContent === '1')")
        for label, state, stored in (("Запустити", "Потрібна ручна дія", "running"), ("Призупинити", "На паузі", "paused"),
                                     ("Відновити", "Потрібна ручна дія", "running"), ("Зупинити", "Зупинено", "stopped")):
            button = f"[...({panel}).querySelectorAll('button')].find(b => b.textContent === {json.dumps(label)})"
            await page.wait(f"({button})?.disabled === false")
            await page.evaluate(f"({button}).click()")
            await page.wait(f"({panel}).querySelector('.group-search-pill')?.textContent === {json.dumps(state)}")
            assert (await page.request("group-search/web/verification"))["state"] == stored
        await page.call("Page.reload")
        await page.wait(f"({panel})?.querySelector('.group-search-pill')?.textContent === 'Зупинено'")
        await page.call("Emulation.setDeviceMetricsOverride", width=390, height=844, deviceScaleFactor=1, mobile=True)
        await page.wait("document.documentElement.scrollWidth <= innerWidth + 1")
        assert (await page.request("group-search/web/settings"))["state"] == "paused"
        assert (await page.request("group-search/web/verification"))["queued"] == 1
        print("Chrome: candidate controls, metrics, rejection, reload, mobile, web search paused.", flush=True)
    finally:
        await client.put("/api/coordinator/automation", json={"enabled": False})


async def catalog_category(page, label):
    # «Категорія записів» тепер є набором прапорців; залишаємо відміченою лише потрібну категорію.
    picker = ("[...document.querySelectorAll('details.group-target-picker')]"
              ".find(e => e.querySelector('summary').innerText.startsWith('Категорія записів'))")
    await page.evaluate(f"(() => {{ ({picker}).open = true }})()")
    boxes = f"[...({picker}).querySelectorAll('label')]"
    await page.evaluate(f"{boxes}.find(e => e.innerText.trim() === {json.dumps(label)}).querySelector('input').checked || "
                        f"{boxes}.find(e => e.innerText.trim() === {json.dumps(label)}).querySelector('input').click()")
    await page.wait(f"{boxes}.find(e => e.innerText.trim() === {json.dumps(label)}).querySelector('input').checked")
    while await page.evaluate(f"{boxes}.some(e => e.innerText.trim() !== {json.dumps(label)} && e.querySelector('input').checked)"):
        await page.evaluate(f"{boxes}.find(e => e.innerText.trim() !== {json.dumps(label)} && e.querySelector('input').checked)"
                            ".querySelector('input').click()")
        await page.evaluate("new Promise(resolve => requestAnimationFrame(() => resolve(true)))")
    await page.wait(f"({picker}).querySelector('summary').innerText.endsWith('· 1')")


async def target_catalog(page, name):
    # Блок 07 показує назву активного пресету заголовком компонента GroupTargetCatalog.
    await page.wait("[...document.querySelectorAll('.group-target-catalog h3')].some(e => e.innerText.trim() === " + json.dumps(name) + ")")


async def exercise_target_presets(page, base, fixture, web, catalog, downloads, *, exports_only=False):
    from parser_catalog import import_rows, source_details
    from parser_web_search import engine_config, tick
    from group_discovery_models import DiscoveredGroup
    from group_discovery_service import now
    from test_group_discovery import snapshot
    from unittest.mock import AsyncMock, Mock, patch

    engine_config("wikimedia", True, 10, None, False, False, web)
    matches = [("sky_confirmed", "Клуб телескопів", "Телескоп і зорі. Київ. Спостерігач."),
               ("cooking_confirmed", "Рецепти", "Випічка вдома")]
    import_rows(catalog, [{"username": name, "title": title, "description": description, "type": "chat"}
                          for name, title, description in matches], source_details("tgsonar"))
    async with fixture.sessions() as db:
        for key, (name, title, description) in enumerate(matches, 1):
            instant = now().isoformat()
            meta = {**snapshot(-key, title, True), "username": name, "description": description}
            # Відкрита група без обов'язкового вступу: інакше чинні правила класифікують її як ручний доступ.
            meta.update(membership_required=False, join_to_send=False, public_access=True)
            db.add(DiscoveredGroup(id=-key, username=name, title=title, search_title=title.lower(),
                                   description=description, kind="supergroup", status="open", members=50,
                                   language="uk" if key == 1 else None, geography="Україна" if key == 1 else None,
                                   metadata_json=meta, first_seen_at=instant, checked_at=instant))
        await db.commit()

    def results(provider, query, key):
        if "телескоп" in query or "зорі" in query:
            return [{"url": "https://t.me/sky_new", "title": "Телескоп і зорі", "description": "Київ, спостерігач"},
                    {"url": "https://t.me/sky_store", "title": "Телескоп", "description": "Продаж телескопів"},
                    "https://t.me/sky_not_sure"]
        return [{"url": "https://t.me/cooking_new", "title": "Рецепти", "description": "Рецепти у спільноті"}]

    searches = Mock(side_effect=results)
    fixture.enterContext(patch("parser_web_api.tick", side_effect=lambda *args, **kwargs: tick(*args, urls=searches, **kwargs)))
    await page.call("Page.enable")
    await page.call("Emulation.setDeviceMetricsOverride", width=1500, height=1100, deviceScaleFactor=1, mobile=False)
    await page.call("Page.navigate", url=base + "/index.html")
    await page.click("Парсер")
    for name in ("Огляд", "Джерела", "Перевірка", "Каталог груп", "Журнал", "Пресети"):
        await parser_tab(page, name)

    async def control(section, button):
        name, selector = {
            "01": ("Огляд", "document.querySelector('[aria-label=\"Керування парсером\"]')"),
            "04": ("Джерела", "document.getElementById('parser-source-web')"),
            "06": ("Перевірка", "document.querySelector('section[aria-label=\"Перевірка та фільтрація\"]')"),
        }[section]
        await parser_tab(page, name)
        expression = f"[...({selector}).querySelectorAll('button')].find(e=>!e.disabled && e.textContent==={json.dumps(button)})"
        await page.wait(f"Boolean({expression})")
        await page.evaluate(f"void setTimeout(()=>({expression}).click(),0)")
    await page.fill("Назва пресету", "Астрономія")
    await page.fill("Механізм Telegram", "disabled")
    await page.fill("Категорії та синоніми", "Спостереження | телескоп")
    await page.fill("Стоп-слова", "продаж")
    await page.fill("Мін. учасників", "20")
    await page.fill("Макс. учасників", "100")
    await page.fill("Коди мов", "uk")
    await page.fill("Країни", "Україна")
    await page.fill("Міста", "Київ")
    await page.fill("Професії", "спостерігач")
    await page.fill("Вимагати право · Фото", True)
    await page.fill("Інтервал вебпошуку у хвилинах", "75")
    keywords = fixture.db_path.parent / "keywords.csv"
    keywords.write_text("keywords\nзорі\n", encoding="utf-8")
    node = await page.call("Runtime.evaluate", expression="document.querySelector('input[accept=\".csv,.txt\"]')")
    await page.call("DOM.setFileInputFiles", objectId=node["result"]["objectId"], files=[str(keywords)])
    await page.wait("[...document.querySelectorAll('textarea')].some(e => e.value === 'зорі')")
    await page.fill("Wikimedia", True)
    await page.fill("Квота пресету · Wikimedia", "1")
    await page.click("Зберегти пресет")
    await page.contains("Пресет збережено.")
    await page.click("Застосувати пресет")
    await target_catalog(page, "Астрономія")
    assert (await page.request("group-search/web/settings"))["options"]["minutes"] == 75
    await parser_tab(page, "Джерела")
    await page.contains("@en_SearchBot використовує запити активного пресету.")
    await page.contains("Вибрати акаунти бота")
    await page.click("Імпортувати каталог із файлу")
    file = fixture.db_path.parent / "catalog-import.txt"
    file.write_text("@synthetic_catalog_group\n", encoding="utf-8")
    node = await page.call("Runtime.evaluate", expression="document.querySelector('input[accept=\".txt,.csv,.json,.xlsx\"]')")
    await page.call("DOM.setFileInputFiles", objectId=node["result"]["objectId"], files=[str(file)])
    await page.fill("HTTPS-адреса джерела", "https://example.org/groups.txt")
    await page.fill("Ліцензія", "CC-BY-4.0")
    await page.fill("Атрибуція", "Synthetic source")
    await page.click("Імпортувати каталог")
    await page.contains("Нових записів · 1")
    await parser_tab(page, "Каталог груп")
    await page.contains("Клуб телескопів")
    await page.contains("Не погоджено")
    await page.call("Browser.setDownloadBehavior", behavior="allow", downloadPath=str(downloads))
    # Блок 07 експортує через «Обсяг експорту»; окремий експорт імен залишився серверним API.
    await page.fill("Обсяг експорту", "confirmed")
    await page.click("Експорт TXT")
    async with asyncio.timeout(15):
        while not (downloads / "telegram-groups.txt").exists():
            await asyncio.sleep(.1)
    assert (downloads / "telegram-groups.txt").read_bytes() == b"@sky_confirmed\n"
    await page.fill("Обсяг експорту", "filtered")
    await page.click("Експорт CSV")
    async with asyncio.timeout(15):
        while not (downloads / "telegram-groups.csv").exists():
            await asyncio.sleep(.1)
    exported = (downloads / "telegram-groups.csv").read_text(encoding="utf-8-sig")
    assert "sky_confirmed" in exported and "synthetic_catalog_group" not in exported, exported
    active = (await page.request("group-search/web/settings"))["options"]["preset_id"]
    unconfirmed = (await page.evaluate(f"""fetch('/api/group-search/presets/{active}/usernames', {{method: 'POST',
        headers: {{'Content-Type': 'application/json'}}, body: JSON.stringify({{scope: 'unconfirmed'}})}})
        .then(r => r.text())""")).splitlines()
    assert "@synthetic_catalog_group" in unconfirmed and "@sky_confirmed" not in unconfirmed, unconfirmed
    print("Chrome 07: actual target and unconfirmed TXT downloads.", flush=True)
    if exports_only:
        return
    await control("01", "Запустити")
    await page.wait("fetch('/api/group-search/web/history').then(r=>r.json()).then(x=>x.items.some(i=>i.status==='ok'&&i.provider==='wikimedia'))")
    await page.evaluate("""(() => {
        window.stabilityFetch = window.fetch;
        window.fetch = (input, ...args) => {
            const url = new URL(input instanceof Request ? input.url : input, location.href);
            if (url.pathname === '/api/group-search/runs' && url.searchParams.get('active_only') === 'true'
                && url.searchParams.get('limit') === '50') {
                return Promise.reject(new Error('Synthetic native status failure'));
            }
            return window.stabilityFetch(input, ...args);
        };
    })()""")
    try:
        await control("01", "Пауза")
        await page.contains("Synthetic native status failure")
        await page.wait("fetch('/api/group-search/web/settings').then(r=>r.json()).then(x=>x.state==='paused')")
    finally:
        await page.evaluate("window.fetch = window.stabilityFetch")
    await control("01", "Продовжити")
    await page.wait("fetch('/api/group-search/web/settings').then(r=>r.json()).then(x=>x.state==='running')")
    await control("01", "Зупинити")
    await page.wait("fetch('/api/group-search/web/settings').then(r=>r.json()).then(x=>x.state==='stopped')")
    active = (await page.request("group-search/web/settings"))["options"]["preset_id"]
    classified = {}
    # Під час безперервних змін список каталогу може відставати до 15 секунд (INVENTORY_MIN_AGE).
    await page.wait(f"fetch('/api/group-search/presets/{active}/catalog?view=review').then(r=>r.json())"
                    ".then(x=>x.items.some(item=>item.username==='sky_store'))")
    for view in ("candidate", "review", "irrelevant", "rejected"):
        page_data = await page.request(f"group-search/presets/{active}/catalog?view={view}")
        classified.update({item["username"]: (view, item["reason"]) for item in page_data["items"]})
    assert classified.get("sky_store") == ("review", "web_evidence_insufficient"), classified
    assert classified.get("cooking_confirmed") == ("irrelevant", "target_keywords"), classified
    await parser_tab(page, "Каталог груп")
    await catalog_category(page, "Нерелевантні")
    await page.contains("@cooking_confirmed")
    await catalog_category(page, "На розгляді")
    await page.contains("@sky_store")
    await page.contains("@sky_not_sure")

    await parser_accounts(page)
    await page.click("Вибрати акаунти")
    await page.pick_account(2)
    await page.click("Зберегти")
    await page.wait("!document.querySelector('dialog[open]')")
    await parser_tab(page, "Пресети")
    await page.fill("Редагувати пресет", "0")
    await page.fill("Назва пресету", "Кулінарія")
    await page.fill("Категорії та синоніми", "Випічка | рецепти")
    await page.fill("Wikimedia", True)
    await page.fill("Квота пресету · Wikimedia", "1")
    await page.click("Зберегти пресет")
    await page.contains("Пресет збережено.")
    await page.click("Застосувати пресет")
    await target_catalog(page, "Кулінарія")
    await parser_tab(page, "Каталог груп")
    await page.contains("Рецепти")
    await control("04", "Запустити")
    await page.wait("""fetch('/api/group-search/web/history').then(r=>r.json())
        .then(x=>x.items.filter(i=>i.status==='ok'&&i.provider==='wikimedia').length === 2)""")
    await control("04", "Зупинити")
    assert searches.call_count == 2 and "рецепти" in searches.call_args.args[1]
    async def telegram(_phone, *, username, query, **kwargs):
        if query:
            assert "рецепти" in query
            return []
        if username in {"sky_new", "sky_not_sure", "sky_store"}:
            return []
        assert username == "cooking_new"
        return [{**snapshot(-1002, "Рецепти · нова перевірена група", True), "username": username,
                 "membership_required": False, "join_to_send": False, "public_access": True}]

    telegram_search = fixture.enterContext(patch("group_discovery_service.discover_public_groups",
                                                 new_callable=AsyncMock, side_effect=telegram))
    await page.click("Увімкнути координатор")
    await page.click("Запустити пошук Telegram")
    # Пошук Telegram тепер безперервний: після всіх запитів запуск чекає нових слів, а не завершується.
    await page.wait("""fetch('/api/group-search/runs?limit=1').then(r=>r.json()).then(x=>x[0]?.status==='completed' ||
        x[0]?.position===x[0]?.queries.length && x[0]?.counters.waiting_reason==='no_new_queries')""")
    await page.contains("Виконано ключових запитів")
    await page.contains("Передано на перевірку")
    await control("06", "Запустити")
    await parser_tab(page, "Каталог груп")
    # Цикл перевірки координатора може тривати довше за стандартне очікування в 25 секунд.
    for attempt in range(4):
        try:
            await page.contains("Рецепти · нова перевірена група")
            break
        except AssertionError:
            if attempt == 3:
                raise
    await control("06", "Зупинити")
    await page.wait("fetch('/api/group-search/web/settings').then(r=>r.json()).then(x=>x.run_id===null)")
    await page.evaluate("""fetch('/api/coordinator/automation', {method:'PUT',
        headers:{'Content-Type':'application/json'},body:'{"enabled":false}'}).then(r=>r.ok)""")
    searches_executed = [(call.kwargs["query"], call.kwargs["username"]) for call in telegram_search.await_args_list]
    current_preset = (await page.request("group-search/web/settings"))["options"]["preset_id"]
    summary = await page.request(f"group-search/presets/{current_preset}/search-summary")
    assert sum(query is not None for query, _ in searches_executed) == summary["completed"], searches_executed
    names_checked = [name for _, name in searches_executed if name]
    assert names_checked.count("cooking_new") == 1, searches_executed
    assert set(names_checked) <= {"cooking_new", "sky_new", "sky_not_sure", "sky_store"}, searches_executed
    await parser_tab(page, "Пресети")
    await page.fill("Мінімум збігів фраз", "2")
    await page.click("Зберегти пресет")
    await page.contains("Пресет збережено.")
    await parser_tab(page, "Каталог груп")
    await page.contains("За цими фільтрами немає записів.")
    await parser_tab(page, "Пресети")
    await page.click("Копіювати під новою назвою")
    await page.wait("[...document.querySelectorAll('option')].some(e=>e.textContent==='Кулінарія (копія)')")
    await page.click("Видалити пресет")
    await page.contains("Пресет видалено.")
    await page.call("Page.reload")
    await target_catalog(page, "Кулінарія")
    await page.call("Emulation.setDeviceMetricsOverride", width=390, height=844, deviceScaleFactor=1, mobile=True)
    await page.wait("document.documentElement.scrollWidth <= innerWidth + 1")
    print("Chrome: save, CSV, two web topics, triage, Telegram search and verification, edit, copy, delete, reload, mobile.", flush=True)


async def exercise_bot_export(page, base, fixture, web, downloads):
    from group_discovery_models import AUTOMATIC_PRESET, SEARCH_BOT, DiscoveredGroup
    from group_discovery_service import SearchOptions, new_run
    from parser_search_bot import BOT_PROVIDER, HISTORY_PROVIDER
    from parser_targets import TargetCriteria
    from parser_web_api import bot_cursor, bot_token
    from parser_web_search import capture, configure, connect, init, now
    from unittest.mock import AsyncMock, patch

    await page.call("Browser.setDownloadBehavior", behavior="allow", downloadPath=str(downloads))
    init(web)
    configure({"preset_id": 1, "verification_account": 1,
               "target": TargetCriteria(keywords=["astronomy"]).model_dump()}, web)
    async with fixture.sessions() as db:
        run = await new_run(db, SearchOptions(account_id=1, queries=["astronomy"]))
        run.status = "stopped"
        run.filters = {**run.filters, SEARCH_BOT: 10, AUTOMATIC_PRESET: 1}
        token = bot_token(run)
        await db.commit()
    bot_cursor(web, token, {"inflight": True, "pending": {"action": "query", "threshold": 41},
                            "error": "ambiguous_reply", "blocked": True,
                            "response": {"id": 42, "buttons": 4, "group_buttons": 1, "channel_buttons": 1, "page": 1}})
    with closing(connect(web)) as db, db:
        for provider in (BOT_PROVIDER, HISTORY_PROVIDER):
            request_id = db.execute("""INSERT INTO request(provider,query,at,cycle,status,count)
                VALUES(?,?,?,?,'ok',3)""", (provider, "astronomy", now().isoformat(), "fixture")).lastrowid
            capture(db, request_id, ["https://t.me/sky_group", "https://t.me/stars_group",
                                     "https://t.me/pending_group"], {})
    await page.call("Page.navigate", url=base + "/index.html")
    await page.click("Парсер")
    await parser_tab(page, "Джерела")
    await page.contains("Не вдалося однозначно пов’язати відповідь із поточним пошуком.")
    await page.evaluate("""window.smokeErrors = [];
        window.addEventListener('error', event => window.smokeErrors.push(event.error?.stack ?? event.message));
        window.addEventListener('unhandledrejection', event => window.smokeErrors.push(String(event.reason)));""")
    await page.contains("фільтрів каналів 1")
    await page.contains("Пропустити поточне слово")
    await page.fill("Я підтверджую дозвіл на автоматизацію Search Bot", True)
    await page.click("Зберегти налаштування бота")
    await page.contains("Підтвердження користувача збережено.")
    assert (await page.request("group-search/web/bot/settings"))["user_confirmed"] is True
    await page.click("Оновити стан")
    await page.contains("Підтвердження користувача збережено.")
    await page.evaluate("""[...document.querySelectorAll('label')]
        .find(label => label.textContent.includes('Долучити SearchBot до загальної команди запуску'))
        .querySelector('input').click()""")
    await page.contains("Повторювати за розкладом пресету")
    await page.evaluate("""[...document.querySelectorAll('label')]
        .find(label => label.textContent.includes('Повторювати за розкладом пресету'))
        .querySelector('input').click()""")
    assert await page.evaluate("""[...document.querySelectorAll('label')]
        .find(label => label.textContent.includes('Повторювати за розкладом пресету'))
        .querySelector('input').checked""")
    button = "Вивантажити цільові групи бота (.txt)"

    async def click_export():
        point = await page.wait(f"""(() => {{
            const button = [...document.querySelectorAll('button')]
                .find(node => node.textContent === {json.dumps(button)} && !node.disabled);
            if (!button) return null;
            button.scrollIntoView({{block:'center'}});
            const rect = button.getBoundingClientRect();
            if (!rect.width || !rect.height) return null;
            return {{x: rect.x + rect.width / 2, y: rect.y + rect.height / 2}};
        }})()""")
        for event in ("mousePressed", "mouseReleased"):
            await page.call("Input.dispatchMouseEvent", type=event, button="left", clickCount=1, **point)

    await click_export()
    await page.contains("Немає цільових груп бота за активним пресетом.")
    assert not list(downloads.iterdir())
    async with fixture.sessions() as db:
        for group_id, name in ((-1000001, "sky_group"), (-1000002, "stars_group"), (-1000003, "other_group")):
            stamp = now().isoformat()
            db.add(DiscoveredGroup(id=group_id, title="Astronomy", search_title="astronomy", username=name,
                                   kind="supergroup", status="open", metadata_json={"public_access": True},
                                   first_seen_at=stamp, checked_at=stamp))
        await db.commit()
    await click_export()
    file = downloads / "en-searchbot-groups.txt"
    try:
        async with asyncio.timeout(15):
            while not file.is_file():
                await asyncio.sleep(.1)
    except TimeoutError:
        feedback = await page.evaluate("[...document.querySelectorAll('[role=status],[role=alert]')].map(e=>e.textContent)")
        raise AssertionError(f"TXT download missing. Feedback: {feedback!r}") from None
    assert file.read_bytes() == "@sky_group\n@stars_group\n".encode("utf-8")
    content_type = await page.evaluate("""fetch('/api/group-search/web/bot/usernames')
        .then(response => response.headers.get('content-type'))""")
    assert content_type == "text/plain; charset=utf-8"
    await page.evaluate("""[...document.querySelectorAll('label')]
        .find(label => label.textContent.includes('Повторювати за розкладом пресету'))
        ?.querySelector('input').click()""")
    fixture.enterContext(patch("group_discovery_service.GroupDiscovery.search_task", new_callable=AsyncMock))
    for path, body in (("automation", {"enabled": True}), ("start", None)):
        method = "PUT" if body else "POST"
        assert await page.evaluate(f"""fetch('/api/coordinator/{path}', {{
            method: {json.dumps(method)}, headers: {{'Content-Type':'application/json'}},
            body: {json.dumps(json.dumps(body) if body else None)}
        }}).then(r => r.ok)""")
    for title, state in (("Почати", "running"), ("Пауза", "paused"), ("Продовжити", "running"), ("Зупинити", "stopped")):
        button = f"""[...document.querySelectorAll('#parser-source-bot button')]
            .find(item => item.textContent === {json.dumps(title)} && !item.disabled)"""
        await page.wait(f"Boolean({button})")
        await page.evaluate(f"({button}).click()")
        await page.wait(f"""fetch('/api/group-search/web/bot').then(r=>r.json()).then(data=>
            data.id === {run.id} && data.state === {json.dumps(state)})""")
    print("Chrome 03: settings persistence, start/pause/resume/stop, diagnostics, and TXT with two unique usernames.", flush=True)
    from models import TelegramAccount
    from group_discovery_models import GroupSearchRun
    async with fixture.sessions() as db:
        account = await db.get(TelegramAccount, 8)
        account.name, account.status, account.enabled = "Другий акаунт Search Bot", "connected", True
        existing = await db.get(GroupSearchRun, run.id)
        existing.status = "paused"
        await db.commit()
    bot_cursor(web, token, {"phase": "groups", "page": 5, "pages": 5, "total_pages": 11})
    await page.call("Page.navigate", url=base + "/index.html")
    await page.click("Парсер")
    await parser_tab(page, "Джерела")
    point = await page.wait("""(() => {
        const button = [...document.querySelectorAll('button')]
            .find(item => item.innerText.trim() === 'Вибрати акаунти бота' && !item.disabled);
        if (!button) return null;
        button.scrollIntoView({block: 'center'});
        const rect = button.getBoundingClientRect();
        return rect.width && rect.height ? {x: rect.x + rect.width / 2, y: rect.y + rect.height / 2} : null;
    })()""")
    for event in ("mousePressed", "mouseReleased"):
        await page.call("Input.dispatchMouseEvent", type=event, button="left", clickCount=1, **point)
    await page.wait("Boolean(document.querySelector('dialog[open][aria-label=\"Акаунти для пошуку через SearchBot\"]'))")
    await page.fill("Назва, номер, ID або username", "Другий акаунт Search Bot")
    await page.contains("Другий акаунт Search Bot")
    await page.fill("Назва, номер, ID або username", "")
    await page.click("Вибрати всі")
    await page.click("Зберегти")
    await page.wait("!document.querySelector('dialog[open]')")
    init(web)
    await page.call("Page.navigate", url=base + "/index.html")
    await page.click("Парсер")
    await parser_tab(page, "Джерела")
    await page.contains("Другий акаунт Search Bot")
    state = await page.request("group-search/web/bot/accounts")
    assert {row["account_id"] for row in state} >= {1, 8}
    assert next(row for row in state if row["account_id"] == 1)["page"] == 5
    print("Chrome 03: modal click with block 02 closed, select all, persisted selection and preserved page.", flush=True)


async def exercise_parser_start_copy(page, base, fixture, web, catalog):
    from parser_web_api import pending, recent_checked_group
    from parser_web_search import active_target, status
    from group_discovery_models import DiscoveredGroup
    from group_discovery_service import now
    from sqlalchemy import select

    options = status(web)["options"]
    preset = options["preset_id"]
    scope_path = Path(__file__).resolve().parents[1] / "data/backups/parser_queue_audit_87fbfbb/decisions.json"
    scope = {name for name, item in json.loads(scope_path.read_text(encoding="utf-8")).items()
             if item["effective_decision"] == "review"}
    target, filters = active_target(web)
    async with fixture.sessions() as db:
        groups = await db.scalars(select(DiscoveredGroup).where(DiscoveredGroup.username.is_not(None)))
        checked = {row.username.lower() for row in groups
                   if recent_checked_group(row, target, options["verification_account"], now(), filters)}
    # Робочі дані змінюються: перевіряємо збереження черги, а не кількість на момент давнього аудиту.
    queue = set(pending(web, catalog, options, checked=checked, limit=None))
    queue = (queue & scope) or queue
    await page.call("Page.enable")
    await page.call("Page.navigate", url=base + "/index.html")
    await page.click("Парсер")
    await parser_tab(page, "Огляд")
    async def export():
        result = await page.evaluate(rf"""fetch('/api/group-search/presets/{preset}/usernames', {{
            method: 'POST', headers: {{'Content-Type':'application/json'}}, body: '{{"scope":"preset"}}'
        }}).then(r => r.text()).then(text => text.trim().split('\n'))""")
        assert result and len(result) == len(set(result)), result[:5]
        return set(result)
    before = await export()
    bot_before = await page.request("group-search/web/bot")
    selector = """document.querySelector('[aria-label="Керування парсером"]')"""
    click = f"[...({selector}).querySelectorAll('button')].find(b=>b.textContent==='Запустити' && !b.disabled)"
    await page.wait(f"Boolean({click})")
    await page.evaluate(f"void setTimeout(()=>({click}).click(),0)")
    # Каталоги запускаються спільною кнопкою лише тоді, коли пошук у каталогах увімкнено в активному пресеті.
    routes = [("coordinator/status", "running"), ("group-search/web/settings", "state"),
              ("group-search/web/verification", "state")]
    if target.catalog_search:
        routes.append(("group-search/sources/settings", "state"))
    for route, field in routes:
        value = "true" if field == "running" else "'running'"
        await page.wait(f"fetch('/api/{route}').then(r=>r.json()).then(data=>data.{field}==={value})")
    if not target.catalog_search:
        assert (await page.request("group-search/sources/settings"))["state"] != "running"
    await page.wait(f"fetch('/api/group-search/runs?preset_id={preset}&active_only=true').then(r=>r.json()).then(rows=>rows.some(r=>r.status==='running'))")
    # Повідомлення може бути у згорнутому блоці 03, тому перевіряємо textContent, а не видимий текст.
    await page.wait("document.body.textContent.includes('Бот повідомив про обмеження доступу')")
    assert page.dialogs == 0
    bot = await page.request("group-search/web/bot")
    assert bot["state"] in {"paused", "stopped"} and bot["error"] and (bot["page"], bot["total_pages"]) == (
        bot_before["page"], bot_before["total_pages"]), bot
    assert await export() == before
    with closing(sqlite3.connect(web)) as db:
        queued = {row[0] for row in db.execute("SELECT username FROM pending")}
    assert queue <= queued
    print(f"Chrome 01–07: one Start, dispatcher/native/web/catalog/verification running, bot blocked, "
          f"{len(before)} TXT and {len(queue)} candidates retained.", flush=True)


async def exercise_mailing_stats(page, base, fixture, client):
    """Вкладка «Статистика»: показники, автооновлення, категорії, фільтри, експорт та імпорт перевірених груп."""
    from sqlalchemy import update as sql_update

    from mailing_models import MailingSlot
    from models import PublicationPlan

    await fixture.approve(client)
    await fixture.request(client, "PUT", "/coordinator/automation", base="/api", json={"enabled": True})
    fixture.sender.side_effect = None
    fixture.sender.return_value = 4242
    _, run = await fixture.live(client, account_ids=[1, 2])
    await fixture.request(client, "POST", "/coordinator/start", base="/api")
    await fixture.await_state(client, run, "published")
    await fixture.request(client, "POST", "/coordinator/stop", base="/api")
    await page.call("Page.enable")
    await page.call("Emulation.setDeviceMetricsOverride", width=1536, height=1000, deviceScaleFactor=1, mobile=False)
    await page.call("Page.navigate", url=base + "/index.html")
    await page.click("Розсилки в чати")
    await page.contains("Збережені кампанії")
    await page.click("Статистика")
    await page.contains("Статистика розсилки")
    for text in ("Успішно опубліковано", "Відсоток успішності", "100%", f"Fixture {CHAT}",
                 "Опубліковано, очікує перевірки", "4242", "https://t.me/fixture_group", "Recruiter 1"):
        await page.contains(text)
    await page.capture("stats-01-publications")
    # Автооновлення без перезавантаження: підтверджене видалення з’являється після чергового опитування.
    async with fixture.sessions() as db:
        await db.execute(sql_update(MailingSlot).values(check_state="deleted",
                                                        deleted_confirmed_at=fixture.aware_now().replace(tzinfo=None)))
        await db.commit()
    await page.wait("document.body.innerText.includes('Видалено')")
    await page.wait("""[...document.querySelectorAll('.mailing-stats-metrics > div')].some(
        item => item.querySelector('dt').textContent === 'Видалені повідомлення' && item.querySelector('dd').textContent === '1')""")
    await page.fill("Статус", "deleted")
    await page.contains("Записів 1")
    await page.fill("Статус", "failed")
    await page.contains("Публікацій за цими умовами немає.")
    await page.fill("Статус", "")
    await page.click("Сортувати: Група")
    await page.contains("Записів 1")
    href = await page.evaluate("[...document.querySelectorAll('.mailing-stats-exports a')].find(a => a.textContent.includes('Уся статистика')).href")
    exported = await page.evaluate(f"fetch({json.dumps(href)}).then(r => r.text())")
    assert "4242" in exported and "deleted" in exported, exported
    await page.click("Категорії груп")
    await page.contains("Знайдено")
    await page.evaluate(f"""(() => {{
      const select = document.querySelector('select[aria-label="Категорія групи Fixture {CHAT}"]');
      Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, 'value').set.call(select, 'verified');
      select.dispatchEvent(new Event('change', {{ bubbles: true }}));
    }})()""")
    await page.contains("Категорію групи змінено.")
    await page.contains("Встановлено вручну")
    await page.wait("""[...document.querySelectorAll('.mailing-stats-metrics > div')].some(
        item => item.querySelector('dt').textContent === 'Не перевірені групи' && item.querySelector('dd').textContent === '0')""")
    await page.capture("stats-02-groups")
    await page.evaluate(f"document.querySelector('input[aria-label=\"Вибрати Fixture {CHAT}\"]').click()")
    await page.contains("Вибрані групи (1)")
    selected = await page.evaluate("[...document.querySelectorAll('.mailing-stats-exports a')].find(a => a.textContent.includes('Вибрані групи')).href")
    assert "chat_ids=" in selected, selected
    await page.fill("Формат", "txt")
    successful = await page.evaluate("[...document.querySelectorAll('.mailing-stats-exports a')].find(a => a.textContent.includes('Успішні групи')).href")
    assert "format=txt" in successful
    text = await page.evaluate(f"fetch({json.dumps(successful)}).then(r => r.text())")
    assert text == "", text  # повідомлення видалено: успішних публікацій у межах фільтрів немає
    # Підготовка груп: членство акаунтів, фільтри та експорт за статусами.
    await page.click("Підготовка груп")
    await page.contains("Готові до розсилки")
    await page.contains("Готова до розсилки")
    await page.contains("Recruiter 1:")
    await page.fill("Статус підготовки", "not_member")
    await page.contains("Груп за цими умовами немає.")
    await page.fill("Статус підготовки", "ready")
    await page.contains("Знайдено 1")
    membership = await page.evaluate("[...document.querySelectorAll('.mailing-stats-exports a')].find(a => a.textContent.includes('Членство за фільтрами')).href")
    assert "status=ready" in membership and "kind=memberships" in membership, membership
    exported = await page.evaluate(f"fetch({json.dumps(membership)}).then(r => r.text())")
    assert "https://t.me/fixture_group" in exported, exported
    await page.capture("stats-03-preparation")
    # Збережена кампанія: стан підготовки та імпорт @username безпосередньо в кампанію.
    await page.click("Кампанія")
    await page.wait("Boolean(document.querySelector('#mailing-profiles'))")
    await page.evaluate("document.querySelector('#mailing-profiles').open = true")
    await page.wait("[...document.querySelectorAll('#mailing-profiles button')].some(b => b.innerText.startsWith('Fixture'))")
    await page.evaluate("""void setTimeout(() => {
      document.querySelector('#mailing-profiles').open = true;
      [...document.querySelectorAll('#mailing-profiles button')].find(b => b.innerText.startsWith('Fixture')).click();
    }, 0)""")
    await page.wait("document.querySelector('.mailing-profile-state')?.textContent === 'Fixture'")
    await page.click("Підготовка груп і членство акаунтів")
    await page.contains("Готова до розсилки")
    await page.contains("Синхронізувати членство акаунтів")
    await page.evaluate("""(() => {
      const area = document.querySelector('textarea[aria-label="Посилання на групи для імпорту в кампанію"]');
      Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value').set.call(area, '@unknown_group\\nhttps://t.me/+Invite');
      area.dispatchEvent(new Event('input', { bubbles: true }));
    })()""")
    await page.click("Додати до кампанії")
    await page.contains("потребують пошуку в Telegram: 1")
    await page.contains("Знайти нові групи в Telegram (1)")
    await page.click("Імпортовані посилання поза каталогом (1)")
    await page.contains("Очікує пошуку в Telegram")
    await page.capture("campaign-preparation")
    await page.click("Групи за посиланням, імпорт і каталог")
    await page.click("Джерело груп для кожного акаунта")
    await page.click("Позначити всі")
    await page.fill("Режим для позначених акаунтів", "combined")
    await page.click("Застосувати до позначених")
    await library(page, 0)
    await page.fill("Список текстів, один матеріал у рядку", "Погоджений текст A\nПогоджений текст B")
    await page.click("Додати тексти")
    await page.fill("Порядок використання матеріалів", "ab")
    await page.click("Зберегти кампанію")
    await page.wait("""fetch('/api/chat-mailings/profiles').then(r => r.json()).then(rows =>
        rows.some(row => row.name === 'Fixture' && row.material_selection === 'ab' &&
          row.library_materials.length === 2 && Object.values(row.account_group_sources).every(mode => mode === 'combined')))""")
    await page.click("Статистика")
    await page.contains("Статистика розсилки")
    await page.click("Ефективність матеріалів")
    await page.contains("Погоджений текст A")
    await page.contains("Погоджений текст B")
    await page.click("Публікації")
    await page.click("Імпортувати перевірені групи в нову кампанію")
    await page.contains("Збережіть профіль.")
    await page.contains("Нова кампанія · Незбережені зміни")
    await page.wait("document.querySelector('#mailing-sources .mailing-count')?.textContent === '1'")
    await page.contains("Збережіть кампанію, щоб імпортувати посилання на групи")
    async with fixture.sessions() as db:
        statuses = list(await db.scalars(select(PublicationPlan.status)))
    assert statuses == ["published"], statuses
    fixture.sender.assert_awaited_once()


async def exercise_mailing_dashboard(page, base, fixture, client):
    """Дашборд «Статистика» на синтетичній історії: картки, 8 графіків, фільтри, підказки, журнали й ширини екрана."""
    from sqlalchemy import update as sql_update

    from mailing_models import MailingProfile, MailingPublicationMaterial, MailingRun, MailingSlot
    from models import PublicationPlan, TelegramChat

    def clone(row, **changes):
        return type(row)(**{column.key: getattr(row, column.key) for column in row.__table__.columns} | changes)

    async def card(key, value):
        await page.wait(f"document.querySelector('[data-kpi=\"{key}\"] dd')?.textContent === {json.dumps(value)}")

    await page.call("Page.enable")
    await page.call("Emulation.setDeviceMetricsOverride", width=1536, height=1000, deviceScaleFactor=1, mobile=False)
    await page.call("Page.navigate", url=base + "/index.html")
    await page.click("Розсилки в чати")
    await page.click("Статистика")
    # Порожня історія: жодного вигаданого значення й жодного порожнього графіка.
    await card("runs", "0")
    await card("rate", "—")
    await page.wait("document.querySelectorAll('.mailing-chart-empty').length === 8")
    assert await page.evaluate("[...document.querySelectorAll('.mailing-chart-empty')].every(e => e.textContent === 'Недостатньо даних')")

    await fixture.approve(client)
    await fixture.request(client, "PUT", "/coordinator/automation", base="/api", json={"enabled": True})
    _, live = await fixture.live(client, account_ids=[1, 2])
    now = fixture.aware_now().replace(tzinfo=None)
    async with fixture.sessions() as db:
        plan, slot = await db.scalar(select(PublicationPlan)), await db.scalar(select(MailingSlot))
        first = await db.get(MailingRun, live["id"])
        profile = await db.get(MailingProfile, first.profile_id)
        other = clone(profile, id=None, name="Друга кампанія")
        db.add(other)
        await db.flush()
        await db.execute(sql_update(MailingRun).values(status="completed", created_at=now - timedelta(days=20), finished_at=now))
        await db.execute(sql_update(PublicationPlan).values(status="cancelled", started_at=None))
        second = clone(first, id=None, profile_id=other.id, status="completed", created_at=now - timedelta(days=5))
        test = clone(first, id=None, status="completed", dry_run=True, created_at=now - timedelta(days=21))
        db.add_all([second, test])
        db.add_all(TelegramChat(telegram_chat_id=-500 - i, title=f"Робота за кордоном: вакансії та оголошення №{i}",
                                chat_type="supergroup", observed_at=now) for i in range(40))
        await db.flush()
        pattern = ("published", "published", "published", "failed", "review", "skipped", "published", "skipped")
        reasons = ("account_banned", "slow_mode", "spam_block")
        for i in range(40):
            kind, run = pattern[i % 8], first if i < 28 else second
            started = None if kind == "skipped" else now - timedelta(days=i % 18, hours=i % 7)
            row = clone(plan, id=None, chat_id=-500 - i, status="failed" if kind == "skipped" else kind, account_id=1 + i % 2,
                        started_at=started, scheduled_at=started or now - timedelta(days=i % 18), finished_at=started)
            db.add(row)
            await db.flush()
            reason = reasons[i // 8 % 3] if kind == "failed" else "not_sent_expired" if i % 16 == 5 else None
            db.add(clone(slot, plan_id=row.id, run_id=run.id, failure_reason=reason))
            await db.flush()
            db.add(MailingPublicationMaterial(plan_id=row.id, material_id=f"{i % 3:032x}", name=f"Текст {i % 3 + 1}", body="Synthetic",
                                              format="text"))
        simulated = clone(plan, id=None, status="simulated", dry_run=True, started_at=now, finished_at=now)
        db.add(simulated)
        await db.flush()
        db.add(clone(slot, plan_id=simulated.id, run_id=test.id))
        await db.commit()
        other_id, banned = str(other.id), "SpamBlock у групах"
    await page.call("Page.reload")
    await page.click("Розсилки в чати")
    await page.click("Статистика")
    for key, value in (("runs", "3"), ("processed", "41"), ("published", "20"), ("failed", "5"), ("skipped", "10"), ("review", "5"),
                       ("rate", "66,7%"), ("groups", "20")):
        await card(key, value)
    await page.contains("із них тестових 1")
    await page.wait("document.querySelectorAll('[data-chart] svg.recharts-surface').length >= 8")
    assert not await page.evaluate("document.querySelectorAll('.mailing-chart-empty').length")
    colors = await page.evaluate("[...document.querySelectorAll('[data-chart=outcomes] .recharts-pie-sector path')].map(e => e.getAttribute('fill'))")
    assert colors == ["#81D8D0", "#f87171", "#facc15", "#9ca3af", "#6b7280"], colors
    await page.evaluate("window.scrollTo(0, 0)")
    await page.capture("dashboard-01-top")
    # Підказка під курсором на кожному графіку.
    for chart in ("outcomes", "days", "hours", "accounts", "groups", "materials", "failures", "campaigns"):
        box = await page.evaluate(f"""(() => {{
          const root = document.querySelector('[data-chart={chart}]');
          root.scrollIntoView({{ block: 'center' }});
          const mark = root.querySelector('.recharts-pie-sector path, .recharts-line-dot, .recharts-bar-rectangle path') ?? root.querySelector('.recharts-line');
          const box = mark.getBoundingClientRect();
          return {{ x: {'box.x + box.width * .93' if chart == 'outcomes' else 'box.x + box.width / 2'}, y: box.y + box.height / 2 }};
        }})()""")
        await page.call("Input.dispatchMouseEvent", type="mouseMoved", x=box["x"], y=box["y"] - 1)
        await page.call("Input.dispatchMouseEvent", type="mouseMoved", x=box["x"], y=box["y"])
        await page.wait(f"document.querySelector('[data-chart={chart}] .mailing-chart-tip strong')?.textContent")
        if chart in ("days", "groups", "failures"):
            await page.capture(f"dashboard-tip-{chart}")
    await page.evaluate("document.querySelector('[data-chart=groups]').scrollIntoView()")
    await page.capture("dashboard-02-charts")
    await page.click("Показати таблицею: Причини невдалих публікацій")
    await page.contains(banned)
    await page.click("Показати графіком: Причини невдалих публікацій")
    # Фільтри синхронно змінюють картки, графіки й таблиці.
    await page.fill("Кампанія", other_id)
    await card("runs", "1")
    await card("processed", "12")
    await page.wait("document.querySelectorAll('[data-stats-run]').length === 1 && !document.querySelector('[data-refreshing]')")
    summed = await page.evaluate("""Number(document.querySelector('.mailing-donut-plot strong').textContent)""")
    assert summed == 12, summed
    await page.contains("Записів 12")
    await page.fill("Акаунт", "1")
    await card("processed", "6")
    await page.contains("Записів 6")
    await page.fill("Матеріал", f"{0:032x}")
    await card("processed", "2")
    await page.click("Сьогодні")
    # Вибір зберігається після повторного відкриття.
    await page.call("Page.reload")
    await page.click("Розсилки в чати")
    await page.click("Статистика")
    await page.wait("[...document.querySelectorAll('.mailing-period button')].find(b => b.textContent === 'Сьогодні')?.getAttribute('aria-pressed') === 'true'")
    await page.click("Скинути фільтри")
    await card("processed", "41")
    await page.click("Власний період")
    await page.fill("Початок", (now - timedelta(days=60)).date().isoformat())
    await page.fill("Кінець включно", (now - timedelta(days=50)).date().isoformat())
    await card("processed", "0")
    await page.wait("document.querySelectorAll('.mailing-chart-empty').length === 8")
    await page.click("Останні 30 днів")
    await card("processed", "41")
    await page.fill("Група", "-503")
    await card("failed", "1")
    await card("processed", "1")
    await page.click("Скинути фільтри")
    await card("processed", "41")
    # Історія, результати запуску, журнал помилок і причини пропусків.
    await page.click(f"Результати запуску #{live['id']}")
    await page.contains(f"Детальні результати запуску #{live['id']}")
    await page.wait("document.querySelectorAll('#mailing-stats-run [data-journal-account]').length === 2")
    for text in ("Журнал помилок", "Причини пропущених публікацій", "Невідомо: причину не збережено", "Деталізація за акаунтами",
                 "Деталізація за групами", "Додаткові показники", "Експорт та імпорт"):
        await page.contains(text)
    await page.evaluate("document.querySelector('#mailing-stats-runs').scrollIntoView()")
    await page.capture("dashboard-03-details")
    await page.click("Повна історія й звіти")
    await page.wait("document.querySelector('dialog[open]')?.innerText.includes('Історія запусків')")
    await page.click("Закрити історію розсилок")
    for width in (1536, 1024, 768, 390):
        await page.call("Emulation.setDeviceMetricsOverride", width=width, height=1000, deviceScaleFactor=1, mobile=width < 500)
        await asyncio.sleep(.5)
        await no_page_scroll(page, f"dashboard {width}")
        await page.evaluate("document.querySelector('[data-chart=outcomes]').scrollIntoView()")
        await asyncio.sleep(.2)
        await page.capture(f"dashboard-{width}")
    fixture.sender.assert_not_awaited()


async def exercise_mailing_draft(page, base, fixture):
    await page.call("Page.enable")
    await page.call("Network.enable")
    await page.call("Runtime.enable")
    await page.call("Page.navigate", url=base + "/index.html")
    await page.click("Розсилки в чати")
    await page.fill("Назва кампанії", "Чернетка для синхронізації")
    await page.wait("(state => state && !state.textContent.includes('Незбережені зміни'))"
                    "(document.querySelector('.mailing-profile-state'))")
    await page.contains("Чернетку збережено автоматично.")
    created = (await page.request("chat-mailings/profiles"))[0]
    assert not created["account_ids"] and not created["chat_ids"]
    await page.click("Вибрати акаунти")
    await page.pick_account(2)
    await page.click("Зберегти акаунти")
    await page.click("Групи за посиланням, імпорт і каталог")
    await page.click("Джерело груп для кожного акаунта")
    await page.click("Позначити всі")
    await page.fill("Режим для позначених акаунтів", "existing")
    await page.click("Застосувати до позначених")
    await page.wait("(state => state && !state.textContent.includes('Незбережені зміни'))"
                    "(document.querySelector('.mailing-profile-state'))")
    await page.call("Page.reload", ignoreCache=True)
    await page.click("Розсилки в чати")
    await page.wait("document.querySelector('.mailing-profile-state')?.textContent === 'Чернетка для синхронізації'")
    await page.click("Підготовка груп і членство акаунтів")
    await page.click("Синхронізувати членство акаунтів")
    await page.contains("Членство синхронізовано для акаунтів: 1")
    await page.click("Групи за посиланням, імпорт і каталог")
    await page.fill("За чатами вибраних акаунтів", True)
    await page.fill(f"Fixture {CHAT}", True)
    await page.wait("(state => state && !state.textContent.includes('Незбережені зміни'))"
                    "(document.querySelector('.mailing-profile-state'))")
    profiles = await page.request("chat-mailings/profiles")
    draft = next(row for row in profiles if row["name"] == "Чернетка для синхронізації")
    assert draft["id"] == created["id"] and len(profiles) == 1
    assert draft["account_ids"] == [2] and draft["account_group_sources"] == {"2": "existing"}
    assert draft["chat_ids"] == [CHAT], draft["chat_ids"]
    assert draft["scheduled_at"] is None and not draft["library_materials"]
    await library(page, 0)
    await page.fill("Список текстів, один матеріал у рядку", "\n".join(f"Погоджений текст {i}" for i in range(105)))
    await page.click("Додати тексти")
    one = fixture.db_path.parent / "one.png"
    two = fixture.db_path.parent / "two.png"
    one.write_bytes(png_fixture())
    two.write_bytes(png_fixture(b"\xff\x00\xff"))
    upload = await page.call("Runtime.evaluate", expression="document.querySelector('#mailing-editor input[multiple][type=file]')")
    await page.call("DOM.setFileInputFiles", objectId=upload["result"]["objectId"], files=[str(one), str(two)])
    await page.contains("Бібліотека матеріалів (107)")
    # Щойно доданий матеріал розгорнуто й підсвічено автоматично.
    await page.wait("""[...document.querySelectorAll('details[data-material-id]')].some(panel => panel.open &&
        panel.querySelector('summary').innerText.trim().startsWith('one.png · Зображення · '))""")
    await page.fill("Текст повідомлення", "Підпис до тестового фото")
    await page.fill("Увімкнено", False)
    await page.evaluate("""[...document.querySelectorAll('details[data-material-id] > summary')]
        .find(e => e.innerText.trim().startsWith('one.png · Зображення з підписом · ')).click()""")
    await page.fill("Порядок використання матеріалів", "ab")
    await page.wait("(state => state && !state.textContent.includes('Незбережені зміни'))"
                    "(document.querySelector('.mailing-profile-state'))")
    await page.click("Темп, ліміти й розклад")
    await page.fill_named("Скільки чекати між повідомленнями в одній групі?: хвилини", "18")
    await page.fill("Скільки груп може обробити один акаунт?", "3")
    await page.fill("Скільки повідомлень може надіслати акаунт за день?", "2")
    await page.fill("Коли почати розсилку?", await page.evaluate("new Date(Date.now()+3600000).toISOString().slice(0,16)"))
    await page.click("За графіком")
    await page.fill("Часовий пояс", "Europe/Kyiv")
    await page.wait("(state => state && !state.textContent.includes('Незбережені зміни'))"
                    "(document.querySelector('.mailing-profile-state'))")
    await page.fill_named("Скільки чекати між повідомленнями одного акаунта?: хвилини", "4")
    await page.wait("(state => state && !state.textContent.includes('Незбережені зміни'))"
                    "(document.querySelector('.mailing-profile-state'))")
    expected_pace = await exercise_account_pace(page)
    await page.click("Акаунти")
    await page.click("Розсилки в чати")
    await page.wait(f"""fetch('/api/chat-mailings/profiles/{draft['id']}').then(r=>r.json()).then(
        row => row.account_min_interval_minutes === 4)""")
    await page.click("Статистика")
    await page.click("Ефективність матеріалів")
    await page.contains("Погоджений текст")
    await page.call("Page.navigate", url=base + "/index.html")
    await page.click("Розсилки в чати")
    await page.wait("document.querySelector('.mailing-profile-state')?.textContent === 'Чернетка для синхронізації'")
    # Після повторного відкриття темп відновлюється з SQLite разом із вибраним режимом налаштування.
    await page.click("Темп, ліміти й розклад")
    await page.contains("Індивідуальні налаштування мають 2 з 3 акаунтів")
    await page.contains("Пн, Вт, Ср, Чт, Пт, Сб 09:00–17:30")
    stored = await page.request(f"chat-mailings/profiles/{draft['id']}")
    assert len(stored["library_materials"]) == 107 and stored["material_selection"] == "ab"
    edited = next(item for item in stored["library_materials"] if item["name"] == "one.png")
    assert edited["text"] == "Підпис до тестового фото" and not edited["enabled"]
    assert (stored["min_interval_minutes"], stored["account_min_interval_minutes"],
            stored["max_groups_per_account"], stored["daily_posts_per_account"]) == (18, 4, 3, 2)
    assert (stored["min_interval_seconds"], stored["account_min_interval_seconds"]) == (1080, 240)
    assert stored["account_pace"] == expected_pace, stored["account_pace"]
    assert stored["scheduled_at"] and stored["hours"]["windows"] and not stored["enabled"]
    assert 201 in page.api_statuses and 200 in page.api_statuses, page.api_statuses
    assert not page.exceptions, page.exceptions
    print("Draft Chrome Network:", page.api_statuses, flush=True)
    fixture.sender.assert_not_awaited()
    return stored


async def exercise_account_pace(page):
    """Темп акаунтів: вибрані та індивідуальні налаштування, копіювання й повернення до загальних."""
    saved = ("(state => state && !state.textContent.includes('Незбережені зміни'))"
             "(document.querySelector('.mailing-profile-state'))")
    await page.click("Вибрати акаунти")
    await page.pick_account(3)
    await page.pick_account(4)
    await page.click("Зберегти акаунти")
    await page.click("Для вибраних акаунтів")
    await page.contains("Індивідуальні налаштування мають 0 з 3 акаунтів")
    await page.fill("Пошук акаунта", "Recruiter 3")
    await page.click("Вибрати всі акаунти")
    await page.contains("Вибрано акаунтів 1")
    await page.fill("Пошук акаунта", "")
    await page.click("Вибрати всі акаунти")
    await page.contains("Вибрано акаунтів 3")
    await page.click("Зняти вибір акаунтів")
    await page.contains("Вибрано акаунтів 0")
    await page.fill_named("Вибрати Recruiter 3", True)
    await page.fill_named("Вибрати Recruiter 4", True)
    await page.contains("Вибрано акаунтів 2")
    await page.fill("Власний інтервал між групами", True)
    await page.fill_named("Власний інтервал акаунта: години", "1")
    await page.fill_named("Власний інтервал акаунта: хвилини", "30")
    await page.fill_named("Власний інтервал акаунта: секунди", "15")
    await page.fill("Власний максимум груп", "5")
    await page.fill("Власний добовий ліміт публікацій", "7")
    await page.click("Застосувати до вибраних (2)")
    await page.contains("Індивідуальні налаштування мають 2 з 3 акаунтів")
    await page.contains("1 год 30 хв 15 с")
    await page.call("Emulation.setDeviceMetricsOverride", width=1536, height=1000, deviceScaleFactor=1, mobile=False)
    await page.evaluate("document.querySelector('.mailing-pace-table').scrollIntoView({block: 'start'})")
    await page.capture("12-account-pace-selected")
    await page.call("Emulation.clearDeviceMetricsOverride")
    await page.fill_named("Вибрати Recruiter 3", False)
    await page.fill_named("Вибрати Recruiter 4", False)
    await page.fill_named("Вибрати Recruiter 2", True)
    await page.fill("Скопіювати налаштування акаунта", "3")
    await page.click("Копіювати до вибраних")
    await page.contains("Індивідуальні налаштування мають 3 з 3 акаунтів")
    await page.click("Редагувати темп Recruiter 4")
    await page.contains("Recruiter 4 · індивідуальні налаштування")
    await page.fill("Власний робочий графік", True)
    # Графік кампанії теж має дні тижня й години, тому дії обмежено графіком акаунта.
    scope = ("[...document.querySelectorAll('fieldset')].find(e => "
             "e.querySelector('legend')?.textContent === 'Робочий графік акаунта')")
    await page.wait(f"Boolean({scope}?.querySelector('input[type=time]'))")
    await page.evaluate(f"""(() => {{
      const box = {scope};
      const saturday = [...box.querySelectorAll('label')].find(e => e.textContent.trim() === 'Сб').querySelector('input');
      if (!saturday.checked) saturday.click();
    }})()""")
    await page.evaluate(f"""(() => {{
      const box = {scope};
      const end = [...box.querySelectorAll('label')].find(e => e.textContent.trim().startsWith('Кінець дня')).querySelector('input');
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set.call(end, '17:30');
      end.dispatchEvent(new Event('input', {{ bubbles: true }}));
    }})()""")
    await page.evaluate(f"[...({scope}).querySelectorAll('button')].find(e => e.textContent.trim() === 'Застосувати дні й години').click()")
    await page.contains("Пн, Вт, Ср, Чт, Пт, Сб 09:00–17:30")
    await page.click("Повернути Recruiter 3 до загальних налаштувань")
    await page.contains("Індивідуальні налаштування мають 2 з 3 акаунтів")
    await page.wait(saved)
    await page.evaluate("document.querySelector('.mailing-pace-table').scrollIntoView({block: 'start'})")
    await page.capture("13-account-pace-single-narrow")
    await page.call("Emulation.setDeviceMetricsOverride", width=1536, height=1000, deviceScaleFactor=1, mobile=False)
    await page.evaluate("document.querySelector('.mailing-pace-table').scrollIntoView({block: 'start'})")
    await page.capture("14-account-pace-single")
    await page.call("Emulation.clearDeviceMetricsOverride")
    shared = {"interval_seconds": 5415, "hours": None, "max_groups": 5, "daily_posts": 7}
    return {"2": shared, "4": {**shared, "hours": {"timezone": "Europe/Kyiv", "windows": [
        {"weekday": day, "start": "09:00", "end": "17:30"} for day in range(6)]}}}


async def exercise_mailing_bulk(page, base, fixture, client):
    async with fixture.sessions() as db:
        db.add_all(TelegramChat(
            telegram_chat_id=-100000010000 - index,
            title=f"{'Вибір' if index < 22 else 'Інша група'} {index:03d}",
            chat_type="group",
            observed_at=fixture.aware_now().replace(tzinfo=None),
        ) for index in range(105))
        db.add_all(TelegramChat(telegram_chat_id=identity, title=f"Вибір {kind}", chat_type=kind,
                               observed_at=fixture.aware_now().replace(tzinfo=None))
                   for identity, kind in ((-100000099901, "channel"), (99002, "service"), (99003, "private")))
        await db.commit()
    for chat_id in (-100000010000, -100000010021):
        policy = await fixture.request(client, "PUT", f"/publication-sources/{chat_id}",
                                       base="/api", json=fixture.policy_data)
        await fixture.request(client, "PUT", f"/sources/{chat_id}/approval", json={
            "enabled": True, "rules_reviewed_at": policy["updated_at"],
        })
    await page.call("Page.navigate", url=base + "/index.html")
    await page.click("Розсилки в чати")
    await page.click("Групи за посиланням, імпорт і каталог")
    await page.click("Вибір груп, пошук і правила")
    await page.fill("Пошук джерел", "Вибір")
    await page.click("Вибрати всі за фільтром")
    await page.contains("Вибрано груп 22 / 100")
    await page.click("Наступна")
    await page.wait("""[...document.querySelectorAll('#mailing-catalog label')].some(label =>
        label.innerText.trim() === 'Вибір 021' && label.querySelector('input')?.checked)""")
    await page.click("Зняти весь вибір")
    await page.contains("Вибрано груп 0 / 100")
    await page.click("Вибрати всі погоджені")
    await page.contains("Вибрано груп 2 / 100")
    await page.fill("Тип джерела", "selected")
    await page.contains("Вибір 000")
    await page.contains("Вибір 021")
    await page.click("Зняти весь вибір")
    await page.click("Вибрати всі")
    await page.contains("Вибрано груп 100 / 100")
    await page.contains("Понад ліміт — 6")
    # Гілки форумних груп: однозначна гілка погодженої групи підтверджується однією дією, неоднозначна — ні.
    from sqlalchemy import update
    from models import TelegramChatTopic
    async with fixture.sessions() as db:
        observed = fixture.aware_now().replace(tzinfo=None)
        await db.execute(update(TelegramChat).where(TelegramChat.telegram_chat_id.in_((-100000010000, -100000010021)))
                         .values(forum=True, chat_type="supergroup"))
        db.add_all(TelegramChatTopic(chat_id=chat_id, topic_id=topic_id, title=title, observed_at=observed)
                   for chat_id, topic_id, title in ((-100000010000, 1, "General"), (-100000010000, 4, "Вакансії"),
                                                    (-100000010000, 6, "Spam"), (-100000010021, 2, "Робота"),
                                                    (-100000010021, 3, "Job offers")))
        await db.commit()
    await page.click("Зняти весь вибір")
    await page.click("Вибрати всі погоджені")
    await page.contains("Форумних груп — 2. Гілку підтверджено — 0. Однозначна пропозиція — 1. Потребують рішення — 1.")
    await page.click("Запропоновані гілки (1)")
    await page.contains("Вибір 000 › Вакансії · ID 4")
    await page.click("Підтвердити запропоновані гілки (1)")
    await page.contains("Гілки підтверджено — 1. Потребують рішення — 1.")
    assert (await page.request("chat-mailings/sources/-100000010000/topic"))["confirmed"] == 4
    assert (await page.request("chat-mailings/sources/-100000010021/topic"))["confirmed"] is None
    await page.contains("Форумних груп — 2. Гілку підтверджено — 1. Однозначна пропозиція — 0. Потребують рішення — 1.")
    assert not await page.request("chat-mailings/profiles")
    assert not await page.request("chat-mailings/runs")
    fixture.sender.assert_not_awaited()


async def no_page_scroll(page, stage):
    """Сторінка не прокручується горизонтально; у разі помилки названо елементи, що виходять за край."""
    wide = await page.evaluate("""(() => {
      const width = document.documentElement.clientWidth;
      if (document.documentElement.scrollWidth <= width + 1) return [];
      return [document.documentElement.scrollWidth + '/' + width, ...[...document.querySelectorAll('body *')]
        .filter(node => node.getBoundingClientRect().right > width + 1)
        .slice(0, 12).map(node => node.tagName + '.' + node.className + ' ' + Math.round(node.getBoundingClientRect().right))];
    })()""")
    assert not wide, (stage, wide)


async def exercise_mailing_campaign(page, base, fixture, client):
    """Вкладка «Кампанія»: групи за акаунтами, причини недоступності, копія матеріалу, графік і вузький екран."""
    from sqlalchemy import update
    from models import TelegramAccount, TelegramAccountChat, TelegramChatTopic
    await fixture.approve(client)
    now = fixture.aware_now().replace(tzinfo=None)
    good, muted, pending, forum = (-100000030000 - index for index in range(4))
    async with fixture.sessions() as db:
        db.add_all(TelegramChat(telegram_chat_id=chat, title=title, chat_type="supergroup", observed_at=now, forum=chat == forum)
                   for chat, title in ((good, "Робота Варшава"), (muted, "Лише читання"), (pending, "Без погодження"), (forum, "Форум вакансій")))
        await db.flush()
        db.add_all(TelegramAccountChat(account_id=account, telegram_chat_id=chat, active=True, last_seen_at=now,
                                       rights={"can_read": True, "can_send_text": chat != muted, "can_send_photos": True})
                   for account, chat in ((1, good), (1, muted), (1, pending), (2, good), (2, forum)))
        db.add_all(TelegramChatTopic(chat_id=forum, topic_id=number, title=title, observed_at=now)
                   for number, title in ((1, "General"), (4, "Вакансії")))
        await db.commit()
    for chat_id in (good, muted, forum):
        policy = await fixture.request(client, "PUT", f"/publication-sources/{chat_id}", base="/api", json=fixture.policy_data)
        await fixture.request(client, "PUT", f"/sources/{chat_id}/approval", json={"enabled": True, "rules_reviewed_at": policy["updated_at"]})
    saved = ("(state => state && !state.textContent.includes('Незбережені зміни'))(document.querySelector('.mailing-profile-state'))")
    await page.call("Page.enable")
    await page.call("Runtime.enable")
    await page.call("Emulation.setDeviceMetricsOverride", width=1536, height=1000, deviceScaleFactor=1, mobile=False)
    await page.call("Page.navigate", url=base + "/index.html")
    await page.click("Розсилки в чати")
    await page.contains("Виберіть акаунти, щоб побачити їхні групи.")
    reason = "[...document.querySelectorAll('button')].find(e => e.innerText.trim() === {}).dataset.disabledReason"
    # Оновлення груп не залежить від кампанії: кнопка доступна ще до вибору акаунтів.
    refresh = "[...document.querySelectorAll('button')].find(e => e.innerText.trim() === 'Оновити групи всіх акаунтів')"
    await page.wait(f"{refresh}?.disabled === false")
    # Вибір акаунтів просто у вкладці: пошук, стан і кількість груп.
    await page.fill_named("Пошук акаунта за назвою", "Recruiter 1")
    row = "[...document.querySelectorAll('#mailing-step-accounts li')].find(e => e.querySelector('strong').textContent === '{}')"
    await page.wait(f"{row.format('Recruiter 1')}?.innerText.includes('груп: ')")
    await page.evaluate(f"{row.format('Recruiter 1')}.querySelector('input').click()")
    await page.fill_named("Пошук акаунта за назвою", "")
    await page.wait(f"Boolean({row.format('Recruiter 2')})")
    await page.evaluate(f"{row.format('Recruiter 2')}.querySelector('input').click()")
    await page.contains("Вибрано 2 із 101")
    # Групи згорнуто за акаунтами; розгорнутий список показує права й причини.
    await page.wait("document.querySelectorAll('[data-account-groups]').length === 2")
    assert not await page.evaluate("document.querySelectorAll('[data-group]').length")
    await page.click("Групи: Recruiter 1")
    for text in ("Робота Варшава", "акаунт не може писати в групі", "групу не погоджено", "може писати", "учасник"):
        await page.contains(text)
    await page.click("Вибрати доступні: Recruiter 1")
    listed = "[...document.querySelectorAll('[data-account-groups=\"Recruiter 1\"] [data-group] input:checked')].map(e => Number(e.closest('[data-group]').dataset.group))"
    await page.wait(f"{listed}.includes({good})")
    chosen = await page.evaluate(listed)
    assert muted not in chosen and pending not in chosen, chosen
    await page.click("Групи: Recruiter 2")
    await page.contains("підтвердьте гілку форуму")
    await page.capture("campaign-1536")
    await no_page_scroll(page, "1536")
    await page.fill_named("Пошук групи за назвою", "форум")
    await page.wait("document.querySelectorAll('[data-group]').length === 1")
    await page.fill_named("Група Форум вакансій", True)
    await page.fill_named("Пошук групи за назвою", "")
    await page.click("Підтвердити запропоновані гілки (1)")
    await page.contains("Гілки підтверджено — 1.")
    await page.fill_named("Показати групи", "blocked")
    await page.wait("![...document.querySelectorAll('[data-group]')].some(e => e.innerText.includes('Форум вакансій'))")
    await page.contains("Лише читання")
    await page.fill_named("Показати групи", "all")
    await page.click("Групи: Recruiter 1")
    await page.click("Правила групи Без погодження")
    await page.contains("Рекламні публікації не погоджено")
    await page.click("Правила групи Без погодження")
    # Оновлення груп усіх акаунтів лише читає діалоги підмінним клієнтом і не змінює вибрані групи кампанії.
    await page.fill("Назва кампанії", "Нова вкладка")
    await page.wait(saved)
    selected = await page.evaluate("document.querySelector('.mailing-list-tools [aria-live]').textContent")
    # Сто з гаком акаунтів фікстури з паузою між ними не вмістяться в час сценарію: лишаємо підключеними перші три.
    async with fixture.sessions() as db:
        await db.execute(update(TelegramAccount).where(TelegramAccount.id > 3).values(enabled=False))
        await db.commit()
    await page.click("Розсилки в чати")
    await page.wait(f"{refresh}?.disabled === false")
    before = await page.request("chat-mailings/profiles")
    connected = await page.evaluate("fetch('/api/accounts').then(r => r.json()).then(rows => rows.filter(a => a.status === 'connected' && a.enabled !== false).length)")
    await page.click("Оновити групи всіх акаунтів")
    await page.wait(f"document.querySelector('.mailing-refresh-head')?.innerText.includes('Перевірено {connected} із {connected}')")
    await page.contains("Оновлення завершено.")
    await page.wait("document.querySelectorAll('[data-refresh-account]').length > 0")
    # Кожен оновлений акаунт показує час оновлення й нову кількість груп (підмінний клієнт повертає одну групу).
    await page.wait("""(rows => rows.length === 3 && rows.every(row => row.cells[2].innerText !== 'Ще не оновлювалося' && row.cells[1].innerText === '1'))(
        [...document.querySelectorAll('[data-refresh-account]')].filter(row => row.cells[3].innerText === 'Оновлено'))""")
    await page.evaluate("document.querySelector('.mailing-refresh').scrollIntoView()")
    await page.capture("group-refresh")
    after = await page.request("chat-mailings/profiles")
    assert [row["chat_ids"] for row in after] == [row["chat_ids"] for row in before], (before, after)
    assert await page.evaluate("document.querySelector('.mailing-list-tools [aria-live]').textContent") == selected
    async with fixture.sessions() as db:
        await db.execute(update(TelegramAccount).where(TelegramAccount.id > 3).values(enabled=True))
        await db.commit()
    # Група, з якої акаунт вийшов, лишається в кампанії з причиною.
    await page.contains("Поза вибраними акаунтами")
    async with fixture.sessions() as db:
        await db.execute(update(TelegramAccountChat).where(TelegramAccountChat.telegram_chat_id == good).values(active=True))
        await db.commit()
    # Матеріал: створення, попередній перегляд і копія без підтвердженої актуальності.
    await page.click("Створити матеріал")
    await page.fill("Назва матеріалу", "Водій")
    await page.fill("Текст повідомлення", "Шукаємо водія сьогодні")
    await page.click("Дублювати")
    await page.contains("Водій (копія)")
    await page.contains("Бібліотека матеріалів (2)")
    # Графік: дні й години без окремої кнопки застосування.
    await page.click("За графіком")
    await page.click("Сб")
    await page.fill_named("Кінець роботи", "20:30")
    await page.fill_named("Скільки чекати між повідомленнями одного акаунта?: години", "1")
    await page.fill_named("Скільки чекати між повідомленнями одного акаунта?: секунди", "5")
    await page.wait(saved)
    row = (await page.request("chat-mailings/profiles"))[0]
    assert row["account_ids"] == [1, 2] and forum in row["chat_ids"] and good in row["chat_ids"], row["chat_ids"]
    assert len(row["library_materials"]) == 2 and len({item["id"] for item in row["library_materials"]}) == 2
    assert {item["text"] for item in row["library_materials"]} == {"Шукаємо водія сьогодні"}
    assert row["account_min_interval_seconds"] == 3605, row["account_min_interval_seconds"]
    assert [item["weekday"] for item in row["hours"]["windows"]] == [0, 1, 2, 3, 4, 5]
    assert {(item["start"], item["end"]) for item in row["hours"]["windows"]} == {("09:00", "20:30")}
    await page.contains("Вкажіть майбутній час публікації")
    for name, block in (("campaign-materials", "mailing-editor"), ("campaign-launch", "mailing-control")):
        await page.evaluate(f"document.getElementById('{block}').scrollIntoView()")
        await page.capture(name)
    # Перехід між вкладками не скидає стан; вузькі екрани без горизонтального прокручування сторінки.
    for tab in ("Стан акаунтів", "Поточна розсилка", "Кампанія"):
        await page.click(tab)
        await page.wait(f"document.querySelector('[role=tab][aria-selected=true]').innerText.trim() === '{tab}'")
    for width in (1024, 768, 390):
        await page.call("Emulation.setDeviceMetricsOverride", width=width, height=900, deviceScaleFactor=1, mobile=width < 500)
        for tab in ("Стан акаунтів", "Поточна розсилка", "Статистика", "Кампанія"):
            await page.click(tab)
            await page.wait(f"document.querySelector('[role=tab][aria-selected=true]').innerText.trim() === '{tab}'")
            await no_page_scroll(page, f"{width} · {tab}")
        for block in ("mailing-campaign", "mailing-sources", "mailing-editor", "mailing-schedule"):
            await page.evaluate(f"document.getElementById('{block}').scrollIntoView()")
            await page.capture(f"campaign-{width}-{block}")
    assert not page.exceptions, page.exceptions
    assert not await page.request("chat-mailings/runs")
    fixture.sender.assert_not_awaited()
    # Акаунт, якого вже немає в GramGPT, не блокує збереження назавжди: його видно й можна прибрати.
    with closing(sqlite3.connect(fixture.db_path)) as db, db:
        options = json.loads(db.execute("SELECT options FROM mailing_profiles WHERE id=?", (row["id"],)).fetchone()[0])
        db.execute("UPDATE mailing_profiles SET options=? WHERE id=?", (json.dumps({**options, "account_ids": [1, 2, 999]}), row["id"]))
    await page.call("Page.reload")
    await page.click("Розсилки в чати")
    await page.contains("Акаунтів кампанії вже немає у GramGPT: 1 (ID 999).")
    # Правка не надсилає запит, який сервер відхилить (422), і збереже зміни після прибирання акаунта.
    await page.evaluate("""(() => { window.profileWrites = 0; const send = window.fetch;
      window.fetch = (url, options) => { if (options?.method === 'PUT' && String(url).includes('/profiles/')) window.profileWrites++;
        return send(url, options) } })()""")
    await page.fill("Назва кампанії", "Після видалення")
    await page.wait("document.querySelector('.mailing-profile-state')?.textContent.includes('Незбережені зміни')")
    await asyncio.sleep(2.5)
    assert await page.evaluate("window.profileWrites") == 0
    await page.wait(f"{refresh}?.disabled === false")  # оновлення груп не потребує збереження кампанії
    await page.click("Прибрати з кампанії")
    await page.wait(f"""fetch('/api/chat-mailings/profiles/{row['id']}').then(r => r.json()).then(
        value => JSON.stringify(value.account_ids) === '[1,2]' && value.name === 'Після видалення')""")
    await page.wait(saved)
    print("Chrome: campaign tab, account group tree, reasons, topics, duplicate material, schedule, narrow widths.", flush=True)


async def exercise_mailing_run(page, base, fixture, client):
    """Вкладка «Поточна розсилка»: заголовок, показники, акаунти, журнали та оновлення без перезавантаження."""
    from datetime import timedelta
    from sqlalchemy import update
    from mailing_models import MailingAssignment, MailingPublicationMaterial, MailingRun, MailingSlot
    from models import PublicationPlan
    await fixture.approve(client)
    await fixture.request(client, "PUT", "/coordinator/automation", base="/api", json={"enabled": True})
    _, run = await fixture.live(client, account_ids=[1, 2])
    now = fixture.aware_now().replace(tzinfo=None)
    # Стан -> (акаунт, спроба, причина): усі варіанти, які розрізняє журнал.
    cases = [("published", 1, True, None), ("published", 1, True, None), ("failed", 1, True, "slow_mode"),
             ("failed", 2, False, "not_sent_expired"), ("failed", 2, False, None), ("review", 2, True, "unknown_outcome"),
             ("processing", 1, True, None), ("planned", 1, False, None)]
    async with fixture.sessions() as db:
        plan, slot = await db.scalar(select(PublicationPlan)), await db.scalar(select(MailingSlot))
        plan_values = {column.key: getattr(plan, column.key) for column in PublicationPlan.__table__.columns}
        slot_values = {column.key: getattr(slot, column.key) for column in MailingSlot.__table__.columns}
        for index, (status, account, attempted, reason) in enumerate(cases):
            chat = -100000050000 - index
            db.add(TelegramChat(telegram_chat_id=chat, title=f"Група {index + 1}", chat_type="supergroup", observed_at=now))
            await db.flush()
            moment = now - timedelta(minutes=9 - index)
            item = PublicationPlan(**{**plan_values, "id": None, "chat_id": chat, "status": status, "dry_run": False,
                                      "account_id": account if attempted else None, "started_at": moment if attempted else None,
                                      "scheduled_at": now + timedelta(hours=1) if status == "planned" else moment,
                                      "finished_at": None if status in ("planned", "processing") else moment})
            db.add(item)
            await db.flush()
            db.add(MailingSlot(**{**slot_values, "plan_id": item.id, "failure_reason": reason, "expires_at": now + timedelta(hours=3)}))
            db.add(MailingAssignment(run_id=run["id"], chat_id=chat, account_id=account, created_at=now))
            await db.flush()
            if status == "processing":
                db.add(MailingPublicationMaterial(plan_id=item.id, material_id="a" * 32, name="Водій", body="x", format="text"))
                processing = item.id
        await db.execute(update(PublicationPlan).where(PublicationPlan.id == plan.id).values(status="cancelled", finished_at=now))
        await db.commit()
    await page.call("Page.enable")
    await page.call("Runtime.enable")
    await page.call("Emulation.setDeviceMetricsOverride", width=1536, height=1000, deviceScaleFactor=1, mobile=False)
    await page.call("Page.navigate", url=base + "/index.html")
    await page.click("Розсилки в чати")
    await page.contains("Збережені кампанії")
    await page.click("Поточна розсилка")
    fact = "document.querySelector('[data-run-fact=\"{}\"] dd')?.innerText.trim()"
    await page.wait(f"{fact.format('processed')} === '7 із 9'")
    await page.wait("document.querySelector('.mailing-run-progress strong').textContent === '77%'")
    assert await page.evaluate(fact.format("name")) == "Fixture" and await page.evaluate(fact.format("run")) == f"#{run['id']}"
    assert await page.evaluate(fact.format("state")) == "Виконується"
    before = await page.evaluate(fact.format("elapsed"))
    await page.wait(f"{fact.format('elapsed')} !== {json.dumps(before)}")
    await page.contains("Координатор зупинено: завдання не виконуються.")
    count = "document.querySelector('.mailing-state-cards [data-kind=\"{}\"] strong').textContent"
    for kind, value in (("published", 2), ("queued", 2), ("failed", 1), ("skipped", 2), ("review", 1), ("cancelled", 1)):
        assert await page.evaluate(count.format(kind)) == str(value), kind
    cells = "[...document.querySelector('[data-run-account=\"{}\"]').cells].map(cell => cell.innerText.trim())"
    row = await page.evaluate(cells.format(1))
    assert row[:7] == ["Recruiter 1", "Публікує", "Група 7", "Водій", "2", "2", "1"] and row[7].startswith("Група 8\n"), row
    row = await page.evaluate(cells.format(2))
    assert row[1:6] == ["Потребує звірки", "—", "—", "0", "0"] and row[7] == "—" and "пропущено 2" in row[6], row
    for text in ("Не надсилалося: час публікації минув без спроби надсилання", "Невідомо: причину не збережено"):
        await page.contains(text)
    await page.capture("run-overview")
    # Картка фільтрує журнал; акаунт у таблиці відкриває свій розділ.
    shown = "[...document.querySelectorAll('[data-plan-id]')].filter(e => e.closest('details').open).length"
    await page.evaluate("document.querySelector('.mailing-state-cards [data-kind=skipped]').click()")
    await page.wait("document.querySelectorAll('[data-journal-account]').length === 1")
    await page.click("Розгорнути всі")
    await page.wait(f"{shown} === 2")
    await page.click("Згорнути всі")
    await page.evaluate("document.querySelector('[data-run-account=\"1\"]').cells[4].click()")
    await page.wait("document.querySelector('[data-journal-id=\"1\"]').open && document.querySelectorAll('[data-journal-account]').length === 2")
    await page.contains("Повільний режим Telegram (Slow Mode)")
    # Нові дані сервера з'являються без перезавантаження сторінки.
    async with fixture.sessions() as db:
        await db.execute(update(PublicationPlan).where(PublicationPlan.id == processing).values(status="published", finished_at=now))
        await db.commit()
    await page.wait(f"{fact.format('processed')} === '8 із 9' && {count.format('published')} === '3'")
    assert (await page.evaluate(cells.format(1)))[1:4] == ["Очікує", "—", "—"]
    # Під час паузи точний час наступної дії невідомий: графік зсунеться.
    await page.click("Пауза кампанії")
    await page.wait(f"{cells.format(1)}[7].includes('Час невідомий')")
    await page.wait(f"{fact.format('state')} === 'На паузі'")
    await page.click("Продовжити кампанію")
    await page.contains("Кампанію відновлено.")
    await page.click("Зупинити кампанію")
    await page.wait(f"{fact.format('state')} === 'Зупинено' && {fact.format('processed')} === '9 із 9'")
    assert await page.evaluate(count.format("cancelled")) == "2"
    async with fixture.sessions() as db:
        assert (await db.get(MailingRun, run["id"])).status == "stopped"
    for width in (1024, 768, 390):
        await page.call("Emulation.setDeviceMetricsOverride", width=width, height=900, deviceScaleFactor=1, mobile=width < 500)
        await no_page_scroll(page, f"run {width}")
        await page.evaluate("window.scrollTo(0, 0)")
        await page.capture(f"run-{width}")
    assert not page.exceptions, page.exceptions
    fixture.sender.assert_not_awaited()
    print("Chrome: run header, counters, account table, journal filters, live update and controls.", flush=True)


async def exercise_mailing_accounts(page, base, fixture, client):
    """Вкладка «Стан акаунтів»: картки, таблиця, фільтри, деталі та оновлення через підмінний @SpamBot."""
    from datetime import timedelta
    from unittest.mock import AsyncMock, patch
    from sqlalchemy import delete, update
    from account_antispam import record_antispam
    from mailing_models import MailingSlot
    from models import CoordinatorRestriction, PublicationPlan, TelegramAccount, TelegramAccountChat, TelegramChatSyncState
    await fixture.approve(client)
    now = fixture.aware_now().replace(tzinfo=None)
    until = now + timedelta(days=9)
    muted = -100000040001
    async with fixture.sessions() as db:
        await db.execute(delete(TelegramAccount).where(TelegramAccount.id > 6))
        await db.execute(update(TelegramAccount).where(TelegramAccount.id == 5).values(status="not_connected"))
        db.add(TelegramChat(telegram_chat_id=muted, title="Лише читання", chat_type="supergroup", observed_at=now))
        await db.flush()
        db.add(TelegramAccountChat(account_id=1, telegram_chat_id=muted, active=True, last_seen_at=now,
                                   rights={"can_read": True, "can_send_text": False, "can_send_photos": True}))
        db.add(TelegramChatSyncState(account_id=1, started_at=now, last_synced_at=now))
        await record_antispam(db, 1, "clear", "spambot", now=now)
        await record_antispam(db, 2, "spam_block", "spambot", until=until, reason="user_reports", now=now)
        await record_antispam(db, 3, "clear", "spambot", now=now)
        await record_antispam(db, 4, "spam_block", "spambot", now=now)
        db.add(CoordinatorRestriction(scope="account", subject_id=3, operation="", reason="rate_limit", retry_at=now + timedelta(hours=2)))
        await db.commit()
    await fixture.request(client, "PUT", "/coordinator/automation", base="/api", json={"enabled": True})
    await fixture.live(client, account_ids=[1])
    async with fixture.sessions() as db:
        plan, slot = await db.scalar(select(PublicationPlan)), await db.scalar(select(MailingSlot))
        values = {column.key: getattr(plan, column.key) for column in PublicationPlan.__table__.columns}
        failed = PublicationPlan(**{**values, "id": None, "status": "failed", "dry_run": False, "account_id": 1,
                                    "started_at": now, "finished_at": now})
        db.add(failed)
        await db.flush()
        values = {column.key: getattr(slot, column.key) for column in MailingSlot.__table__.columns}
        db.add(MailingSlot(**{**values, "plan_id": failed.id, "failure_reason": "slow_mode"}))
        await db.execute(update(PublicationPlan).where(PublicationPlan.id == plan.id).values(
            status="published", dry_run=False, account_id=1, started_at=now, finished_at=now, telegram_message_id=77))
        await db.commit()
    await page.call("Page.enable")
    await page.call("Runtime.enable")
    await page.call("Emulation.setDeviceMetricsOverride", width=1536, height=1000, deviceScaleFactor=1, mobile=False)
    await page.call("Page.navigate", url=base + "/index.html")
    await page.click("Розсилки в чати")
    await page.contains("Збережені кампанії")
    await page.click("Стан акаунтів")
    count = "document.querySelector('.mailing-state-cards [data-kind=\"{}\"] strong').textContent"
    for kind, value in (("all", 6), ("connected", 5), ("clear", 1), ("limited", 1), ("spam", 2), ("unavailable", 1), ("unknown", 1)):
        await page.wait(f"{count.format(kind)} === '{value}'")
    cells = "[...document.querySelector('[data-account-row=\"{}\"]').cells].map(cell => cell.innerText.trim())"
    await page.wait(f"{cells.format(1)}[7] === '1'")
    row = await page.evaluate(cells.format(1))
    assert len(row) == 11 and row[1:4] == ["Підключений", "Без обмежень\nобмеження в групах: 1", "—"], row
    assert row[4] == "2" and row[6:10] == ["1", "1", "1", "Без завдань"], row
    row = await page.evaluate(cells.format(2))
    assert row[2] == "SpamBlock" and str(until.year) in row[3], row
    assert (await page.evaluate(cells.format(3)))[2] == "FloodWait"
    assert (await page.evaluate(cells.format(4)))[2:4] == ["SpamBlock", "Невідомо"], "невідомий час не вигадується"
    assert (await page.evaluate(cells.format(5)))[1:3] == ["Не підключений", "Невідомо"]
    row = await page.evaluate(cells.format(6))
    assert row[2] == "Не перевірено" and row[10] == "Ще не оновлювався", row
    colour = "getComputedStyle(document.querySelector('[data-account-row=\"{}\"]').cells[2].querySelector('.mailing-tone')).color"
    assert [await page.evaluate(colour.format(item)) for item in (1, 3, 2, 6)] == [
        "rgb(129, 216, 208)", "rgb(250, 204, 21)", "rgb(248, 113, 113)", "rgb(156, 163, 175)"]
    await page.capture("accounts-state-table")
    # Картка, пошук і фільтри звужують той самий список.
    rows = "[...document.querySelectorAll('[data-account-row]')].map(row => Number(row.dataset.accountRow))"
    await page.evaluate("document.querySelector('.mailing-state-cards [data-kind=spam]').click()")
    await page.wait(f"JSON.stringify({rows}) === '[2,4]'")
    await page.fill_named("Пошук у стані акаунтів", "Recruiter 4")
    await page.wait(f"JSON.stringify({rows}) === '[4]'")
    await page.fill_named("Стан акаунта", "all")
    await page.fill_named("Пошук у стані акаунтів", "")
    await page.fill_named("Дія та помилки", "failed")
    await page.wait(f"JSON.stringify({rows}) === '[1]'")
    await page.fill_named("Дія та помилки", "all")
    # Деталі: групи з правами, причини помилок, обмеження та історія.
    await page.evaluate("document.querySelector('[data-account-row=\"1\"]').cells[6].click()")
    details = "document.getElementById('mailing-account-details')"
    for text in ("Лише читання", "акаунт не може писати в групі", "Повільний режим Telegram (Slow Mode)",
                 "Опубліковано, очікує перевірки", "@SpamBot"):
        await page.wait(f"{details}?.innerText.includes({json.dumps(text)})")
    assert await page.evaluate("document.querySelectorAll('[data-account-group]').length") == 2
    await page.fill_named("Доступність груп", "available")
    await page.wait("document.querySelectorAll('[data-account-group]').length === 1")
    await page.fill_named("Стан публікації", "failed")
    await page.contains("Записів: 1")
    await page.capture("accounts-state-details")
    await page.click("Закрити деталі акаунта")
    await page.wait(f"!{details}")
    await page.click("Recruiter 2")
    await page.wait(f"{details}?.innerText.includes('скарги користувачів')")
    await page.click("Історія обмежень")
    await page.wait(f"document.querySelectorAll('#mailing-account-details .mailing-subpanel li').length === 1")
    # Оновлення лише показаних акаунтів через наявну перевірку; Telegram замінено.
    spambot = fixture.enterContext(patch("account_antispam.ask_spambot", AsyncMock(
        return_value="Good news, no limits are currently applied to your account. You're free as a bird!")))
    fixture.enterContext(patch("account_antispam.CHECK_PAUSE", 0))
    await page.fill_named("Стан акаунта", "unknown")
    await page.wait(f"JSON.stringify({rows}) === '[6]'")
    await page.click("Оновити стан акаунтів")
    await page.wait(f"{count.format('unknown')} === '0' && {count.format('clear')} === '2'")
    await page.contains("Останнє оновлення стану: 1 із 1 · без обмежень: 1")
    assert spambot.await_count == 1
    await page.fill_named("Стан акаунта", "all")
    await page.click("Recruiter 1")
    await page.wait("document.querySelectorAll('[data-account-group]').length === 2")
    for width in (1024, 768, 390):
        await page.call("Emulation.setDeviceMetricsOverride", width=width, height=900, deviceScaleFactor=1, mobile=width < 500)
        await no_page_scroll(page, f"accounts {width}")
        await page.capture(f"accounts-state-{width}")
    assert not page.exceptions, page.exceptions
    fixture.sender.assert_not_awaited()
    print("Chrome: account state cards, colours, filters, details, history and restricted refresh.", flush=True)


async def exercise_accounts_list(page, base, fixture, client):
    """Загальний список акаунтів: усі акаунти за замовчуванням, видимі фільтри, поява нових акаунтів."""
    from sqlalchemy import delete, update
    from models import TelegramAccount

    rows = "document.querySelectorAll('tr[data-account-id]').length"
    total = ("([...document.querySelectorAll('div')].find(e => e.firstElementChild?.textContent === 'Усього акаунтів')"
             "?.parentElement?.textContent ?? '')")
    disabled = ("[...document.querySelectorAll('dl div')].find(e => e.firstElementChild?.textContent === 'Вимкнені')"
                "?.lastElementChild.textContent")
    await page.call("Page.enable")  # Підтвердження window.confirm приймає обробник діалогів.
    await page.call("Emulation.setDeviceMetricsOverride", width=1536, height=1000, deviceScaleFactor=1, mobile=False)
    await page.call("Page.navigate", url=base + "/index.html")
    await page.click("Акаунти")
    folder = await page.evaluate("fetch('/api/account-folders', {method: 'POST', headers: {'Content-Type': 'application/json'},"
                                 " body: JSON.stringify({name: 'Архів'})}).then(r => r.json())")
    # Фільтри, збережені попередніми версіями в браузері, більше не приховують акаунти після перезапуску.
    await page.evaluate(f"""(() => {{
      localStorage.setItem('gramgpt.accounts.folder', JSON.stringify('{folder["id"]}'))
      localStorage.setItem('gramgpt.accounts.antispam', JSON.stringify('clear'))
      localStorage.setItem('gramgpt.accounts.role', JSON.stringify('monitoring'))
      localStorage.setItem('gramgpt.accounts.activity', JSON.stringify('disabled'))
      return true
    }})()""")
    await page.call("Page.reload")
    await page.click("Акаунти")
    await page.wait(f"{rows} === 101")
    await page.contains("Показано 101 із 101 акаунтів")
    assert await page.evaluate("!document.querySelector('[data-active-filters]') && "
                               "document.querySelector('[data-folder][aria-selected=true]')?.dataset.folder === 'all'")
    await page.wait(f"{total}.includes('Усього акаунтів101')")
    assert await page.evaluate("[...document.querySelectorAll('button')].find(b => b.textContent === 'Скинути всі фільтри')?.disabled === true")

    # Активні фільтри помітні: виділене поле, перелік умов і кнопка скидання.
    await page.fill("Антиспам-статус", "clear")
    await page.fill("Активність", "disabled")
    await page.wait("document.querySelector('[data-active-filters]')?.textContent.includes('Активність — Вимкнені')")
    assert await page.evaluate("document.querySelectorAll('select[data-active=true]').length === 2")
    await page.contains("Немає акаунтів за цими фільтрами.")
    await page.capture("accounts-filters-active")
    await page.click("Показати всі акаунти")
    await page.wait(f"{rows} === 101 && !document.querySelector('[data-active-filters]')")
    assert await page.evaluate("document.querySelectorAll('select[data-active=true]').length === 0")
    await page.click("Архів (0)")
    await page.wait(f"{rows} === 0 && document.querySelector('[data-active-filters]')?.textContent.includes('Папка — Архів')")
    await page.click("Скинути всі фільтри")
    await page.wait(f"{rows} === 101 && document.querySelector('[data-folder][aria-selected=true]')?.dataset.folder === 'all'")

    # Перехід між розділами зберігає вибір у межах сеансу, але фільтр лишається помітним.
    await page.fill("Роль", "monitoring")
    await page.click("Головна")
    await page.click("Акаунти")
    await page.wait("document.querySelector('[data-active-filters]')?.textContent.includes('Роль — ')")

    # Додавання акаунта під активними фільтрами: фільтри скидаються, новий рядок видно одразу.
    await page.click("Архів (0)")
    await page.wait(f"{rows} === 0")
    await page.click("Додати акаунт")
    await page.fill("Назва акаунта", "Новий акаунт")
    await page.fill("Номер телефону", "+48000000777")
    await page.click("Зберегти акаунт")
    await page.wait("Boolean([...document.querySelectorAll('tr[data-account-id]')].find(r => r.textContent.includes('Новий акаунт')))")
    await page.wait(f"{rows} === 102 && !document.querySelector('[data-active-filters]')")
    await page.contains("Усі акаунти (102)")
    await page.contains("Показано 102 із 102 акаунтів")
    await page.wait(f"{total}.includes('Усього акаунтів102')")
    created = next(row for row in await page.request("accounts") if row["name"] == "Новий акаунт")
    await page.capture("accounts-created")

    # Акаунт, доданий поза сторінкою (інша вкладка або модуль), з'являється без ручного оновлення.
    await page.evaluate("window.__noReload = true")
    async with fixture.sessions() as db:
        db.add(TelegramAccount(name="Акаунт з іншої вкладки", phone="+48000000778", status="not_connected"))
        await db.commit()
    await page.wait("Boolean([...document.querySelectorAll('tr[data-account-id]')].find(r => r.textContent.includes('Акаунт з іншої вкладки')))")
    await page.wait(f"{rows} === 103")
    await page.contains("Показано 103 із 103 акаунтів")
    before = await page.evaluate(disabled)
    # Редагування поза сторінкою: вимкнений акаунт оновлюється в списку й лічильниках.
    async with fixture.sessions() as db:
        await db.execute(update(TelegramAccount).where(TelegramAccount.phone == "+48000000778").values(enabled=False))
        await db.commit()
    await page.wait(f"{disabled} === '{int(before) + 1}'")
    # Видалення поза сторінкою прибирає рядок.
    async with fixture.sessions() as db:
        await db.execute(delete(TelegramAccount).where(TelegramAccount.phone == "+48000000778"))
        await db.commit()
    await page.wait(f"{rows} === 102")
    assert await page.evaluate("window.__noReload === true"), "Сторінку перезавантажено"

    # Видалення на сторінці: рядок зникає й не повертається звіркою під час вікна скасування.
    await page.evaluate(f"document.querySelector('tr[data-account-id=\"{created['id']}\"] button[title=\"Видалити акаунт\"]').click()")
    await page.wait(f"{rows} === 101")
    await page.wait("fetch('/api/accounts').then(r => r.json()).then(rows => rows.length === 101)")
    await page.contains("Усі акаунти (101)")
    assert await page.evaluate(f"{rows} === 101")

    # Після перезавантаження (перезапуску) жоден збережений акаунт не зникає.
    await page.call("Page.reload")
    await page.click("Акаунти")
    await page.wait(f"{rows} === 101")
    await page.contains("Показано 101 із 101 акаунтів")
    count = len(await page.request("accounts"))
    assert count == 101, count
    print("Accounts list: default all, visible filters, reset, create, external add/edit/delete, reload.", flush=True)


async def exercise_account_folders(page, base, fixture, client):
    """Папки акаунтів, антиспам-статуси з підмінним @SpamBot і журнал запуску, згрупований за акаунтами."""
    from unittest.mock import AsyncMock, patch
    from sqlalchemy import update
    from models import TelegramAccount, TelegramAccountChat

    names = {1: "Chat-10", 2: "Chat-2", 3: "Chat-1"}
    now = fixture.aware_now().replace(tzinfo=None)
    groups = (-100000020001, -100000020002)
    async with fixture.sessions() as db:
        for identity, name in names.items():
            await db.execute(update(TelegramAccount).where(TelegramAccount.id == identity).values(name=name))
        db.add_all(TelegramChat(telegram_chat_id=chat_id, title=f"Група журналу {index}", username=f"journal_group_{index}",
                                chat_type="supergroup", observed_at=now) for index, chat_id in enumerate(groups, 1))
        await db.flush()
        db.add_all(TelegramAccountChat(account_id=account, telegram_chat_id=chat_id, active=True,
                                       rights={"can_read": True, "can_send_text": True}, last_seen_at=now)
                   for account, chat_id in ((2, groups[0]), (3, groups[1])))
        # Друга група — форумна з підтвердженою гілкою вакансій: журнал показує «Група › Гілка».
        from mailing_models import MailingGroupTopic
        from models import TelegramChatTopic
        await db.flush()
        await db.execute(update(TelegramChat).where(TelegramChat.telegram_chat_id == groups[1]).values(forum=True))
        db.add_all(TelegramChatTopic(chat_id=groups[1], topic_id=topic_id, title=title, observed_at=now)
                   for topic_id, title in ((1, "General"), (4, "Вакансії"), (6, "Spam")))
        db.add(MailingGroupTopic(chat_id=groups[1], topic_id=4, confirmed_at=now))
        await db.commit()
    await fixture.approve(client)
    for chat_id in groups:
        policy = await fixture.request(client, "PUT", f"/publication-sources/{chat_id}", base="/api", json=fixture.policy_data)
        await fixture.request(client, "PUT", f"/sources/{chat_id}/approval", json={
            "enabled": True, "rules_reviewed_at": policy["updated_at"]})
    profile = await fixture.profile(client, enabled=True, account_ids=[1, 2, 3], chat_ids=[CHAT, *groups])
    simulated = await fixture.request(client, "POST", f"/profiles/{profile['id']}/simulate")
    assert simulated["eligible"], simulated
    await fixture.start(client, profile)

    replies = {"0000001": "Ваш аккаунт ограничен до 25 декабря 2026 г.",
               "0000002": "Good news, no limits are currently applied to your account. You're free as a bird!"}
    spambot = fixture.enterContext(patch("account_antispam.ask_spambot", AsyncMock(side_effect=lambda phone: replies[phone])))
    fixture.enterContext(patch("account_antispam.CHECK_PAUSE", 0))
    await page.call("Page.enable")  # Підтвердження window.confirm приймає обробник діалогів.
    await page.call("Emulation.setDeviceMetricsOverride", width=1536, height=1000, deviceScaleFactor=1, mobile=False)
    await page.call("Page.navigate", url=base + "/index.html")
    await page.click("Акаунти")
    await page.contains("Усі акаунти (101)")
    await page.contains("Не перевірено")
    for identity in (1, 2):
        box = f"document.querySelector('input[aria-label=\"Вибрати {names[identity]}\"]')"
        await page.wait(f"Boolean({box}) && !{box}.disabled")
        await page.evaluate(f"{box}.click()")
    await page.contains("Вибрано: 2")
    await page.click("Оновити статуси вибраних (2)")
    await page.contains("Перевірку завершено: 2 із 2")
    row = "document.querySelector('tr[data-account-id=\"{}\"] .ui-account-status')"
    await page.wait(row.format(1) + "?.textContent.includes('SpamBlock до') && " + row.format(1) + ".dataset.status === 'spam_block_until'")
    await page.wait(row.format(2) + "?.textContent.includes('Без обмежень — підтверджено')")
    assert await page.evaluate(row.format(4) + ".textContent.includes('Не перевірено')")
    assert spambot.await_count == 2
    await page.capture("account-status")

    # Наживо: backend фіксує відмову Telegram без дій на сторінці; статус з'являється без перезавантаження.
    import time
    import account_antispam
    await page.wait("document.querySelector('.ui-status-live')?.dataset.live === 'true'")
    await page.evaluate("window.__noReload = true")
    delays = []
    for identity, apply in ((4, lambda db: account_antispam.record_publication_block(db, 4, "spam_block")),
                            (6, lambda db: account_antispam.record_antispam(db, 6, "spam_block", "spambot",
                                                                            until=now + timedelta(days=3),
                                                                            operation="auto_check"))):
        condition = row.format(identity) + "?.dataset.status?.startsWith('spam_block')"
        watcher = asyncio.create_task(page.evaluate(
            f"new Promise(resolve => {{ const tick = () => ({condition}) ? resolve(true) : setTimeout(tick, 5); tick() }})", 10))
        await asyncio.sleep(0.3)
        async with fixture.sessions() as db:
            await apply(db)
            started = time.perf_counter()
            await db.commit()
        await watcher
        delays.append(time.perf_counter() - started)
    assert all(delay < 1 for delay in delays), delays
    print("Account status UI delay, ms: " + ", ".join(f"{delay * 1000:.0f}" for delay in delays), flush=True)
    facts = "(document.querySelector('tr[data-account-id=\"4\"] .ui-account-status-facts')?.textContent ?? '')"
    await page.wait(f"{facts}.includes('Відмова Telegram') && {facts}.includes('публікація')")
    # Інший модуль (Головна) показує той самий стан без перезавантаження сторінки.
    await page.click("Головна")
    await page.wait("[...document.querySelectorAll('.account-cards button')].some(b => b.textContent === '3SpamBlock')")
    await page.click("Акаунти")
    # Автоматична перевірка: вимкнена за замовчуванням, вмикається й вимикається оператором.
    assert (await page.request("account-status/settings"))["auto_check"] is False
    toggle = ("[...document.querySelectorAll('label')].find(l => l.textContent.includes('Автоматично перевіряти'))"
              ".querySelector('input').click()")
    # Під час завантаження розділу елементи керування вимкнені: чекаємо, доки перемикач стане доступним.
    await page.wait("[...document.querySelectorAll('label')].find(l => l.textContent.includes('Автоматично перевіряти'))"
                    "?.querySelector('input').disabled === false")
    await page.evaluate(toggle)
    await page.wait("fetch('/api/account-status/settings').then(r => r.json()).then(row => row.auto_check)")
    await page.wait("document.querySelector('[role=status]') && [...document.querySelectorAll('label')].find(l => l.textContent.includes('Автоматично перевіряти')).querySelector('input').checked")
    # Розклад: найближча запланована перевірка показується, доки автоматичну перевірку ввімкнено.
    await page.wait("document.querySelector('[data-auto-next]')?.textContent.includes('Наступна запланована:')")
    await page.evaluate(toggle)
    await page.wait("!document.querySelector('[data-auto-next]')")
    await page.wait("fetch('/api/account-status/settings').then(r => r.json()).then(row => !row.auto_check)")
    # Розрив потоку: зміна під час розриву з'являється після автоматичного перепідключення.
    account_antispam.STATUS_BUS.close()
    await page.wait("document.querySelector('.ui-status-live')?.dataset.live === 'false'")
    async with fixture.sessions() as db:
        await account_antispam.record_antispam(db, 5, "banned", "manual", operation="manual_entry")
        await db.commit()
    account_antispam.STATUS_BUS.reopen()
    await page.wait(row.format(5) + "?.dataset.status === 'banned'")
    await page.wait("document.querySelector('.ui-status-live')?.dataset.live === 'true'")
    assert await page.evaluate("window.__noReload === true"), "Сторінку перезавантажено"
    await page.capture("account-status-live")

    # Папки: створення, масове переміщення, перейменування, збереження вибраної папки після перезавантаження.
    await page.fill("Нова папка", "Польща")
    await page.click("Створити папку")
    await page.contains("Польща (0)")
    folder = next(item for item in (await page.request("account-folders"))["folders"] if item["name"] == "Польща")
    await page.click("Усі акаунти (101)")
    for identity in (1, 2, 3):
        box = f"document.querySelector('input[aria-label=\"Вибрати {names[identity]}\"]')"
        await page.wait(f"Boolean({box}) && !{box}.disabled")
        await page.evaluate(f"{box}.click()")
    await page.contains("Вибрано: 3")
    await page.fill_named("Папка для вибраних акаунтів", str(folder["id"]))
    await page.click("Перемістити вибрані")
    await page.contains("Польща (3)")
    await page.contains("Без папки (98)")
    await page.click("Польща (3)")
    await page.wait("document.querySelectorAll('tr[data-account-id]').length === 3")
    await page.call("Page.reload")
    await page.wait("document.querySelector('[data-folder][aria-selected=true]')?.textContent === 'Усі акаунти (101)'")
    await page.wait("document.querySelectorAll('tr[data-account-id]').length === 101")
    await page.click("Польща (3)")
    await page.wait("document.querySelectorAll('tr[data-account-id]').length === 3")
    await page.fill("Нова назва папки «Польща»", "Резерв")
    await page.click("Перейменувати папку")
    await page.contains("Резерв (3)")
    await page.capture("account-folders")

    # Вибір акаунтів у модулі: фільтр папки, «Вибрати всю папку», кількість вибраних.
    await page.click("Розсилки в чати")
    await page.click("Вибрати акаунти")
    await page.fill("Папка", str(folder["id"]))
    await page.wait("document.querySelectorAll('dialog[open] .account-option').length === 3")
    await page.click("Зняти весь вибір")
    await page.click("Вибрати всю папку")
    await page.contains("Вибрано 3")
    await page.wait("document.querySelectorAll('dialog[open] .ui-account-status').length === 3")
    await page.click("Закрити")

    # Журнал за акаунтами: числовий порядок, розгортання, пошук.
    await page.click("Поточна розсилка")
    await page.contains("Журнал за акаунтами")
    await page.wait("document.querySelectorAll('[data-journal-account]').length === 3")
    order = await page.evaluate("[...document.querySelectorAll('[data-journal-account]')].map(e => e.dataset.journalAccount)")
    assert order == ["Chat-1", "Chat-2", "Chat-10"], order
    await page.click("Розгорнути всі")
    await page.wait("[...document.querySelectorAll('[data-journal-account]')].every(e => e.open)")
    await page.contains("journal_group_1")
    assert await page.evaluate("[...document.querySelectorAll('[data-journal-account] a')].some(a => a.href === 'https://t.me/journal_group_1')")
    topic = "document.querySelector('[data-journal-account=\"Chat-1\"] [data-topic-id=\"4\"]')"
    await page.wait(f"{topic}?.textContent.includes('› Вакансії')")
    assert await page.evaluate("document.querySelectorAll('[data-topic-id]').length === 1")
    await page.fill("Пошук за акаунтом або групою", "Chat-2")
    await page.wait("document.querySelectorAll('[data-journal-account]').length === 1")
    await page.fill("Пошук за акаунтом або групою", "")
    await page.fill("Статус публікації", "published")
    await page.contains("Записів за цими умовами немає.")
    await page.fill("Статус публікації", "all")
    await page.click("Згорнути всі")
    await page.wait("[...document.querySelectorAll('[data-journal-account]')].every(e => !e.open)")
    await page.capture("account-journal")

    # Видалення папки не видаляє акаунти.
    await page.click("Акаунти")
    await page.click("Резерв (3)")
    await page.click("Видалити папку")
    await page.contains("Без папки (101)")
    await page.wait("!document.body.innerText.includes('Резерв (')")
    async with fixture.sessions() as db:
        from sqlalchemy import func, select
        assert await db.scalar(select(func.count()).select_from(TelegramAccount)) == 101
    assert not page.exceptions, page.exceptions
    fixture.sender.assert_not_awaited()


async def exercise_mailing_language(page, base, fixture, client):
    await fixture.approve(client)
    profile = await fixture.profile(
        client, enabled=True, material_selection="ordered", library_materials=[
            {"id": "a" * 32, "name": "Український варіант", "text": "Шукаємо працівників сьогодні"},
            {"id": "b" * 32, "name": "Польський варіант", "text": "Szukamy pracowników, oferujemy pracę"},
        ],
    )
    from sqlalchemy import update
    from models import TelegramChatTopic
    async with fixture.sessions() as db:
        observed = fixture.aware_now().replace(tzinfo=None)
        await db.execute(update(TelegramChat).where(TelegramChat.telegram_chat_id == CHAT).values(forum=True))
        db.add_all(TelegramChatTopic(chat_id=CHAT, topic_id=topic_id, title=title, closed=closed, observed_at=observed)
                   for topic_id, title, closed in ((1, "General", False), (3, "Знайомства", False),
                                                   (5, "Praca", False), (8, "Spam", False), (9, "Робота", True)))
        await db.commit()
    await page.call("Page.navigate", url=base + "/index.html")
    await page.click("Розсилки в чати")
    await page.contains("Fixture")
    await page.click("Групи за посиланням, імпорт і каталог")
    await page.click("З каталогу")
    await page.click(f"Права та правила Fixture {CHAT}")
    await page.fill("Мова групи вручну", "pl")
    await page.contains("Мову групи збережено.")
    # Форумна група: пропозиція гілки, недоступні розділи не за темою й закриті гілки, підтвердження оператором.
    await page.contains("Форумна група · гілок 5")
    await page.contains("Форумна група: підтвердьте запропоновану гілку для вакансій")
    await page.contains("Пропозиція: «Praca» (ID 5)")
    disabled = await page.evaluate("[...document.querySelectorAll('[data-forum-topics] option')]"
                                   ".filter(option => option.disabled).map(option => option.value)")
    assert sorted(disabled) == ["3", "8", "9"], disabled
    await page.fill("Гілка для вакансій", "5")
    await page.contains("Гілку для вакансій підтверджено.")
    assert (await page.request(f"chat-mailings/sources/{CHAT}/topic"))["confirmed"] == 5
    await page.wait("!document.body.innerText.includes('підтвердьте запропоновану гілку')")
    await page.capture("forum-topic")
    await library(page, 2)
    await page.fill("Автоматично вибирати мову повідомлення для групи", True)
    await page.fill("Показати матеріали мовою", "pl")
    await page.wait("document.body.innerText.includes('Польський варіант') && !document.body.innerText.includes('Український варіант')")
    await page.wait(f"""fetch('/api/chat-mailings/profiles/{profile['id']}').then(r=>r.json()).then(
        row => row.auto_publication_language)""")
    await page.click("Перевірити готовність")
    await page.contains("Мова групи — Польська · Мова матеріалу — Польська")
    await page.contains("Szukamy pracowników, oferujemy pracę")
    await page.click("Статистика")
    await page.fill("Мова групи", "pl")
    await page.click("Статистика за мовами")
    await page.contains("Погоджені групи · Польська")
    assert not await page.request("chat-mailings/runs")
    fixture.sender.assert_not_awaited()

async def library(page, count):
    """Відкриває бібліотеку матеріалів кампанії (за потреби вмикає режим готових матеріалів)."""
    await page.evaluate("""(() => {
      const mode = document.querySelector('input[name=mailing-material-mode]');
      if (mode && !mode.checked) mode.click();
    })()""")
    await page.contains(f"Бібліотека матеріалів ({count})")
    await page.evaluate("[...document.querySelectorAll('summary')].find(e => e.innerText.trim() === 'Імпорт текстів').parentElement.open = true")


async def exercise_restart_copy(page, base, fixture):
    """Кампанія RE:START на копії робочої бази: шість готових матеріалів без вакансії й шаблону з каталогу.

    Telegram і надсилання замінені підмінами фікстури; кампанія лишається в тестовому режимі.
    """
    with closing(sqlite3.connect(fixture.db_path)) as db:
        profile_id, options = db.execute("SELECT id, options FROM mailing_profiles WHERE name='RE:START'").fetchone()
        before = {table: db.execute(f"SELECT count(*) FROM {table}").fetchone()[0] for table in (
            "telegram_accounts", "telegram_chats", "mailing_profiles", "telegram_account_chats", "mailing_source_approvals")}
        active_run = db.execute("SELECT id, status FROM mailing_runs WHERE profile_id=? AND status IN ('running','paused')",
                                (profile_id,)).fetchone()
        history_before = db.execute("SELECT group_concat(p.id||':'||p.status||':'||coalesce(p.telegram_message_id,'')||':'"
                                    "||coalesce(s.failure_reason,''), ',') FROM publication_plans p "
                                    "JOIN mailing_slots s ON s.plan_id=p.id").fetchone()[0]
    options = json.loads(options)
    assert len(options["library_materials"]) == 6 and not options["vacancy_id"] and not options["template_id"]
    if active_run is None and not (options["dry_run"] is True and options["enabled"] is False):
        # Лише тимчасова копія: без активного запуску сценарій працює в тестовому режимі без надсилання,
        # навіть якщо робоча кампанія налаштована на фактичні публікації. Робоча база не змінюється.
        options.update(dry_run=True, enabled=False)
        with closing(sqlite3.connect(fixture.db_path)) as db:
            db.execute("UPDATE mailing_profiles SET options=? WHERE id=?", (json.dumps(options), profile_id))
            db.commit()
        print("RE:START: активного запуску немає; копію кампанії переведено в тестовий режим", flush=True)
    if active_run is None:
        assert options["dry_run"] is True and options["enabled"] is False
    await page.call("Page.enable")  # Підтвердження window.confirm приймає обробник діалогів.
    await page.call("Emulation.setDeviceMetricsOverride", width=1536, height=1000, deviceScaleFactor=1, mobile=False)
    await page.call("Page.navigate", url=base + "/index.html")
    await page.click("Розсилки в чати")
    await page.wait("document.querySelector('.mailing-profile-state')?.textContent.startsWith('RE:START')")
    await page.wait("document.querySelector('#mailing-editor .mailing-count')?.textContent === '6'")
    # У режимі бібліотеки немає полів вакансії й шаблону; бракує лише підтвердження, часу й увімкнення.
    assert await page.evaluate("document.querySelector('input[name=mailing-material-mode]').checked")
    assert not await page.evaluate("document.body.innerText.includes('Перевірена вакансія')")
    assert not await page.evaluate("document.body.innerText.includes('Додайте шаблон')")
    current = [item["valid_until"] for item in options["library_materials"]
               if item.get("verified_at") and item.get("valid_until") and item["valid_until"] >= date.today().isoformat()]
    if len(current) < 6:
        # Перелік бракуючого вимагає підтвердження, лише коли жоден увімкнений матеріал не актуальний
        # на дату публікації (без дати — на сьогодні), як у ChatMailingsPage.
        await page.contains(f"Актуальні матеріали: {len(current)} із 6 увімкнених")
        day = (options.get("scheduled_at") or date.today().isoformat())[:10]
        current_on_day = [item for item in options["library_materials"] if item.get("enabled", True)
                          and item.get("verified_at") and item.get("valid_until") and item["valid_until"] >= day]
        stale_notice = await page.evaluate(
            "document.body.innerText.includes('Підтвердьте актуальність матеріалів на дату публікації')")
        assert stale_notice == (not current_on_day), (len(current), day, len(current_on_day), stale_notice)
        until = (date.today() + timedelta(days=30)).isoformat()
        await page.fill("Актуально до (для всіх увімкнених)", until)
        await page.click("Підтвердити актуальність усіх")
    else:
        # Оператор уже підтвердив актуальність у робочих даних: дати не змінюються.
        until = None
    await page.contains("Актуальні матеріали: 6 із 6 увімкнених")
    when = (datetime.now(timezone.utc) + timedelta(hours=1)).replace(second=0, microsecond=0)
    await page.fill("Коли почати розсилку?", when.strftime("%Y-%m-%dT%H:%M"))
    await page.fill("Кампанію увімкнено", True)
    await page.wait(f"""fetch('/api/chat-mailings/profiles/{profile_id}').then(r => r.json()).then(row =>
        row.enabled && row.library_materials.length === 6 && row.library_materials.every(item => item.verified_at
        && ({json.dumps(until)} === null || item.valid_until === {json.dumps(until)})))""")
    await page.wait("document.body.innerText.includes('Усі поля заповнено')")

    async def simulate(stage):
        await page.click("Перевірити готовність")
        # Результат дії: повідомлення або стан кнопки (повідомлення може зникнути до перевірки).
        await page.wait("document.body.innerText.includes('Перевірку готовності завершено.') || [...document.querySelectorAll('button')]"
                        ".some(button => button.innerText.includes('Перевірено ✓'))")
        result = await page.request(f"chat-mailings/profiles/{profile_id}/simulate", "POST", timeout=180)
        assert "missing_fields" not in result, result.get("missing_fields")
        reserve = Counter(item["reason"] for item in result["reserve"])
        blocking = Counter(error for item in result["sources"] if not item.get("reserve") for error in item["errors"])
        for forbidden in ("template_unavailable", "vacancy_stale", "material_stale", "library_material_unavailable"):
            assert forbidden not in blocking, (forbidden, blocking)
        ready = [item for item in result["sources"] if not item.get("reserve") and not item["errors"]]
        materials = Counter(item["library_material"]["name"] for item in ready if item["library_material"])
        print(f"RE:START ({stage}): груп {len(options['chat_ids'])}, готові {len(ready)}, резерв {dict(reserve)}, "
              f"перешкоди {dict(blocking)}, матеріали {dict(materials)}", flush=True)
        await page.contains(f"Готові до публікації: {len(ready)}")
        return result, reserve

    approved = 0
    simulation, reserve = await simulate("робочі дані")
    query = "&".join(f"chat_ids={chat_id}" for chat_id in options["chat_ids"])
    summary = await page.request(f"chat-mailings/sources/approval-summary?{query}")
    assert summary["total"] == len(options["chat_ids"]), summary
    if summary["pending"]:
        # Лише на тимчасовій копії: оператор однією дією підтверджує правила всіх вибраних груп кампанії.
        await page.contains(f"Погоджено — {summary['approved']} з {summary['total']}. Очікують погодження — {summary['pending']}.")
        label = f"Погодити вибрані групи ({summary['pending']})"
        reason = await page.evaluate(f"""[...document.querySelectorAll('button')].find(button =>
            button.innerText.trim() === {json.dumps(label)})?.dataset.disabledReason""")
        assert reason and "Позначте підтвердження" in reason, reason
        await page.fill("Підтверджую, що правила вибраних груп дозволяють публікації вакансій", True)
        await page.click(label)
        await page.contains(f"Погоджено груп — {summary['pending']}.")
        after = await page.request(f"chat-mailings/sources/approval-summary?{query}")
        assert (after["approved"], after["pending"]) == (summary["approved"] + summary["pending"], 0), after
        approved = summary["pending"]
        print(f"RE:START: одним підтвердженням погоджено груп {summary['pending']}, не погоджено {after['blocked']}", flush=True)
        simulation, reserve = await simulate("групи погоджено однією дією на копії")
    if reserve.get("group_language_unknown"):
        # Мова визначається з доступної історії Telegram (підмінний клієнт), без ручного вибору мови.
        from unittest.mock import AsyncMock, patch
        await page.contains("Мову цих груп не визначено.")
        samples = {"uk": ["Шукаємо працівників на склад, робота щодня", "Пропонуємо роботу, графік зручний",
                          "Доброго дня, потрібно працівників також на завтра"],
                   "ru": ["Ищем работников на склад, работа ежедневно", "Предлагаем работу, график удобный",
                          "Требуется сотрудников, зарплата каждую неделю"]}

        async def history(phone, chat_id):
            return ["ok"] if chat_id % 5 == 4 else samples["uk" if chat_id % 2 else "ru"]

        read = fixture.enterContext(patch("mailing_group_language.read_group_texts", AsyncMock(side_effect=history)))
        fixture.enterContext(patch("mailing_group_language.READ_PAUSE", 0.01))
        blocks = {"source_not_approved", "source_excluded", "source_rejected", "ads_forbidden"}
        readable = [item for item in simulation["sources"] if item.get("reserve") == "group_language_unknown"
                    and not blocks.intersection(item["errors"]) and item["language_reason"] != "language_no_reader"]
        await page.click(f"Визначити мову з історії Telegram ({len(readable)})")
        job = await page.wait(f"""fetch('/api/chat-mailings/profiles/{profile_id}/languages/detect').then(r => r.json())
            .then(job => job.status === 'finished' ? job : null)""")
        assert job["checked"] == len(readable) and read.await_count == len(readable), (job, read.await_count)
        assert len({call.args[1] for call in read.await_args_list}) == len(readable)
        print(f"RE:START: мову визначено з історії для {job['detected']} з {job['total']} груп, "
              f"причини {job['reasons']}", flush=True)
        await page.contains("Визначити мову з історії Telegram (")
        simulation, reserve = await simulate("мову визначено з історії Telegram")
        assert options["unknown_group_language"] == "reserve"
    blocking = Counter(error for item in simulation["sources"] if not item.get("reserve") for error in item["errors"])
    assert "account_minimum_interval" not in blocking, blocking
    if simulation.get("schedule_start") != simulation.get("schedule_end"):
        await page.contains("Публікації розподілено з ")
    if active_run is not None:
        # Призупинений запуск не відновлюється і не дублюється: новий запуск заблоковано з причиною.
        label = 'Запланувати тестовий запуск' if options["dry_run"] else 'Запланувати підтверджену публікацію'
        reason = await page.evaluate(f"""[...document.querySelectorAll('button')].find(button =>
            button.innerText.trim() === {json.dumps(label)})?.dataset.disabledReason""")
        assert reason == "Кампанія вже має активний запуск.", reason
        await page.contains("Журнал за акаунтами")
        journal = await page.request(f"chat-mailings/runs/{active_run[0]}/journal")
        names = [item["name"] for item in journal if item["name"]]
        shown = await page.evaluate("[...document.querySelectorAll('[data-journal-account]')].map(e => e.dataset.journalAccount)")
        assert shown == [item["name"] or "" for item in journal], (shown, names)
        await page.click("Розгорнути всі")
        await page.wait("[...document.querySelectorAll('[data-journal-account]')].every(e => e.open)")
        statuses = Counter(item["account_status"]["status"] for item in journal if item["account_status"])
        totals = {key: sum(item[key] for item in journal) for key in ("published", "failed", "queued", "review")}
        await page.capture("restart-journal")
        print(f"RE:START: активний запуск №{active_run[0]} ({active_run[1]}) не змінено; журнал за акаунтами "
              f"{names}; підсумок {totals}; статуси акаунтів {dict(statuses)}", flush=True)
    elif simulation["eligible"]:
        await page.click("Запланувати тестовий запуск")
        await page.contains("Запуск додано до спільного календаря.")
        runs = await page.request(f"chat-mailings/runs?profile_id={profile_id}")
        assert runs and runs[0]["dry_run"] is True, runs
        print(f"RE:START: тестовий запуск №{runs[0]['id']} без надсилання, цілей {runs[0]['total']}", flush=True)
        with closing(sqlite3.connect(fixture.db_path)) as db:
            rows = db.execute("""SELECT a.account_id, p.scheduled_at FROM mailing_slots s
                JOIN publication_plans p ON p.id = s.plan_id
                JOIN mailing_assignments a ON a.run_id = s.run_id AND a.chat_id = p.chat_id
                WHERE s.run_id = ? ORDER BY a.account_id, p.scheduled_at""", (runs[0]["id"],)).fetchall()
        gap = timedelta(seconds=options.get("account_min_interval_seconds") or options["account_min_interval_minutes"] * 60)
        by_account = {}
        for account_id, at in rows:
            by_account.setdefault(account_id, []).append(datetime.fromisoformat(at))
        for times in by_account.values():
            assert all(later - earlier >= gap for earlier, later in zip(times, times[1:])), times
        start_at = datetime.fromisoformat(simulation["schedule_start"]).replace(tzinfo=None)
        assert min(time for times in by_account.values() for time in times) >= start_at
        print(f"RE:START: плани {len(rows)} для акаунтів {len(by_account)}, найбільше на акаунт "
              f"{max(len(times) for times in by_account.values())}, з {simulation['schedule_start']} "
              f"до {simulation['schedule_end']}, інтервал акаунта не менше {gap}", flush=True)
    else:
        reason = await page.evaluate("""[...document.querySelectorAll('button')].find(button =>
            button.innerText.trim() === 'Запланувати тестовий запуск')?.dataset.disabledReason""")
        assert reason, 'Недоступна кнопка запуску має пояснювати причину'
        print(f"RE:START: запуск заблоковано симуляцією — {reason}", flush=True)
    with closing(sqlite3.connect(fixture.db_path)) as db:
        after = {table: db.execute(f"SELECT count(*) FROM {table}").fetchone()[0] for table in before}
        # Плани спираються на службові вакансії матеріалів, а не на записи каталогу.
        sources = {row[0] for row in db.execute(
            "SELECT v.source FROM publication_plans p JOIN vacancies v ON v.id = p.vacancy_id")}
        history_after = db.execute("SELECT group_concat(p.id||':'||p.status||':'||coalesce(p.telegram_message_id,'')||':'"
                                   "||coalesce(s.failure_reason,''), ',') FROM publication_plans p "
                                   "JOIN mailing_slots s ON s.plan_id=p.id").fetchone()[0]
        run_states = db.execute("SELECT id, status FROM mailing_runs WHERE profile_id=? AND status IN ('running','paused')",
                                (profile_id,)).fetchone()
    assert all(source.startswith("gramgpt-library:") for source in sources), sources
    if active_run is not None:
        # Історія запусків, результати й записи для звірки не змінилися; запуск лишився призупиненим.
        assert history_after == history_before and run_states == active_run, (run_states, active_run)
    assert after == {**before, "mailing_source_approvals": before["mailing_source_approvals"] + approved}, (before, after)
    fixture.sender.assert_not_awaited()


async def exercise_mailing_preparation(page, base, fixture, client):
    """Масове оновлення статусів груп: лише підмінне читання, без вступу, повідомлень і зміни погоджень."""
    from unittest.mock import AsyncMock, patch
    from mailing_models import MailingMembership, MailingSourceApproval
    from mailing_preparation import GroupProbe
    from models import TelegramAccountChat
    from telegram_service import AccountDialog, DialogSyncError
    await fixture.approve(client)
    now = fixture.aware_now().replace(tzinfo=None)
    groups = [-100000020000 - index for index in range(12)]
    async with fixture.sessions() as db:
        db.add_all(TelegramChat(telegram_chat_id=chat, username=f"prep_group_{index}", chat_type="supergroup",
                                title=f"Довга назва групи підготовки для перевірки верстки таблиці {index:02d}",
                                observed_at=now) for index, chat in enumerate(groups))
        await db.flush()
        db.add_all(TelegramAccountChat(account_id=account, telegram_chat_id=chat, active=True, last_seen_at=now,
                                       rights={"can_read": True, "can_send_text": index % 4 != 1})
                   for index, chat in enumerate(groups) for account in (1, 2) if account == 1 or index < 6)
        db.add(MailingMembership(account_id=1, chat_id=groups[3], status="captcha_required", reason="manual_captcha",
                                 updated_at=now))
        await db.commit()
    async with fixture.sessions() as db:
        approvals = sorted((row.chat_id, row.revision) for row in await db.scalars(select(MailingSourceApproval)))
    profile = await fixture.profile(client, account_ids=[1, 2], chat_ids=[CHAT, *groups])
    release = asyncio.Event()

    async def read(phone, reference):
        await release.wait()
        if phone == "0000002":
            raise DialogSyncError("rate_limit", 600, scope="account")
        chat = int(reference)
        rights = {"can_read": True, "can_send_text": True}
        return GroupProbe(chat, f"Група {chat}", None, "supergroup", True, False,
                          AccountDialog(chat, f"Група {chat}", None, "supergroup", rights), False, False)

    await page.call("Page.enable")
    probe = fixture.enterContext(patch("mailing_preparation.probe_mailing_group", AsyncMock(side_effect=read)))
    join = fixture.enterContext(patch("mailing_preparation.join_mailing_group", AsyncMock(side_effect=AssertionError("join"))))
    fixture.enterContext(patch("mailing_preparation.REFRESH_PAUSE", 0.05))
    await page.call("Emulation.setDeviceMetricsOverride", width=1536, height=1000, deviceScaleFactor=1, mobile=False)
    await page.call("Page.navigate", url=base + "/index.html")
    await page.click("Розсилки в чати")
    await page.wait("document.querySelector('.mailing-profile-state')?.textContent === 'Fixture'")
    await page.capture("preparation-closed")
    baseline = await page.evaluate("document.documentElement.scrollWidth - document.documentElement.clientWidth")
    await page.click("Підготовка груп і членство акаунтів")
    await page.contains("Вибрано груп 0 / 13")
    # Верстка: таблиця на всю ширину модуля, без перенесення слів по літерах, компактні рядки, без прокручування сторінки.
    layout = await page.wait("""(() => {
      const fold = document.querySelector('#mailing-preparation'), scroll = fold?.querySelector('.mailing-prep-scroll');
      const columns = document.querySelector('.mailing-workspace');
      const rows = [...(fold?.querySelectorAll('.mailing-prep-table tbody tr') ?? [])];
      if (!scroll || !columns || rows.length !== 13) return null;
      const badges = [...fold.querySelectorAll('.mailing-prep-table .mailing-badge')];
      return {fold: fold.getBoundingClientRect().width, columns: columns.getBoundingClientRect().width,
        badge: Math.max(...badges.map(node => node.getBoundingClientRect().height)),
        row: Math.max(...rows.map(node => node.getBoundingClientRect().height)),
        heads: Math.max(...[...fold.querySelectorAll('.mailing-prep-table th')].map(node => node.getBoundingClientRect().height)),
        page: document.documentElement.scrollWidth - document.documentElement.clientWidth,
        wide: [...document.querySelectorAll('body *')].filter(node => node.getBoundingClientRect().right >
          document.documentElement.clientWidth + 1).slice(0, 5).map(node => node.className || node.tagName)};
    })()""")
    # Блок у «Додаткових налаштуваннях» займає всю ширину модуля за вирахуванням відступів рамки.
    assert layout["fold"] >= layout["columns"] - 40, layout
    assert layout["badge"] < 26 and layout["heads"] < 40 and layout["row"] < 100 and layout["page"] <= max(0, baseline), (layout, baseline)
    await page.evaluate("document.querySelector('#mailing-preparation .mailing-prep-actions').scrollIntoView()")
    await page.capture("preparation-table")
    # Фільтри: ручне втручання, акаунт, членство, права публікації.
    await page.fill("Ручне втручання", "yes")
    # Ручне втручання: CAPTCHA (група 03) і заборонені публікації (групи 01, 05, 09).
    await page.contains("за фільтром 4")
    await page.click("Вибрати всі групи підготовки за фільтром")
    await page.contains("Вибрано груп 4 / 13")
    await page.fill("Ручне втручання", "")
    await page.fill("Права публікації", "forbidden")
    await page.contains("за фільтром 3")
    await page.fill("Акаунт", "2")
    await page.contains("за фільтром 2")
    await page.fill("Членство", "captcha_required")
    await page.contains("Груп за цими фільтрами немає.")
    await page.click("Скинути фільтри")
    await page.click("Вибрати всі групи підготовки")
    await page.contains("Вибрано груп 13 / 13")
    await page.click("Зняти вибір груп підготовки")
    await page.contains("Вибрано груп 0 / 13")
    # Меню дій замість повторюваних кнопок у кожному рядку.
    await page.click("Дії: Recruiter 1 у Довга назва групи підготовки для перевірки верстки таблиці 00")
    await page.contains("Потрібна CAPTCHA")
    await page.click("Дії: Recruiter 1 у Довга назва групи підготовки для перевірки верстки таблиці 00")
    # Оновлення вибраних груп і зупинка перевірки.
    await page.fill_named("Вибрати Довга назва групи підготовки для перевірки верстки таблиці 00", True)
    await page.contains("Вибрано груп 1 / 13")
    await page.fill_named("Вибрати Довга назва групи підготовки для перевірки верстки таблиці 01", True)
    await page.click("Оновити статуси вибраних груп (2)")
    await page.contains("Перевірку статусів запущено: груп 2.")
    await page.contains("Перевірено груп: 0 з 2")
    await page.evaluate("document.querySelector('#mailing-preparation .mailing-prep-actions').scrollIntoView()")
    await page.capture("preparation-progress")
    await page.click("Зупинити перевірку")
    release.set()
    await page.contains("Перевірку зупинено")
    state = await page.request(f"chat-mailings/profiles/{profile['id']}/preparation/refresh")
    assert state["status"] == "stopped" and state["reads"] == 1 and state["checked"] == 0, state
    # Усі групи: FloodWait одного акаунта не передається іншому, помилки показуються в інтерфейсі.
    await page.click("Оновити статуси всіх груп")
    await page.contains("Перевірку завершено")
    await page.contains("Перевірено груп: 13 з 13")
    state = await page.request(f"chat-mailings/profiles/{profile['id']}/preparation/refresh")
    assert state["status"] == "finished" and state["checked"] == 13, state
    assert {item["account_id"] for item in state["errors"]} == {2}, state["errors"]
    assert [item["reason"] for item in state["skipped"]] == ["manual_captcha"], state["skipped"]
    assert [call.args[0] for call in probe.await_args_list].count("0000002") == 1, probe.await_args_list
    await page.contains(f"Помилок: {state['error_count']}")
    await page.click(f"Помилки перевірки ({state['error_count']})")
    await page.contains("Telegram FloodWait")
    await page.evaluate("document.querySelector('#mailing-preparation .mailing-prep-actions').scrollIntoView()")
    await page.capture("preparation-finished")
    # Вузький екран: таблиця прокручується горизонтально всередині блоку, сторінка — ні.
    await page.call("Emulation.setDeviceMetricsOverride", width=820, height=1000, deviceScaleFactor=1, mobile=False)
    await page.wait("""(scroll => scroll && scroll.scrollWidth > scroll.clientWidth &&
        document.documentElement.scrollWidth <= window.innerWidth)(document.querySelector('.mailing-prep-scroll'))""")
    await page.evaluate("document.querySelector('#mailing-preparation .mailing-prep-actions').scrollIntoView()")
    await page.capture("preparation-narrow")
    await page.call("Emulation.clearDeviceMetricsOverride")
    async with fixture.sessions() as db:
        after = sorted((row.chat_id, row.revision) for row in await db.scalars(select(MailingSourceApproval)))
        captcha = await db.get(MailingMembership, (1, groups[3]))
    assert after == approvals, (approvals, after)
    assert (captcha.status, captcha.reason) == ("captcha_required", "manual_captcha")
    join.assert_not_awaited()
    assert not await page.request("chat-mailings/runs")
    fixture.sender.assert_not_awaited()

UI_AUDIT_SCRIPT = r"""(() => {
  const main = document.querySelector('main') ?? document.body;
  const root = document.documentElement;
  const issues = {letters: [], unnamed: [], unexplained: [], tables: [], overflow: [], reasons: [], auto: []};
  const label = node => (node.getAttribute('aria-label') || node.innerText || node.title || node.tagName).trim().replace(/\s+/g, ' ').slice(0, 60);
  const visible = node => node.getClientRects().length && getComputedStyle(node).visibility !== 'hidden';
  const walker = document.createTreeWalker(main, NodeFilter.SHOW_TEXT);
  for (let text = walker.nextNode(); text; text = walker.nextNode()) {
    const parent = text.parentElement;
    if (!parent || !visible(parent)) continue;
    for (const match of text.textContent.matchAll(/[\p{L}\p{N}_@.\-]{5,}/gu)) {
      // Одне слово, розбите на 3+ рядки: класичне перенесення по літерах у вузькій колонці.
      const range = document.createRange();
      range.setStart(text, match.index);
      range.setEnd(text, match.index + match[0].length);
      const tops = new Set([...range.getClientRects()].filter(rect => rect.width > 0).map(rect => Math.round(rect.top)));
      if (tops.size >= 3) { issues.letters.push(label(parent) + ' → ' + match[0].slice(0, 30)); break; }
    }
    if (issues.letters.length > 30) break;
  }
  for (const node of main.querySelectorAll('button, summary, a[href]')) {
    if (!visible(node)) continue;
    if (!(node.getAttribute('aria-label') || node.innerText.trim() || node.title)) issues.unnamed.push(node.outerHTML.slice(0, 120));
    if (node.disabled && !node.title && !node.getAttribute('aria-describedby')) issues.unexplained.push(label(node));
    if (node.disabled && node.dataset.disabledReason) issues.reasons.push(label(node) + ' → ' + node.dataset.disabledReason);
    // Пояснення, підібране евристикою ActionButton, а не передане місцем виклику.
    if (node.disabled && node.dataset.disabledSource === 'auto') issues.auto.push(label(node) + ' → ' + node.dataset.disabledReason);
  }
  for (const table of main.querySelectorAll('table')) {
    if (!visible(table)) continue;
    let parent = table.parentElement, scroll = false;
    while (parent && parent !== main) {
      const style = getComputedStyle(parent);
      if (/(auto|scroll)/.test(style.overflowX)) { scroll = true; break; }
      parent = parent.parentElement;
    }
    const box = table.getBoundingClientRect(), owner = table.parentElement.getBoundingClientRect();
    if (!scroll && box.width > owner.width + 2) issues.tables.push(label(table.querySelector('th') ?? table));
  }
  for (const node of main.querySelectorAll('*')) {
    if (!visible(node)) continue;
    const rect = node.getBoundingClientRect();
    if (rect.right > root.clientWidth + 2 && !node.closest('table') && !node.closest('[class*="scroll"], .overflow-x-auto')) {
      issues.overflow.push(((node.className && String(node.className).slice(0, 60)) || node.tagName) + ' · ' +
        (node.getAttribute('aria-label') || node.closest('label')?.innerText?.split('\n')[0] || node.type || '').slice(0, 60) +
        ' · ' + Math.round(rect.right) + '/' + root.clientWidth);
      if (issues.overflow.length > 5) break;
    }
  }
  return {page: root.scrollWidth - root.clientWidth, errors: window.smokeErrors ?? [],
          buttons: main.querySelectorAll('button').length, tables: main.querySelectorAll('table').length,
          details: main.querySelectorAll('details').length,
          letters: [...new Set(issues.letters)].slice(0, 15), unnamed: issues.unnamed.slice(0, 10),
          unexplained: [...new Set(issues.unexplained)].slice(0, 40), reasons: [...new Set(issues.reasons)].slice(0, 60),
          auto: [...new Set(issues.auto)].slice(0, 60), wide_tables: issues.tables, overflow: issues.overflow};
})()"""


async def exercise_ui_audit(page, base, fixture, client):
    """Обхід усіх розділів: помилки, переповнення, перенесення по літерах, назви й пояснення кнопок."""
    await page.call("Page.enable")
    await page.call("Runtime.enable")
    await page.call("Page.addScriptToEvaluateOnNewDocument", source="""window.smokeErrors = [];
        window.addEventListener('error', event => window.smokeErrors.push(String(event.error?.stack ?? event.message).slice(0, 300)));
        window.addEventListener('unhandledrejection', event => window.smokeErrors.push(String(event.reason).slice(0, 300)));""")
    pages = os.environ.get("UI_AUDIT_PAGES", "").split("|") if os.environ.get("UI_AUDIT_PAGES") else [
        "Головна", "Аналітика", "Акаунти", "Канали та чати", "AI-коментування", "Парсер", "Розсилки в чати",
        "AI-спілкування в чатах", "AI-діалоги", "Особисті розсилки", "Масові реакції", "Масові перегляди",
        "Вакансії", "Кандидати", "AI-помічник", "Менеджер завдань", "Моніторинг активності"]
    report = {}
    # Масштаб браузера Z при вікні 1536×1000 дає CSS-вікно 1536/Z з відповідним співвідношенням пікселів.
    zooms = [float(value) for value in os.environ.get("UI_AUDIT_ZOOMS", "").split(",") if value]
    layouts = ([(f"{round(zoom * 100)}%", round(1536 / zoom), round(1000 / zoom), zoom) for zoom in zooms] if zooms
               else [("1536", 1536, 1000, 1), ("900", 900, 1000, 1)])
    for tag, width, height, scale in layouts:
        await page.call("Emulation.setDeviceMetricsOverride", width=width, height=height, deviceScaleFactor=scale, mobile=False)
        await page.call("Page.navigate", url=base + "/index.html")
        await page.wait("Boolean(document.querySelector('aside, nav'))")
        for name in pages:
            if width < 1024:
                await page.evaluate("void [...document.querySelectorAll('button')].find(b => b.getAttribute('aria-label') === 'Відкрити меню')?.click()")
                await asyncio.sleep(0.3)
            await page.wait(f"""(button => button && (button.click(), true))([...document.querySelectorAll('aside button')]
                .find(node => node.innerText.split('\\n')[0].trim() === {json.dumps(name)}))""")
            await asyncio.sleep(1.2)
            for _ in range(3):
                await page.evaluate("document.querySelectorAll('main details:not([open])').forEach(node => { node.open = true })")
                await asyncio.sleep(0.6)
            result = await page.evaluate(UI_AUDIT_SCRIPT)
            report[f"{tag}:{name}"] = result
            await page.capture(f"ui-{tag}-{name}")
            await page.evaluate("window.scrollTo(0, 0)")
    target = Path(os.environ.get("UI_AUDIT_REPORT", fixture.db_path.parent / "ui-audit.json"))
    target.write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
    print("UI audit:", target, flush=True)


async def launch_chrome(profile, client):
    debugger = profile / "DevToolsActivePort"
    debugger.unlink(missing_ok=True)
    executable = Path(os.environ["ProgramFiles"]) / "Google/Chrome/Application/chrome.exe"
    chrome = subprocess.Popen([
        str(executable), "--headless=new", "--remote-debugging-port=0", f"--user-data-dir={profile}",
        "--disable-background-networking", "--disable-renderer-backgrounding", "--no-first-run", "about:blank",
    ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        async with asyncio.timeout(15):
            while True:
                try:
                    port = debugger.read_text().splitlines()[0]
                    break
                except (OSError, IndexError):
                    await asyncio.sleep(.15)
        pages = (await client.get(f"http://127.0.0.1:{port}/json/list")).json()
        return chrome, next(page["webSocketDebuggerUrl"] for page in pages if page["type"] == "page")
    except BaseException:
        if chrome.poll() is None:
            chrome.terminate()
            await asyncio.to_thread(chrome.wait)
        raise


# Окремий порт дає змогу запускати незалежні сценарії паралельно; збірка має містити ту саму адресу.
PORT = int(os.environ.get("SMOKE_PORT", 18783))


async def run(dist, fixture):
    async with asyncio.timeout((2700 if os.environ.get("UI_AUDIT_ZOOMS") else 900) if "--ui-audit" in sys.argv else 600 if {"--restart-copy", "--priming", "--messenger"}.intersection(sys.argv) else 240):
        base = f"http://127.0.0.1:{PORT}"
        if not any(base in asset.read_text(encoding="utf-8") for asset in (dist / "assets").glob("index-*.js")):
            raise RuntimeError(f"Build frontend with VITE_API_URL={base} for the isolated browser test")
        target_presets = {"--target-presets", "--target-exports"}.intersection(sys.argv)
        parser_copy = "--parser-start-copy" in sys.argv
        restart_copy = "--restart-copy" in sys.argv
        action_feedback = "--action-feedback" in sys.argv or "--ui-audit" in sys.argv
        group_search = "--group-search" in sys.argv
        parser_picker = "--parser-picker" in sys.argv
        parser_cycle = "--parser-cycle" in sys.argv or parser_picker
        operations = bool({"--account-operations", "--priming", "--priming-picker"}.intersection(sys.argv))
        if target_presets or parser_copy or action_feedback or group_search or parser_cycle or operations or {"--candidate-verification", "--bot-export"}.intersection(sys.argv):
            from parser_web_api import router as web_router
            web = fixture.db_path.with_name("web_search.db")
            catalog = fixture.db_path.with_name("source_catalog.db")
            original_routes = main.app.router.routes[:]
            main.app.include_router(web_router(web, fixture.sessions,
                                               dispatch_ready=lambda: main.account_coordinator.dispatch_running))
            if target_presets or parser_copy or action_feedback or group_search or parser_cycle or operations:
                from group_discovery_api import group_discovery_router
                from parser_source_api import router as source_router
                from unittest.mock import patch
                fixture.enterContext(patch("group_discovery_api.CATALOG", catalog))
                main.app.include_router(group_discovery_router(main.get_db, web))
                main.app.include_router(source_router(fixture.db_path.with_name("source_registry.db"),
                                                       catalog, fixture.sessions))
            main.app.router.routes[:] = main.app.router.routes[len(original_routes):] + original_routes
        if action_feedback:
            from contextlib import asynccontextmanager
            from unittest.mock import patch
            from parser_source_registry import init as init_sources
            from parser_web_search import init as init_web

            init_web(web)
            init_sources(fixture.db_path.with_name("source_registry.db"))

            @asynccontextmanager
            async def no_external_worker(*args, **kwargs):
                yield

            fixture.enterContext(patch("main.parser_web_worker", no_external_worker))
            fixture.enterContext(patch("main.parser_source_worker", no_external_worker))
            fixture.enterContext(patch("parser_web_api.CATALOG", catalog))
        release_search = asyncio.Event()
        parser_gate = asyncio.Event()
        if parser_cycle:
            from unittest.mock import patch
            from group_discovery_telegram import GroupSearchInterrupted
            from test_group_discovery import snapshot

            # The coordinator reads the parser account choice from this run's own databases, never data/.
            fixture.enterContext(patch("group_discovery_service.CATALOG", catalog))
            fixture.enterContext(patch("group_discovery_service.WEB_DB", web))
            fixture.enterContext(patch("parser_native_plan.variants", side_effect=lambda *_: iter(())))
            found = iter(range(-100000009100, -100000009000))

            async def synthetic_search(*args, can_continue, **kwargs):
                await parser_gate.wait()
                if not await can_continue():
                    raise GroupSearchInterrupted
                return [snapshot(next(found), f"Синтетична група {kwargs.get('query')}", True)]

            fixture.enterContext(patch("group_discovery_service.discover_public_groups", side_effect=synthetic_search))
        if parser_copy:
            from backup_sqlite import copy_database
            from unittest.mock import patch
            from parser_web_api import bot_cursor
            from parser_web_search import control
            from parser_source_registry import control as source_control
            source = Path(__file__).resolve().parents[1] / "data"
            registry = fixture.db_path.with_name("source_registry.db")
            for name, destination in (("gramgpt.db", fixture.db_path), ("parser_v3_web.db", web),
                                      ("parser_v3.db", catalog), ("parser_v3_sources.db", registry)):
                copy_database(source / name, destination)
            control("paused", web)
            source_control("pause", registry)
            from parser_web_api import verification_state
            verification_state(web, "paused")
            with closing(sqlite3.connect(fixture.db_path)) as db, db:
                db.execute("UPDATE automation_control SET enabled=0 WHERE id=1 AND emergency_stopped=0")
                # Копія може містити оренду диспетчера запущеного робочого застосунку; тестовий процес її не успадковує.
                db.execute("DELETE FROM coordinator_dispatch_lease")
                db.execute("INSERT INTO coordinator_control(id,pause_reason,paused_until) VALUES(1,'manual',NULL) "
                           "ON CONFLICT(id) DO UPDATE SET pause_reason='manual',paused_until=NULL")
                run_id, stamp, position = db.execute("SELECT id,started_at,position FROM group_search_runs WHERE id=31").fetchone()
                schedule = {"id": "browser-fixture", "enabled": False, "page_cost_ceiling": 8, "remaining": 100,
                            "interval": 60, "valid_until": "2099-01-01T00:00:00+00:00", "evidence": "https://example.test/permission"}
                db.execute("UPDATE group_search_runs SET filters=json_set(filters,'$._bot_schedule',json(?)) WHERE id=?",
                           (json.dumps(schedule), run_id))
            token = f"bot:{run_id}:{stamp}:{position}"
            cursor = bot_cursor(web, token)
            bot_cursor(web, token, {**cursor, "blocked": True, "error": "service_limit"})
            async def hold_search(*args):
                await release_search.wait()
            fixture.enterContext(patch("group_discovery_service.GroupDiscovery.search_task", side_effect=hold_search))
            fixture.enterContext(patch("parser_web_api.tick"))
            fixture.enterContext(patch("parser_source_api.tick"))
            fixture.enterContext(patch("parser_search_bot.TelegramClient", side_effect=AssertionError("External client forbidden")))
        if restart_copy:
            from backup_sqlite import copy_database
            copy_database(Path(__file__).resolve().parents[1] / "data" / "gramgpt.db", fixture.db_path)
            # Штатна міграція застосунку на копії робочої бази (із резервною копією через Backup API поруч).
            import database
            from unittest.mock import patch as patch_engine
            from sqlalchemy.ext.asyncio import create_async_engine
            copy_engine = create_async_engine(f"sqlite+aiosqlite:///{fixture.db_path.as_posix()}")
            with patch_engine.object(database, "engine", copy_engine):
                await database.init_db()
            await copy_engine.dispose()
            with closing(sqlite3.connect(fixture.db_path)) as db, db:
                columns = {row[1] for row in db.execute("PRAGMA table_info(mailing_group_languages)")}
                assert {"method", "reason"} <= columns, columns
                assert "telegram_error" in {row[1] for row in db.execute("PRAGMA table_info(mailing_slots)")}
                assert {"telegram_account_antispam", "telegram_account_antispam_events", "telegram_account_folders",
                        "telegram_account_folder_members"} <= {row[0] for row in db.execute(
                            "SELECT name FROM sqlite_master WHERE type='table'")}
                assert db.execute("PRAGMA quick_check").fetchone()[0] == "ok"
                db.execute("UPDATE automation_control SET enabled=0 WHERE id=1 AND emergency_stopped=0")
                db.execute("DELETE FROM coordinator_dispatch_lease")
                db.execute("INSERT INTO coordinator_control(id,pause_reason,paused_until) VALUES(1,'manual',NULL) "
                           "ON CONFLICT(id) DO UPDATE SET pause_reason='manual',paused_until=NULL")
        # Приймач «Повідомлень» тримає постійні з'єднання з Telegram; у перевірці (і на копії робочої бази) — заборонено.
        from unittest import mock
        fixture.enterContext(mock.patch.object(main.messenger_api.receiver, "start", lambda: None))
        fixture.enterContext(mock.patch("messenger_telegram.listen", side_effect=AssertionError("External client forbidden")))
        main.app.mount("/", StaticFiles(directory=dist, html=True))
        server = uvicorn.Server(uvicorn.Config(main.app, host="127.0.0.1", port=PORT, log_level="warning"))
        task = asyncio.create_task(server.serve())
        chrome = None
        try:
            while not server.started and not task.done():
                await asyncio.sleep(0.1)
            if not server.started:
                await task
                raise RuntimeError("Isolated API unavailable")
            async with AsyncClient(base_url=base, timeout=20 if "--benchmark" in sys.argv else 5) as client:
                if not parser_copy and not restart_copy:
                    await fixture.seed(client, 101, approve=False)
                    video = await seed_catalog(fixture, client)
                from unittest.mock import AsyncMock, patch
                from telegram_service import AccountDialog
                dialogs = AsyncMock(return_value=[
                    AccountDialog(CHAT, f"Fixture {CHAT}", "fixture_group", "supergroup",
                                  {"can_read": True, "can_send_text": True, "can_send_photos": True}),
                ])
                fixture.enterContext(patch("chat_sync_service.list_account_dialogs", dialogs))
                fixture.enterContext(patch("publication_drafts_api.generate_vacancy_outline",
                                           return_value=SimpleNamespace(heading="title", sections=["description"])))
                profile = fixture.db_path.parent / "chrome"
                downloads = fixture.db_path.parent / "downloads"
                downloads.mkdir()
                chrome, endpoint = await launch_chrome(profile, client)
                stored_draft = None
                async with websockets.connect(endpoint, ping_interval=None, close_timeout=2, proxy=None) as socket:
                    page = ChromePage(socket)
                    try:
                        await page.call("Emulation.setTimezoneOverride", timezoneId="UTC")
                        if parser_copy:
                            await exercise_parser_start_copy(page, base, fixture, web, catalog)
                        elif restart_copy:
                            await exercise_restart_copy(page, base, fixture)
                        elif "--mailing-draft" in sys.argv:
                            stored_draft = await exercise_mailing_draft(page, base, fixture)
                            await socket.send(json.dumps({"id": 1000000, "method": "Browser.close"}))
                        elif "--mailing-accounts" in sys.argv:
                            await exercise_mailing_accounts(page, base, fixture, client)
                        elif "--mailing-run" in sys.argv:
                            await exercise_mailing_run(page, base, fixture, client)
                        elif "--mailing-campaign" in sys.argv:
                            await exercise_mailing_campaign(page, base, fixture, client)
                        elif "--mailing-bulk" in sys.argv:
                            await exercise_mailing_bulk(page, base, fixture, client)
                        elif "--ui-audit" in sys.argv:
                            await exercise_ui_audit(page, base, fixture, client)
                        elif "--mailing-preparation" in sys.argv:
                            await exercise_mailing_preparation(page, base, fixture, client)
                        elif "--accounts-list" in sys.argv:
                            await exercise_accounts_list(page, base, fixture, client)
                        elif "--account-folders" in sys.argv:
                            await exercise_account_folders(page, base, fixture, client)
                        elif "--mailing-language" in sys.argv:
                            await exercise_mailing_language(page, base, fixture, client)
                        elif "--mailing-dashboard" in sys.argv:
                            await exercise_mailing_dashboard(page, base, fixture, client)
                        elif "--mailing-stats" in sys.argv:
                            await exercise_mailing_stats(page, base, fixture, client)
                        elif "--priming-picker" in sys.argv:
                            from browser_priming_smoke import exercise_priming_picker
                            await exercise_priming_picker(page, base, fixture)
                        elif "--messenger" in sys.argv:
                            from browser_messenger_smoke import exercise_messenger
                            await exercise_messenger(page, base, fixture, client)
                        elif "--priming" in sys.argv:
                            from browser_priming_smoke import exercise_priming
                            await exercise_priming(page, base, fixture)
                        elif operations:
                            from browser_operations_smoke import exercise_account_operations
                            await exercise_account_operations(page, base, fixture, CHAT)
                        elif "--account-dashboard" in sys.argv:
                            await exercise_account_dashboard(page, base, fixture)
                        elif "--action-feedback" in sys.argv:
                            await exercise_action_feedback(page, base, fixture)
                            fixture.sender.assert_not_awaited()
                        elif "--bot-export" in sys.argv:
                            await exercise_bot_export(page, base, fixture, web, downloads)
                            fixture.sender.assert_not_awaited()
                        elif target_presets:
                            await exercise_target_presets(page, base, fixture, web, catalog, downloads,
                                                          exports_only="--target-exports" in sys.argv)
                            fixture.sender.assert_not_awaited()
                            if "--working" in sys.argv:
                                await page.call("Emulation.clearDeviceMetricsOverride")
                                await page.call("Page.navigate", url="http://localhost:5173/")
                                await page.click("Парсер")
                                await target_catalog(page, "Працевлаштування")
                                await page.contains("Підтверджені цільові групи")
                        elif "--candidate-verification" in sys.argv:
                            searches = fixture.enterContext(patch("group_discovery_service.discover_public_groups",
                                                                  new_callable=AsyncMock))
                            await exercise_candidate_verification(page, base, client, web, catalog)
                            searches.assert_not_awaited()
                            fixture.sender.assert_not_awaited()
                        elif "--locale" in sys.argv:
                            await check_locale(page, base + "/index.html")
                            if "--working" in sys.argv:
                                await check_locale(page, "http://127.0.0.1:5173/")
                        elif parser_picker:
                            await exercise_parser_picker(page, base)
                            fixture.sender.assert_not_awaited()
                        elif parser_cycle:
                            cycle = await exercise_parser_cycle(page, base, parser_gate)
                            stop_server(server)
                            await task
                            await fixture.engine.dispose()
                            server = uvicorn.Server(uvicorn.Config(main.app, host="127.0.0.1", port=PORT, log_level="warning"))
                            task = asyncio.create_task(server.serve())
                            while not server.started and not task.done():
                                await asyncio.sleep(.1)
                            if not server.started:
                                await task
                                raise RuntimeError("Isolated API unavailable after restart")
                            await exercise_parser_after_restart(page, base, *cycle)
                            fixture.sender.assert_not_awaited()
                        elif group_search:
                            from test_group_discovery import snapshot
                            mock_search = fixture.enterContext(patch("group_discovery_service.discover_public_groups", new_callable=AsyncMock))
                            mock_search.side_effect = [
                                [snapshot(-100000009001, "Відкрита синтетична група", True)],
                                [snapshot(-100000009002, "Закрита синтетична група", False)],
                            ]
                            await exercise_group_search(page, base)
                            assert mock_search.await_count == 2
                            fixture.sender.assert_not_awaited()
                            await check_sections(page, base + "/index.html")
                            if "--working" in sys.argv:
                                await check_sections(page, "http://127.0.0.1:5173/")
                        elif "--benchmark" in sys.argv:
                            from mailing_benchmark import measure
                            await measure(page, fixture, client, base)
                        else:
                            await exercise(page, fixture, base, downloads, video)
                            await check_sections(page, base + "/index.html")
                            if "--working" in sys.argv:
                                await check_sections(page, "http://127.0.0.1:5173/")
                    finally:
                        page.reader.cancel()
                        await asyncio.gather(page.reader, return_exceptions=True)
                if stored_draft is not None:
                    await asyncio.to_thread(chrome.wait, 15)
                    stop_server(server)
                    await task
                    await fixture.engine.dispose()
                    server = uvicorn.Server(uvicorn.Config(main.app, host="127.0.0.1", port=PORT, log_level="warning"))
                    task = asyncio.create_task(server.serve())
                    while not server.started and not task.done():
                        await asyncio.sleep(.1)
                    if not server.started:
                        await task
                        raise RuntimeError("Isolated API unavailable after restart")
                    chrome, endpoint = await launch_chrome(profile, client)
                    async with websockets.connect(endpoint, proxy=None) as socket:
                        page = ChromePage(socket)
                        try:
                            await page.call("Page.navigate", url=base + "/index.html")
                            await page.click("Розсилки в чати")
                            await page.wait("document.querySelector('.mailing-profile-state')?.textContent === 'Чернетка для синхронізації'")
                            stored = await page.request(f"chat-mailings/profiles/{stored_draft['id']}")
                            assert stored == stored_draft
                            memberships = await client.post(f"{base}/api/chat-mailings/sources/memberships",
                                                           json={"account_ids": stored["account_ids"]})
                            assert memberships.status_code == 200 and any(
                                group["telegram_chat_id"] == CHAT for group in memberships.json()
                            )
                            for material in stored["library_materials"]:
                                if material["media_id"]:
                                    photo = await client.get(f"{base}/api/chat-mailings/media/{material['media_id']}")
                                    assert photo.status_code == 200 and photo.content in (png_fixture(), png_fixture(b"\xff\x00\xff"))
                            print("Draft, images and selection survived Chrome and local server restart.", flush=True)
                        finally:
                            page.reader.cancel()
                            await asyncio.gather(page.reader, return_exceptions=True)
        finally:
            release_search.set()
            parser_gate.set()
            if chrome is not None and chrome.poll() is None:
                chrome.terminate()
                await asyncio.to_thread(chrome.wait)
            stop_server(server)
            await task
            # Release discarded SQLite connection objects before Windows removes the fixture directory.
            gc.collect()


def stop_server(server):
    import account_antispam
    account_antispam.STATUS_BUS.close()
    server.should_exit = True


class MailingBrowser(MailingAPITests):
    async def test_browser(self):
        await run(Path(sys.argv[1]).resolve(), self)


if __name__ == "__main__":
    result = unittest.TextTestRunner(verbosity=2).run(unittest.TestSuite([MailingBrowser("test_browser")]))
    sys.exit(not result.wasSuccessful())
