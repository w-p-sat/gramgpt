"""Chrome-сценарій «--priming»: приймальна перевірка модуля «Праймінг» (26 кроків).

Тимчасова SQLite фікстури, підмінні клієнти Telegram; симуляція не робить жодного виклику Telegram.
Знімки екрана — у MAILING_SCREENSHOTS (три роздільні здатності для десяти екранів).
"""
import asyncio
import json
from unittest.mock import patch

from browser_operations_smoke import SIZES, click_button, layout_report, resize, set_value, switch, tab

BAD = ["not a username", "https://t.me/+invite_hash", "@ab"]


def recipients():
    """100 унікальних username у різних формах + 5 повторів (інший регістр, посилання) + 3 некоректні рядки."""
    names = [f"user_alpha_{index:03d}" for index in range(100)]
    lines = []
    for index, name in enumerate(names):
        lines.append([f"@{name}", name, f"https://t.me/{name}", f"t.me/{name}"][index % 4])
    lines[10:10] = ["@USER_ALPHA_000", "t.me/user_alpha_001", "User_Alpha_002", "@user_alpha_003", "https://t.me/user_alpha_004"]
    lines[40:40] = BAD
    return names, "\n".join(lines)


async def shots(page, name, prepare=None):
    """Знімок одного екрана в трьох роздільних здатностях + перевірка розкладки."""
    reports = {}
    for width, height in SIZES:
        await resize(page, width, height)
        if prepare:
            await prepare()
        report = await layout_report(page, [".pr-page", ".pr-recipients", "dialog[open]"])
        assert not report["overlaps"], (name, width, report["overlaps"])
        assert not report["horizontalPageScroll"], (name, width)
        reports[f"{width}"] = report
        await page.capture(f"priming-{name}-{width}x{height}")
    await resize(page, 1536, 864)
    return reports


async def scroll_to(page, selector):
    await page.evaluate(f"(e => {{ e?.scrollIntoView({{block: 'start'}}); return true }})(document.querySelector({json.dumps(selector)}))")


async def scroll_text(page, text):
    await page.evaluate(f"""(() => {{ const e = [...document.querySelectorAll('h3')].find(h => h.textContent.trim() === {json.dumps(text)});
      e?.scrollIntoView({{block: 'start'}}); window.scrollBy(0, -12); return true }})()""")


async def stat(page, label):
    return await page.evaluate(f"""(() => {{ const s = [...document.querySelectorAll('.ops-stat')]
      .find(e => e.querySelector('span')?.textContent.trim() === {json.dumps(label)}); return s?.querySelector('strong')?.textContent }})()""")


async def wait_stat(page, label, value):
    await page.wait(f"""[...document.querySelectorAll('.ops-stat')].find(e => e.querySelector('span')?.textContent.trim() === {json.dumps(label)})
      ?.querySelector('strong')?.textContent === {json.dumps(str(value))}""")


async def gap(page, label, hours, minutes, seconds):
    for unit, value in (("год", hours), ("хв", minutes), ("сек", seconds)):
        await set_value(page, f"input[aria-label='{label}: {unit}']", str(value))


async def downloaded(downloads, pattern, timeout=15):
    async with asyncio.timeout(timeout):
        while True:
            found = [path for path in downloads.glob(pattern) if not path.name.endswith(".crdownload")]
            if found:
                await asyncio.sleep(0.3)
                return found[0]
            await asyncio.sleep(0.2)


