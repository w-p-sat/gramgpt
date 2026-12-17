"""Chrome-сценарій «--account-operations»: масове оформлення профілів, автори повідомлень і праймінг.

Працює на тимчасовій SQLite фікстури з підмінними адаптерами Telegram; реальні сесії не підключаються.
"""
import asyncio
import json
import struct
import zlib
from datetime import timedelta
from unittest.mock import patch

URL = "https://t.me/vocation_euu"
BIO = "Допомагаю знайти роботу в Європі 🇪🇺"
SIZES = ((1366, 768), (1536, 864), (1920, 1080))


def png(size=200):
    """Синтетичне PNG-фото (суцільний колір) для перевірки завантаження без зовнішніх файлів."""
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)
    raw = b"".join(b"\x00" + bytes((40, 120, 90)) * size for _ in range(size))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


def control(selector):
    return f"(document.querySelector('dialog[open]') ?? document).querySelector({json.dumps(selector)})"


async def set_value(page, selector, value):
    """Введення як користувачем: нативний сеттер значення + подія input для React."""
    element = control(selector)
    await page.wait(f"Boolean({element})")
    await page.evaluate(f"""(() => {{ const e = {element};
      Object.getOwnPropertyDescriptor(Object.getPrototypeOf(e), 'value').set.call(e, {json.dumps(value)});
      e.dispatchEvent(new Event(e.tagName === 'SELECT' ? 'change' : 'input', {{ bubbles: true }})); }})()""")


async def tab(page, name):
    selector = (f"[...(document.querySelector('dialog[open]') ?? document).querySelectorAll('[role=tab]')]"
                f".find(e => e.firstChild?.textContent.trim() === {json.dumps(name)})")
    await page.wait(f"Boolean({selector})")
    await page.evaluate(f"({selector}).click()")
    await page.wait(f"({selector}).getAttribute('aria-selected') === 'true'")


async def switch(page, name, value):
    selector = (f"[...(document.querySelector('dialog[open]') ?? document).querySelectorAll('label.ops-switch')]"
                f".find(e => e.querySelector('.ops-switch-text > span')?.textContent.trim() === {json.dumps(name)})"
                "?.querySelector('input')")
    await page.wait(f"Boolean({selector})")
    await page.evaluate(f"(e => {{ if (e.checked !== {json.dumps(value)}) e.click() }})({selector})")
    await page.wait(f"({selector}).checked === {json.dumps(value)}")


async def click_button(page, prefix):
    """Кнопка, текст якої починається з prefix (текст містить лічильник)."""
    selector = (f"[...(document.querySelector('dialog[open]') ?? document).querySelectorAll('button')]"
                f".find(e => !e.disabled && e.getClientRects().length && e.innerText.trim().startsWith({json.dumps(prefix)}))")
    await page.wait(f"Boolean({selector})")
    await page.evaluate(f"void setTimeout(() => ({selector}).click(), 0)")


async def resize(page, width, height):
    await page.call("Emulation.setDeviceMetricsOverride", width=width, height=height, deviceScaleFactor=1, mobile=False)
    await page.evaluate("new Promise(resolve => setTimeout(() => resolve(true), 250))")


async def layout_report(page, checks):
    """Розміри ключових елементів і перевірка, що підписи не накладаються на поля."""
    return json.loads(await page.evaluate(f"""JSON.stringify((() => {{
      const box = s => {{ const e = document.querySelector(s); if (!e) return null; const r = e.getBoundingClientRect();
        return {{ w: Math.round(r.width), h: Math.round(r.height), top: Math.round(r.top), left: Math.round(r.left), bottom: Math.round(r.bottom) }} }};
      const overlaps = [...document.querySelectorAll('.ops-field')].filter(f => f.getClientRects().length).flatMap(f => {{
        const label = f.querySelector(':scope > .ops-label'); const field = f.querySelector(':scope > input, :scope > textarea, :scope > select');
        if (!label || !field) return [];
        const a = label.getBoundingClientRect(), b = field.getBoundingClientRect();
        return a.bottom > b.top + 1 ? [label.textContent] : [] }});
      const styles = s => {{ const e = document.querySelector(s); if (!e) return null; const c = getComputedStyle(e);
        return {{ bg: c.backgroundColor, border: c.borderTopWidth + ' ' + c.borderTopStyle + ' ' + c.borderTopColor, color: c.color, caret: c.caretColor, font: c.fontSize, padding: c.paddingTop }} }};
      const wide = [...document.querySelectorAll('.ops-table-wrap')].filter(w => w.getClientRects().length)
        .map(w => w.scrollWidth > w.clientWidth ? 'scroll' : 'fit');
      const page = document.documentElement.scrollWidth > window.innerWidth + 1;
      return {{ boxes: Object.fromEntries({json.dumps(checks)}.map(s => [s, box(s)])), overlaps, tables: wide, horizontalPageScroll: page,
        styles: Object.fromEntries({json.dumps(checks)}.map(s => [s, styles(s)])) }} }})())"""))