async def exercise_priming(page, base, fixture):
    import priming
    import priming_batch
    from test_account_operations import FakePairs, FakeProfiles

    fixture.enterContext(patch.object(priming, "OBSERVE_DELAY", 0))
    fixture.enterContext(patch.object(priming_batch, "SIM_ACTION_SECONDS", 1))
    profiles, pairs = FakeProfiles([f"000{index:04d}" for index in range(1, 102)]), FakePairs()
    fixture.enterContext(patch("telegram_account_ops.read_own_profile", profiles.read_own_profile))
    for name in ("read_sender_state", "set_pair_ttl", "observe_pair", "ttl_supported"):
        fixture.enterContext(patch(f"telegram_account_ops.{name}", getattr(pairs, name)))
    downloads = fixture.db_path.parent / "downloads"
    downloads.mkdir(exist_ok=True)
    layouts = {}
    names, text = recipients()

    await page.call("Page.enable")
    await page.call("Browser.setDownloadBehavior", behavior="allow", downloadPath=str(downloads))
    await resize(page, 1536, 864)
    await page.call("Page.navigate", url=base + "/index.html")
    await page.evaluate("window.confirm = () => true; window.prompt = () => null; true")

    # 1–2. Розділ відкривається на «Новий тест» у режимі симуляції з типовою назвою.
    await page.click("Праймінг")
    await page.wait("document.querySelector('.pr-page [role=tab][aria-selected=true]')?.firstChild.textContent === 'Новий тест'")
    await page.contains("Акаунти-відправники")
    await page.wait("document.querySelector('.pr-header .ops-badge')?.textContent.includes('Симуляція')")
    await page.wait("[...document.querySelectorAll('.pr-page input')].some(e => e.value === 'Праймінг №1')")
    layouts["new-empty"] = await shots(page, "01-new-empty")

    # 3. Вибір відправників: пошук, «Лише доступні», рівно перші 10, чипи «+ ще 2».
    await page.click("Вибрати акаунти")
    await page.wait("document.querySelectorAll('dialog[open] table[aria-label=\"Акаунти\"] tbody tr').length >= 101")
    await set_value(page, "input[type=search]", "Recruiter 100")
    await page.wait("document.querySelectorAll('dialog[open] table[aria-label=\"Акаунти\"] tbody tr').length === 1")
    await set_value(page, "input[type=search]", "")
    await switch(page, "Лише доступні", True)
    await set_value(page, "input[aria-label='Кількість акаунтів']", "10")
    await page.click("Вибрати перші 10")
    await page.contains("Зберегти вибір (10)")
    layouts["picker"] = await shots(page, "02-account-picker")
    await page.click("Зберегти вибір (10)")
    await page.wait("!document.querySelector('dialog[open]')")
    await page.contains("+ ще 2")
    await page.click("+ ще 2")
    await page.wait("document.querySelectorAll('.pr-chip:not(.pr-chip-more)').length === 10")
    await page.click("Згорнути")

    # 4. Вставлення 108 рядків: лічильники без мережевих запитів до Telegram.
    await set_value(page, "textarea[aria-label='Отримувачі']", text)
    await wait_stat(page, "Всього рядків", 108)
    assert (await stat(page, "Унікальних"), await stat(page, "Дублікатів"), await stat(page, "Некоректних")) == ("100", "5", "3")
    await page.contains("100 / 100")
    await page.contains("Рядок 41:")
    await page.wait("document.querySelector('.pr-launch')?.disabled")
    # 5. Прибрати дублікати: некоректні рядки лишаються для виправлення.
    await click_button(page, "Прибрати дублікати")
    await wait_stat(page, "Дублікатів", 0)
    assert await stat(page, "Некоректних") == "3"
    # 6. Виправлення некоректних рядків.
    fixed = "\n".join(line for line in (await page.evaluate("document.querySelector('.pr-recipients').value")).split("\n") if line not in BAD)
    await set_value(page, "textarea[aria-label='Отримувачі']", fixed)
    await wait_stat(page, "Некоректних", 0)
    await wait_stat(page, "Всього рядків", 100)

    # 7. Інтервали: нульова пауза блокує запуск, потім 00:00:02 і 00:00:05.
    await gap(page, "Пауза між стартами акаунтів", 0, 0, 0)
    await page.contains("Пауза не може бути нульовою: акаунти стартували б одночасно.")
    await page.wait("document.querySelector('.pr-launch')?.disabled")
    await gap(page, "Пауза між стартами акаунтів", 0, 0, 2)
    await gap(page, "Пауза між діями одного акаунта", 0, 0, 5)
    await page.contains("№2 — через 2 с")
    await page.contains("не раніше ніж через 5 с")
    await set_value(page, "input[aria-label='Пауза між діями одного акаунта: хв']", "75")
    await page.contains("Хвилини: ціле число від 0 до 59.")
    await set_value(page, "input[aria-label='Пауза між діями одного акаунта: хв']", "0")

    # 8. Попередній розклад: 8 рядків, «Показати всі акаунти», «Згорнути».
    await page.wait("document.querySelectorAll('table[aria-label=\"Попередній розклад\"] tbody tr').length === 8")
    await page.wait("document.querySelector('.pr-summary')?.innerText.includes('100')")
    await click_button(page, "Показати всі акаунти (10)")
    await page.wait("document.querySelectorAll('table[aria-label=\"Попередній розклад\"] tbody tr').length === 10")
    assert await page.evaluate("document.querySelectorAll('.pr-time[data-kind=first]').length === 10")
    layouts["preview"] = await shots(page, "03-preview", lambda: scroll_text(page, "Попередній розклад"))
    await page.click("Згорнути")

    # 9. Робочі години: вимкнення «Цілодобово», 24-годинні поля, дні; повернення до цілодобового режиму.
    await switch(page, "Цілодобово", False)
    await page.contains("Початок роботи")
    await set_value(page, "input[placeholder='ГГ:ХХ']", "22:00")
    await page.contains("Нічне вікно")
    await page.click("Нд")
    await page.wait("document.querySelector('.pr-day[aria-pressed=false]')?.textContent === 'Нд'")
    layouts["intervals"] = await shots(page, "04-intervals", lambda: scroll_text(page, "Інтервали роботи"))
    await page.click("Нд")
    await switch(page, "Цілодобово", True)
    await page.wait("!document.querySelector('.pr-launch')?.disabled")
    assert pairs.calls == [], "введення й розклад не звертаються до Telegram"

    # 10–12. Збереження чернетки, оновлення сторінки, відкриття чернетки.
    await page.click("Зберегти чернетку")
    await page.contains("Усі зміни збережено")
    await page.call("Page.reload")
    await page.evaluate("window.confirm = () => true; true")
    await page.wait("document.querySelector('.pr-counter')?.textContent === '100 / 100'")
    await page.click("Відкрити чернетку")
    await page.wait("document.querySelectorAll('dialog[open] table[aria-label=\"Чернетки\"] tbody tr').length === 1")
    layouts["drafts"] = await shots(page, "05-drafts")
    await page.click("Відкрити")
    await page.wait("!document.querySelector('dialog[open]')")
    await page.contains("Відкрито серверну чернетку")
    await wait_stat(page, "Унікальних", 100)

    # 13. Нижня панель дій і остаточний огляд реального режиму (без запуску).
    await page.click("Перевірка власних акаунтів")
    await page.contains("Підтвердження власності отримувачів")
    await page.contains("PRIMING_VERIFY_BOT_TOKEN")
    await page.contains("Без підтвердження (100)")
    await page.click("Додати власні акаунти GramGPT")
    await page.evaluate("""(() => { const box = [...document.querySelectorAll('dialog[open] label.ops-check')].slice(0, 2);
      box.forEach(label => label.querySelector('input').click()); return true })()""")
    await click_button(page, "Підтвердити (2)")
    await page.wait("document.querySelectorAll('table[aria-label=\"Підтверджені отримувачі\"] tbody tr').length === 2")
    layouts["verification"] = await shots(page, "06-verification", lambda: scroll_text(page, "Підтвердження власності отримувачів"))
    await page.click("Симуляція")
    await page.contains("Локальна симуляція")

    # 14. Запуск симуляції → «Завдання», лічильник активних.
    await page.click("Запустити симуляцію")
    await page.wait("document.querySelector('.pr-page [role=tab][aria-selected=true]')?.firstChild.textContent === 'Завдання'")
    await page.wait("document.querySelector('.pr-page [role=tab] .ops-count')?.textContent === '1'")
    # 15. Зворотний відлік ЧЧ:ХХ:СС оновлюється локально.
    await page.wait("[...document.querySelectorAll('.pr-countdown')].some(e => /^\\d\\d:\\d\\d:\\d\\d$/.test(e.textContent))")
    # 16. Пауза одного акаунта: інші продовжують.
    await page.wait("document.querySelectorAll('table[aria-label=\"Акаунти завдання\"] tbody tr').length === 10")
    await page.evaluate("""(() => { const row = document.querySelector('table[aria-label="Акаунти завдання"] tbody tr');
      [...row.querySelectorAll('button')].find(b => b.textContent === 'Пауза').click(); return true })()""")
    await page.wait("""document.querySelector('table[aria-label="Акаунти завдання"] tbody tr')?.innerText.includes('На паузі')""")
    first_done = await page.evaluate("document.querySelector('table[aria-label=\"Акаунти завдання\"] tbody tr td:nth-child(4)').textContent")
    done_before = int(await stat(page, "Виконано"))
    await page.wait(f"Number([...document.querySelectorAll('.ops-stat')].find(e => e.querySelector('span')?.textContent === 'Виконано')?.querySelector('strong').textContent) >= {done_before + 3}")
    assert await page.evaluate("document.querySelector('table[aria-label=\"Акаунти завдання\"] tbody tr td:nth-child(4)').textContent") == first_done, "пауза акаунта зберігається"
    layouts["tasks"] = await shots(page, "07-tasks-running")
    # 17. Продовження акаунта.
    await page.evaluate("""(() => { const row = document.querySelector('table[aria-label="Акаунти завдання"] tbody tr');
      [...row.querySelectorAll('button')].find(b => b.textContent === 'Продовжити').click(); return true })()""")
    await page.wait("""!document.querySelector('table[aria-label="Акаунти завдання"] tbody tr')?.innerText.includes('На паузі')""")
    # Деталі акаунта.
    await page.evaluate("""(() => { [...document.querySelectorAll('table[aria-label="Акаунти завдання"] button')].find(b => b.textContent === 'Деталі').click(); return true })()""")
    await page.contains("Останній старт:")
    # 18. Пауза й продовження всього завдання.
    await page.click("Пауза")
    await page.wait("document.querySelector('.ops-card .ops-card-head .ops-badge')?.textContent === 'На паузі'")
    # Дія, що вже виконувалася в момент паузи, завершується; нові не починаються.
    await page.wait("!document.querySelector('table[aria-label=\"Акаунти завдання\"]')?.innerText.includes('Виконується')")
    await asyncio.sleep(2)
    frozen = await stat(page, "Виконано")
    await asyncio.sleep(4)
    assert await stat(page, "Виконано") == frozen, "на паузі дії не виконуються"
    await page.click("Продовжити")
    await page.wait("document.querySelector('.ops-card .ops-card-head .ops-badge')?.textContent !== 'На паузі'")
    # 19. Завершення.
    async with asyncio.timeout(150):
        while await page.evaluate("document.querySelector('.ops-card .ops-card-head .ops-badge')?.textContent") != "Завершено":
            await asyncio.sleep(1)
    await wait_stat(page, "Прогрес", "100%")
    assert await stat(page, "Виконано") == "100" and await stat(page, "Помилки") == "0"
    assert pairs.calls == [], "симуляція не робить жодного виклику Telegram"
    layouts["tasks-done"] = await shots(page, "08-tasks-completed")
    await page.wait("!document.querySelector('.pr-page [role=tab] .ops-count')")

    # 20. Результати: 100 рядків, сторінки по 50, фільтри, пошук, сортування.
    await page.click("Переглянути результати")
    await page.wait("document.querySelector('.pr-page [role=tab][aria-selected=true]')?.firstChild.textContent === 'Результати'")
    await page.contains("Рядки 1–50 з 100")
    await page.click("Наступна →")
    await page.contains("Рядки 51–100 з 100")
    await page.click("Підтверджені події")
    await page.contains("Результатів немає")
    await page.click("Симуляція")
    await page.contains("Рядки 1–50 з 100")
    await set_value(page, "input[placeholder='@username']", "user_alpha_07")
    await page.wait("document.querySelectorAll('table[aria-label=\"Результати праймінгу\"] tbody tr').length === 10")
    await page.evaluate("[...document.querySelectorAll('table[aria-label=\"Результати праймінгу\"] th button')].find(b => b.textContent.startsWith('Отримувач')).click(), true")
    await page.wait("document.querySelector('table[aria-label=\"Результати праймінгу\"] th[aria-sort]')?.getAttribute('aria-sort') === 'ascending'")
    first = await page.evaluate("document.querySelector('table[aria-label=\"Результати праймінгу\"] tbody tr td:nth-child(2)').textContent")
    assert first.startswith("@user_alpha_070"), first
    await page.evaluate("document.querySelector('table[aria-label=\"Результати праймінгу\"] tbody tr').click(), true")
    await page.contains("Запит прийнято:")
    layouts["results"] = await shots(page, "09-results")
    await set_value(page, "input[placeholder='@username']", "")
    await page.click("Усі")
    # 21–22. CSV і TXT.
    await click_button(page, "Завантажити CSV")
    table = (await downloaded(downloads, "priming-results-*.csv")).read_bytes()
    assert table.startswith(b"\xef\xbb\xbf") and b"\r\n" in table, table[:60]
    lines = table.decode("utf-8-sig").strip().split("\r\n")
    assert lines[0].startswith("№;Завдання;Режим;Отримувач;Відправник") and len(lines) == 101, (lines[0], len(lines))
    assert all(";Симуляція;" in line for line in lines[1:]), lines[1]
    await click_button(page, "Завантажити TXT")
    txt = (await downloaded(downloads, "priming-results-*.txt")).read_text(encoding="utf-8")
    assert len(txt.splitlines()) == 100 and "Симуляція" in txt, txt[:200]

    # 23. Журнал: кольорові рівні, фільтр за подією, вивантаження.
    await tab(page, "Журнал")
    await page.contains("Дію виконано")
    await page.wait("Boolean(document.querySelector('.pr-level[data-level=success]') && document.querySelector('.pr-level[data-level=warning]'))")
    await page.fill_named("Тип події", "account_paused")
    await page.wait("[...document.querySelectorAll('table[aria-label=\"Журнал праймінгу\"] tbody tr')].every(r => r.innerText.includes('Акаунт призупинено'))")
    layouts["journal"] = await shots(page, "10-journal")
    await click_button(page, "Експортувати журнал")
    log = (await downloaded(downloads, "priming-log*.csv")).read_text(encoding="utf-8-sig")
    assert "Акаунт призупинено" in log and "session" not in log.lower(), log[:300]
    await page.fill_named("Тип події", "")

    # 24. Історія: дублювання створює неактивну чернетку.
    await tab(page, "Завдання")
    await page.wait("document.querySelectorAll('table[aria-label=\"Історія завдань\"] tbody tr').length === 1")
    layouts["history"] = await shots(page, "11-history", lambda: scroll_text(page, "Історія завдань"))
    await page.evaluate("[...document.querySelectorAll('table[aria-label=\"Історія завдань\"] button')].find(b => b.textContent === 'Дублювати').click(), true")
    await page.wait("document.querySelector('.pr-page [role=tab][aria-selected=true]')?.firstChild.textContent === 'Новий тест'")
    await page.wait("[...document.querySelectorAll('.pr-page input')].some(e => e.value.endsWith('(копія)'))")
    await wait_stat(page, "Унікальних", 100)
    tasks = await page.evaluate(f"fetch('{base}/api/priming/tasks').then(r => r.json()).then(rows => rows.length)")
    assert tasks == 1, "дублювання нічого не запускає"

    # 25. Вкладка зберігається після оновлення сторінки.
    await tab(page, "Результати")
    await page.call("Page.reload")
    await page.wait("document.querySelector('.pr-page [role=tab][aria-selected=true]')?.firstChild.textContent === 'Результати'")

    # 26. Збережений тест пари власних акаунтів (підмінний клієнт): перегляд, підтвердження, відновлення таймера.
    await page.click("Тест пари акаунтів")
    await page.wait("document.querySelectorAll('dialog[open] select[aria-label=\"Відправник\"] option').length > 2")
    await page.fill_named("Відправник", "1")
    await page.fill_named("Отримувач (власний акаунт)", "2")
    await page.click("Перевірити пару (лише читання)")
    await page.contains("Початковий таймер: вимкнено")
    await page.wait("document.querySelectorAll('dialog[open] label.ops-check').length === 2")
    await page.evaluate("[...document.querySelectorAll('dialog[open] label.ops-check input')].forEach(e => e.click()), true")
    await page.click("Запустити тест")
    await page.contains("Таймер відновлено: Так")
    assert pairs.ttl == 0
    layouts["pair"] = await shots(page, "12-pair-test")
    await page.click("✕ Закрити")
    fixture.sender.assert_not_awaited()

    import os
    if os.environ.get("MAILING_SCREENSHOTS"):
        from pathlib import Path
        (Path(os.environ["MAILING_SCREENSHOTS"]) / "priming-layout-report.json").write_text(
            json.dumps(layouts, ensure_ascii=False, indent=1), encoding="utf-8")
    print("Chrome priming: 26 steps — senders, 100 recipients, intervals, preview, drafts, simulation "
          "with pause/resume, results CSV/TXT, journal, history, pair test passed.", flush=True)


async def seed_picker_accounts(fixture):
    """Як у робочих даних: 38 підключених акаунтів, 37 без username, 12 з антиспам-обмеженням,
    папка лише в частини акаунтів, доступність невідома."""
    import sqlite3
    from contextlib import closing
    moment = fixture.aware_now().replace(tzinfo=None).isoformat(sep=" ")
    with closing(sqlite3.connect(fixture.db_path)) as db, db:
        db.execute("PRAGMA foreign_keys=OFF")
        db.execute("DELETE FROM telegram_accounts WHERE id > 38")
        db.execute("UPDATE telegram_accounts SET name='Account ' || id, username=NULL, status='connected', enabled=1")
        db.execute("UPDATE telegram_accounts SET username='only_user' WHERE id=1")
        db.execute("DELETE FROM telegram_account_availability")
        db.execute("DELETE FROM telegram_account_folder_members")
        db.execute("INSERT INTO telegram_account_folders(name, created_at) VALUES ('Основні', ?)", (moment,))
        folder = db.execute("SELECT id FROM telegram_account_folders WHERE name='Основні'").fetchone()[0]
        db.executemany("INSERT INTO telegram_account_folder_members(account_id, folder_id) VALUES (?, ?)",
                       [(index, folder) for index in range(5, 15)])
        db.executemany("INSERT OR REPLACE INTO telegram_account_antispam(account_id, state, source, checked_at, changed_at) "
                       "VALUES (?, 'spam_block', 'spambot', ?, ?)", [(index, moment, moment) for index in range(27, 39)])