async def exercise_account_operations(page, base, fixture, chat_id):
    import account_operations
    import account_profiles
    import message_authors
    import priming
    from telegram_service import AuthorSource
    from test_account_operations import FakeAuthors, FakePairs, FakeProfiles, author

    for target, name, value in ((account_operations, "PACE", 0.05), (message_authors, "PAGE_PACE", 0),
                                (priming, "OBSERVE_DELAY", 0),
                                (account_profiles, "PHOTO_DIR", fixture.db_path.parent / "profile-photos")):
        fixture.enterContext(patch.object(target, name, value))
    phones = [f"000{index:04d}" for index in range(1, 102)]
    profiles, authors, pairs = FakeProfiles(phones), FakeAuthors(), FakePairs()
    for name in ("read_own_profile", "update_own_profile", "add_profile_photo", "has_profile_photo",
                 "remove_added_photo"):
        fixture.enterContext(patch(f"telegram_account_ops.{name}", getattr(profiles, name)))
    for name in ("read_sender_state", "set_pair_ttl", "observe_pair", "ttl_supported"):
        fixture.enterContext(patch(f"telegram_account_ops.{name}", getattr(pairs, name)))
    for name in ("read_parser_authors_page", "read_chat_admin_ids", "resolve_author_source"):
        fixture.enterContext(patch(f"telegram_service.{name}", getattr(authors, name)))
    now = fixture.aware_now().replace(tzinfo=None)
    second = chat_id + 7
    # ID зростають разом із часом, як в історії Telegram. Автор 2 пише в обох групах.
    authors.histories = {
        chat_id: [author(chat_id, 1, now - timedelta(days=30), 9, username="too_old"),
                  author(chat_id, 2, now - timedelta(days=1), 7, username="anna"),
                  author(chat_id, 3, now - timedelta(hours=20), 7, username="anna"),
                  author(chat_id, 4, now - timedelta(hours=10), 8, username=None),
                  author(chat_id, 5, now - timedelta(hours=9), None, kind="service")]
        + [author(chat_id, 10 + index, now - timedelta(hours=8, minutes=index), 7, username="anna")
           for index in range(120)],
        second: [author(second, 1, now - timedelta(hours=5), 7, username="anna"),
                 author(second, 2, now - timedelta(hours=4), 11, username="boris_ua"),
                 author(second, 3, now - timedelta(hours=3), 12, username="helper_bot", kind="bot")],
    }
    authors.sources = {
        "fixture_group": AuthorSource("available", chat_id, f"Fixture {chat_id}", "fixture_group", "supergroup"),
        "second_group": AuthorSource("available", second, "Друга група", "second_group", "supergroup"),
        "left_group": AuthorSource("not_member", 555, "Покинута група", "left_group", "supergroup"),
        "news_channel": AuthorSource("channel", 556, "Новини", "news_channel", None),
    }
    before = {phone: dict(row) for phone, row in profiles.profiles.items()}
    downloads = fixture.db_path.parent / "downloads"
    downloads.mkdir(exist_ok=True)
    photo = fixture.db_path.parent / "fixture-photo.png"
    photo.write_bytes(png())

    await page.call("Page.enable")
    await page.call("Browser.setDownloadBehavior", behavior="allow", downloadPath=str(downloads))
    await resize(page, 1536, 864)
    await page.call("Page.navigate", url=base + "/index.html")
    await page.evaluate("window.confirm = () => true; window.prompt = () => null; true")

    # ── Сценарій B: оформлення профілів ──
    await page.click("Акаунти")
    await page.click("Оформити профілі")
    await page.contains("Оформлення профілів · Вибрано 0 акаунтів")
    await page.wait("document.querySelector('dialog[open].pe-dialog') && document.querySelectorAll('dialog[open] table[aria-label=\"Акаунти для оформлення\"] tbody tr').length > 0")
    await set_value(page, "input[aria-label='Кількість акаунтів']", "20")
    await page.click("Вибрати 20 акаунтів")
    await page.contains("Вибрано 20 із 101")
    await page.contains("Оформлення профілів · Вибрано 20 акаунтів")
    await page.capture("profiles-1-accounts")
    await page.click("Далі: оформлення →")
    await page.wait("Boolean(document.querySelector('#pe-bio'))")
    # BIO вводиться без шаблону; перегляд оновлюється під час введення.
    await set_value(page, "#pe-bio", "Допомагаю")
    await page.wait("document.querySelector('[data-testid=profile-preview-bio]')?.innerText.includes('Допомагаю')")
    await set_value(page, "#pe-bio", BIO)
    await set_value(page, "#pe-url", "t.me/vocation_euu")
    await page.contains(f"Буде записано як {URL}")
    expected = f"{BIO}\n{URL}"
    await page.wait(f"document.querySelector('[data-testid=profile-preview-bio]')?.innerText.trim() === {json.dumps(expected)}")
    await page.wait("(() => { const bio = document.querySelector('[data-testid=profile-preview-bio]'); const caption = [...document.querySelectorAll('.pe-tg *')]"
                    ".find(e => e.children.length === 0 && e.textContent.trim() === 'Про себе'); return Boolean(bio && caption && "
                    "(bio.compareDocumentPosition(caption) & Node.DOCUMENT_POSITION_FOLLOWING)) })()")
    assert await page.evaluate(f"[...document.querySelectorAll('[data-testid=profile-preview-bio] .pe-tg-link')].some(a => a.textContent === {json.dumps(URL)} && getComputedStyle(a).color !== getComputedStyle(a.parentElement).color)")
    counter = await page.evaluate("document.querySelector('#pe-bio-counter').innerText")
    assert counter == f"{len(expected.encode('utf-16-le')) // 2} / 70", counter
    # Фото: завантаження через поле файлу (вміст перевіряється за сигнатурою).
    document = await page.call("DOM.getDocument")
    node = await page.call("DOM.querySelector", nodeId=document["root"]["nodeId"], selector="input[aria-label='Файл фото профілю']")
    await page.call("DOM.setFileInputFiles", files=[str(photo)], nodeId=node["nodeId"])
    await page.contains("Фото перевірено: 200×200")
    await page.wait("Boolean(document.querySelector('dialog[open] img.pe-photo-large'))")
    layouts = {}
    for width, height in SIZES:
        await resize(page, width, height)
        layouts[f"design-{width}"] = report = await layout_report(page, ["#pe-bio", "#pe-url", ".pe-dialog", ".pe-footer", ".pe-preview-card"])
        bio = report["boxes"]["#pe-bio"]
        assert bio and bio["h"] >= 180 and bio["w"] >= 300, (width, bio)
        assert report["boxes"]["#pe-url"]["h"] >= 44, (width, report["boxes"]["#pe-url"])
        assert not report["overlaps"], (width, report["overlaps"])
        assert report["styles"]["#pe-bio"]["bg"] not in ("rgba(0, 0, 0, 0)", "transparent"), report["styles"]
        footer, dialog = report["boxes"][".pe-footer"], report["boxes"][".pe-dialog"]
        assert footer["bottom"] <= dialog["bottom"] + 1 and footer["bottom"] <= height, (width, footer, dialog)
        await page.capture(f"profiles-2-design-{width}x{height}")
        # Прокрутка тіла модального вікна: нижня панель лишається видимою.
        await page.evaluate("document.querySelector('dialog[open] .pe-body').scrollTop = 99999; true")
        await page.evaluate("new Promise(resolve => setTimeout(() => resolve(true), 100))")
        footer = await page.evaluate("JSON.stringify(document.querySelector('dialog[open] .pe-footer').getBoundingClientRect())")
        assert json.loads(footer)["bottom"] <= height + 1, (width, footer)
        await page.capture(f"profiles-2-design-scrolled-{width}x{height}")
        await page.evaluate("document.querySelector('dialog[open] .pe-body').scrollTop = 0; true")
    await resize(page, 1536, 864)
    await click_button(page, "Перевірити й переглянути (20)")
    await page.wait("[...document.querySelectorAll('dialog[open] button')].some(b => b.innerText.trim() === 'Застосувати до 20 акаунтів' && !b.disabled)")
    await page.contains("Готово до оновлення")
    await page.capture("profiles-3-review")
    await page.click("Застосувати до 20 акаунтів")
    await page.wait("[...document.querySelectorAll('dialog[open] .ops-stat')].some(s => s.firstChild.textContent === 'Успішно' && s.lastChild.textContent === '20')")
    await page.contains("Відкрити історію змін")
    changed = [phone for phone in phones if profiles.profiles[phone]["about"] != before[phone]["about"]]
    assert len(changed) == 20, len(changed)
    for phone in phones:
        row = profiles.profiles[phone]
        if phone in changed:
            assert row["about"] == expected and len(row["photos"]) == 1, row
            assert row["first_name"] == before[phone]["first_name"], "порожнє ім'я нічого не змінює"
        else:
            assert row == before[phone], phone
    await page.capture("profiles-4-applied")
    # Стан переживає оновлення сторінки.
    await page.call("Page.reload")
    await page.evaluate("window.confirm = () => true; window.prompt = () => null; true")
    await page.click("Оформити профілі")
    await page.contains("Оформлення профілів · Вибрано 20 акаунтів")
    await page.click("Відкрити історію змін")
    await page.wait("Boolean(document.querySelector('dialog[open] table[aria-label^=\"Історія змін\"]'))")
    await page.contains(BIO)
    await page.capture("profiles-5-history")
    await click_button(page, "Відновити попереднє оформлення (20)")
    await page.wait("[...document.querySelectorAll('dialog[open] button')].some(b => b.innerText.trim() === 'Відновити 20 акаунтів' && !b.disabled)")
    await page.click("Відновити 20 акаунтів")
    await page.wait("[...document.querySelectorAll('dialog[open] .ops-stat')].some(s => s.firstChild.textContent === 'Успішно' && s.lastChild.textContent === '20')")
    assert all(profiles.profiles[phone]["about"] == before[phone]["about"] for phone in phones)
    await page.capture("profiles-6-restored")
    await page.click("✕ Закрити")
    await page.wait("!document.querySelector('dialog[open].pe-dialog')")

    # ── Сценарій A: автори повідомлень ──
    await page.click("Парсер")
    await page.click("02. Внутрішній пошук Telegram")
    await page.fill("Один запит на рядок", "Вакансії водіїв")
    await page.click("Автори повідомлень")
    await tab(page, "Новий парсинг")
    await page.wait("Boolean(document.querySelector('#ma-sources'))")
    await page.click("Вибрати акаунт")
    await page.pick_account(1)
    await page.click("Зберегти акаунти")
    await page.wait("!document.querySelector('dialog[open]')")
    pasted = "@fixture_group\nhttps://t.me/second_group\nt.me/fixture_group\nleft_group\nnews_channel\nhttps://t.me/+invite\n@x"
    await set_value(page, "#ma-sources", pasted)
    await page.wait("""(() => { const stats = Object.fromEntries([...document.querySelectorAll('.ma-counters .ops-stat')]
        .map(s => [s.firstChild.textContent, s.lastChild.textContent])); return stats['Всього'] === '7' && stats['Унікальних'] === '4'
        && stats['Дублікатів'] === '1' && stats['Некоректних'] === '2' })()""")
    await page.click("Прибрати дублікати")
    await page.wait("document.querySelector('#ma-sources').value.split('\\n').filter(line => line.includes('fixture_group')).length === 1")
    await page.click("Перевірити доступність чатів")
    await page.wait("[...document.querySelectorAll('.ma-check .ops-badge')].some(b => b.innerText === 'Доступно: 2')")
    await page.contains("Недоступно: 2")
    await page.contains("Некоректних: 2")
    await page.contains("Акаунт не є учасником")
    await page.fill_named("Дозвіл для fixture_group", "contacts")
    await page.fill_named("Дозвіл для second_group", "contacts")
    await page.wait("[...document.querySelectorAll('select.ma-permission')].every(s => s.value === 'contacts')")
    await page.evaluate("document.querySelector('.ma-check').scrollIntoView({block: 'center'}); true")
    await page.capture("authors-1-check")
    await switch(page, "Виключати ботів", True)
    await set_value(page, "#ma-period", "7d")
    for width, height in SIZES:
        await resize(page, width, height)
        layouts[f"authors-{width}"] = report = await layout_report(page, ["#ma-sources", "#ma-name", ".ma-side"])
        assert report["boxes"]["#ma-sources"]["h"] >= 260, report["boxes"]
        assert not report["overlaps"], report["overlaps"]
        assert not report["horizontalPageScroll"], width
        await page.capture(f"authors-1-new-{width}x{height}")
    await resize(page, 1536, 864)
    # Пауза до першої сторінки, щоб перевірити керування.
    authors.gate = asyncio.Event()
    await page.click("Запустити парсинг")
    await page.wait("[...document.querySelectorAll('.ma-page [role=tab]')].find(t => t.getAttribute('aria-selected') === 'true')?.firstChild.textContent === 'Активні завдання'")
    await page.contains("Поточний чат")
    await page.click("Пауза")
    authors.gate.set()
    await page.contains("Призупинено")
    await page.capture("authors-2-paused")
    await page.click("Продовжити")
    await page.contains("Активних завдань немає")
    await tab(page, "Результати")
    await page.contains("@anna")
    await page.contains("@boris_ua")
    assert not await page.evaluate("document.body.innerText.includes('too_old') || document.body.innerText.includes('helper_bot')")
    await page.wait("""[...document.querySelectorAll('.ops-stat')].some(s => s.firstChild.textContent === 'Унікальних авторів' && s.lastChild.textContent === '3')""")
    anna = await page.evaluate("[...document.querySelectorAll('table[aria-label=\"Автори повідомлень\"] tbody tr')].find(r => r.innerText.includes('@anna'))?.innerText")
    assert "123" in anna and "\t2\t" in anna, anna  # 2 + 120 у першій групі та 1 у другій; два чати
    await page.capture("authors-3-results")
    for width, height in SIZES[:1]:
        await resize(page, width, height)
        layouts[f"results-{width}"] = await layout_report(page, ["table[aria-label='Автори повідомлень']"])
        await page.capture(f"authors-3-results-{width}x{height}")
    await resize(page, 1536, 864)
    for target in ("txt", "csv"):
        (downloads / f"message-authors-x.{target}").unlink(missing_ok=True)
        await page.click(f"Завантажити {target.upper()}")
    for _ in range(100):
        files = {path.suffix: path for path in downloads.glob("message-authors-*") if path.suffix in (".txt", ".csv")}
        if len(files) == 2:
            break
        await asyncio.sleep(0.1)
    text = files[".txt"].read_bytes().decode("utf-8")
    assert text.split("\n") == ["@anna", "@boris_ua"], text
    table = files[".csv"].read_bytes()
    assert table.startswith(b"\xef\xbb\xbf") and b"\r\n" in table, table[:80]
    lines = table.decode("utf-8-sig").split("\r\n")
    assert lines[0] == "№;Username;Повідомлень;Кількість чатів;Перша активність;Остання активність", lines[0]
    assert lines[1].startswith("1;anna;123;2;"), lines[1]
    # Результати й налаштування переживають оновлення сторінки.
    await page.call("Page.reload")
    await page.contains("@anna")
    await tab(page, "Історія")
    await page.contains("Відкрити результати")
    await tab(page, "Журнал")
    await set_value(page, "#ma-job", await page.evaluate("[...document.querySelectorAll('#ma-job option')][1].value"))
    await page.contains("Продовжено")
    await page.capture("authors-4-journal")
    await tab(page, "Новий парсинг")
    assert "second_group" in await page.evaluate("document.querySelector('#ma-sources').value")
    await page.click("Пошук груп")
    value = await page.wait("""(() => {
        const label = [...document.querySelectorAll('label')].find(e => [...e.childNodes].filter(n => n.nodeType === 3)
            .map(n => n.textContent).join('').trim() === 'Один запит на рядок');
        const field = label?.control ?? label?.querySelector('textarea,input');
        return field && field.getClientRects().length ? JSON.stringify(field.value) : null })()""")
    assert json.loads(value) == "Вакансії водіїв", value
    (fixture.db_path.parent / "layout-report.json").write_text(json.dumps(layouts, ensure_ascii=False, indent=1), encoding="utf-8")
    import os
    if os.environ.get("MAILING_SCREENSHOTS"):
        from pathlib import Path
        (Path(os.environ["MAILING_SCREENSHOTS"]) / "layout-report.json").write_text(
            json.dumps(layouts, ensure_ascii=False, indent=1), encoding="utf-8")
    await resize(page, 1500, 1400)

    # Праймінг: типово симуляція; реальний тест — лише пара власних акаунтів на підмінному клієнті.
    await page.click("Праймінг")
    await page.contains("Симуляція без мережі")
    assert await page.evaluate("[...document.querySelectorAll('input[name=priming-mode]')][0].checked")
    await page.fill("Пари для симуляції", "будь-хто; @сторонній")
    await page.click("Запустити симуляцію (1)")
    await page.contains("Симуляція — не перевірено в Telegram")
    assert pairs.calls == [], "симуляція не звертається до Telegram"
    await page.click("Новий тест")
    await page.evaluate("[...document.querySelectorAll('input[name=priming-mode]')][1].click()")
    await page.fill("Відправник", "1")
    await page.fill("Отримувач (власний акаунт)", "2")
    await page.click("Перевірити пару (лише читання)")
    await page.contains("Початковий таймер: вимкнено")
    await page.fill("Розумію, що в діалозі пари з'являться службові записи", True)
    await page.fill("Підтверджую запуск реального тесту", True)
    await page.click("Запустити тест")
    await page.wait("""[...document.querySelectorAll('table[aria-label="Етапи тесту"] tr')]
        .some(row => row.innerText.startsWith('Таймер відновлено') && row.innerText.includes('Так'))""")
    await page.contains("Push-сповіщення")
    assert pairs.ttl == 0
    await page.capture("priming-real-pair")
    await page.click("Журнал")
    await page.contains("Запит на ввімкнення таймера")
    fixture.sender.assert_not_awaited()
    print("Account operations: profiles 20/101 + restore, authors (check, pause/resume, TXT/CSV), priming passed.", flush=True)
    return json.dumps({"profiles": 20})