PICKER_ROWS = "document.querySelectorAll('dialog[open] table[aria-label=\"Акаунти\"] tbody tr').length"


async def picker_rows(page, count):
    await page.wait(f"{PICKER_ROWS} === {count}")


async def exercise_priming_picker(page, base, fixture):
    """Відкриття вікна «Вибрати акаунти» в обох режимах на даних із null-полями."""
    import os
    from pathlib import Path
    await seed_picker_accounts(fixture)
    await page.call("Page.enable")
    await page.call("Page.addScriptToEvaluateOnNewDocument", source="""window.smokeErrors = [];
      window.addEventListener('error', event => window.smokeErrors.push(String(event.error?.stack ?? event.message)));
      window.addEventListener('unhandledrejection', event => window.smokeErrors.push(String(event.reason)));
      const original = console.error;
      console.error = (...args) => { window.smokeErrors.push(args.map(String).join(' ')); original(...args) };""")
    await resize(page, 1536, 864)
    await page.call("Page.navigate", url=base + "/index.html")
    await page.click("Праймінг")
    await page.contains("Акаунти-відправники")
    accounts = json.loads(await page.evaluate(f"fetch('{base}/api/priming/batch/accounts').then(r => r.text())"))
    assert len(accounts) == 38 and sum(row["eligible"] for row in accounts) == 26, len(accounts)
    assert sum(row["username"] is None for row in accounts) == 37
    assert await page.evaluate("document.querySelector('.pr-recipients').value") == "", "поле отримувачів порожнє"

    for mode, label in (("simulation", "Симуляція"), ("real", "Перевірка власних акаунтів")):
        await page.click(label)
        await page.click("Вибрати акаунти")
        await page.wait("Boolean(document.querySelector('dialog[open].pr-dialog'))")
        # Регресія: вікно не має закриватися одразу після відкриття.
        await asyncio.sleep(1.2)
        assert await page.evaluate("Boolean(document.querySelector('dialog[open].pr-dialog'))"), f"{mode}: вікно закрилося"
        await picker_rows(page, 26 if mode == "real" else 38)
        await switch(page, "Лише доступні", False)
        await picker_rows(page, 38)
        # Акаунти без username показано за назвою й ID.
        row = await page.evaluate("""[...document.querySelectorAll('dialog[open] table[aria-label="Акаунти"] tbody tr')]
            .find(r => r.children[2].textContent === '3')?.innerText""")
        assert row and "Account 3" in row and "—" in row, row
        restricted = await page.evaluate("""[...document.querySelectorAll('dialog[open] table[aria-label="Акаунти"] tbody tr')]
            .filter(r => r.innerText.includes('Антиспам-обмеження')).length""")
        assert restricted == 12, restricted
        if mode == "real":
            disabled = await page.evaluate("""[...document.querySelectorAll('dialog[open] table[aria-label="Акаунти"] tbody tr')]
                .filter(r => r.querySelector('input[type=checkbox]').disabled).length""")
            assert disabled == 12, f"недоступні акаунти не можна вибрати для реальної перевірки: {disabled}"
        await page.capture(f"priming-picker-{mode}-all")
        # Пошук за назвою, ID і username.
        await set_value(page, "input[type=search]", "Account 3")
        await picker_rows(page, 10)
        await set_value(page, "input[type=search]", "only_user")
        await picker_rows(page, 1)
        await set_value(page, "input[type=search]", "")
        await picker_rows(page, 38)
        # Папка «Основні» (10 акаунтів), потім ще два вручну.
        folder = await page.evaluate("[...document.querySelectorAll('dialog[open] select[aria-label=\"Папка\"] option')].find(o => o.textContent === 'Основні')?.value")
        await set_value(page, "select[aria-label='Папка']", folder)
        await page.click("Вибрати")
        await page.contains("Зберегти вибір (10)")
        checked = await page.evaluate("""[...document.querySelectorAll('dialog[open] table[aria-label="Акаунти"] tbody tr')]
            .filter(r => r.querySelector('input[type=checkbox]').checked).map(r => Number(r.children[2].textContent))""")
        assert checked == list(range(5, 15)), checked
        for account in (20, 21):
            await page.evaluate(f"document.querySelector('dialog[open] input[aria-label=\"Вибрати Account {account}\"]').click(), true")
        await page.contains("Зберегти вибір (12)")
        for width, height in SIZES:
            await resize(page, width, height)
            await page.capture(f"priming-picker-{mode}-selected-{width}x{height}")
        await resize(page, 1536, 864)
        await page.click("Зберегти вибір (12)")
        await page.wait("!document.querySelector('dialog[open]')")
        await page.contains("+ ще 4")
        assert await page.evaluate("document.querySelector('.ops-help strong')?.textContent") == "12"
        # Повторне відкриття показує збережений вибір.
        await page.click("Вибрати акаунти")
        await page.contains("Зберегти вибір (12)")
        await page.click("Скасувати")
        await page.wait("!document.querySelector('dialog[open]')")
        await page.click("Очистити вибір")
        await page.contains("Відправників не вибрано")
    errors = await page.evaluate("window.smokeErrors")
    assert not errors, errors
    if os.environ.get("MAILING_SCREENSHOTS"):
        Path(os.environ["MAILING_SCREENSHOTS"]).mkdir(parents=True, exist_ok=True)
    print("Chrome priming picker: 38 accounts with null fields, both modes, search, folder, selection passed.", flush=True)
