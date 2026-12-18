"""Chrome-сценарій «--priming»: приймальна перевірка модуля «Праймінг» (26 кроків).

Тимчасова SQLite фікстури й підмінний клієнт Telegram (test_priming_batch.FakeTimers): реальних звернень немає.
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


async def seed_owned_accounts(fixture, extra=20):
    """Підключені власні акаунти без username у базі (як у робочих даних): username є лише в їхніх сесіях."""
    import sqlite3
    from contextlib import closing
    moment = fixture.aware_now().replace(tzinfo=None).isoformat(sep=" ")
    with closing(sqlite3.connect(fixture.db_path, timeout=30)) as db, db:
        top = db.execute("SELECT MAX(id) FROM telegram_accounts").fetchone()[0]
        db.executemany("INSERT INTO telegram_accounts(id, name, phone, status, enabled, created_at) VALUES (?, ?, ?, 'connected', 1, ?)",
                       [(top + index, f"Recruiter {top + index}", f"990{top + index:05d}", moment) for index in range(1, extra + 1)])
        db.execute("UPDATE telegram_accounts SET username=NULL")
        return db.execute("SELECT id, phone FROM telegram_accounts WHERE status='connected' AND enabled=1 ORDER BY id").fetchall()


async def no_dialog(page, seconds=1.0):
    """Жодного вікна підтвердження: перевіряється кілька разів протягом seconds."""
    for _ in range(int(seconds / 0.1)):
        assert not await page.evaluate("Boolean(document.querySelector('dialog[open]'))"), "з’явилося вікно підтвердження"
        await asyncio.sleep(0.1)


async def exercise_priming(page, base, fixture):
    import account_profile_sync
    import priming
    import priming_batch
    from test_priming_batch import FakeTimers

    fixture.enterContext(patch.object(priming, "OBSERVE_DELAY", 0))
    # Прискорений розклад для сценарію: мінімальна пауза й оцінка тривалості реальної дії — 1 с.
    fixture.enterContext(patch.object(priming_batch, "REAL_MIN_ACTION_GAP", 1))
    fixture.enterContext(patch.object(priming_batch, "REAL_ACTION_SECONDS", 1))
    fixture.enterContext(patch.object(account_profile_sync, "PAUSE", 0))
    fake = FakeTimers()
    for name in ("read_own_profile", "read_sender_state", "set_pair_ttl", "observe_pair", "ttl_supported"):
        fixture.enterContext(patch(f"telegram_account_ops.{name}", getattr(fake, name)))
    downloads = fixture.db_path.parent / "downloads"
    downloads.mkdir(exist_ok=True)
    layouts = {}
    names, text = recipients()
    # Перші 10 доступних акаунтів — відправники, наступні 100 — власні акаунти-отримувачі (username лише в сесіях).
    rows = await seed_owned_accounts(fixture)

    await page.call("Page.enable")
    await page.call("Page.addScriptToEvaluateOnNewDocument", source="""window.smokeErrors = [];
      window.addEventListener('error', event => window.smokeErrors.push(String(event.error?.stack ?? event.message)));
      window.addEventListener('unhandledrejection', event => window.smokeErrors.push(String(event.reason)));""")
    await page.call("Browser.setDownloadBehavior", behavior="allow", downloadPath=str(downloads))
    await resize(page, 1536, 864)
    await page.call("Page.navigate", url=base + "/index.html")
    await page.evaluate("window.confirm = () => true; window.prompt = () => null; true")
    await page.click("Праймінг")
    await page.contains("Акаунти-відправники")
    eligible = [row["id"] for row in json.loads(await page.evaluate(f"fetch('{base}/api/priming/batch/accounts').then(r => r.text())")) if row["eligible"]]
    senders = eligible[:10]
    owners = [row for row in rows if row[0] not in senders][:100]
    assert len(owners) == 100, len(owners)
    for account_id, phone in rows:
        fake.account(phone, 5000 + account_id, f"sender_{account_id:04d}")
    for name, (account_id, phone) in zip(names, owners):
        fake.account(phone, 5000 + account_id, name)

    # 1–2. «Новий тест»: лише основні елементи, жодних елементів симуляції.
    await page.call("Page.reload")
    await page.wait("document.querySelector('.pr-page [role=tab][aria-selected=true]')?.firstChild.textContent === 'Новий тест'")
    await page.wait("[...document.querySelectorAll('.pr-page input')].some(e => e.value === 'Праймінг №1')")
    page_text = await page.evaluate("document.querySelector('.pr-page').innerText")
    for absent in ("Симуляція", "Режим виконання", "Тест пари", "Підтвердження власності отримувачів", "PRIMING_VERIFY_BOT"):
        assert absent not in page_text, absent
    for present in ("Назва завдання", "Акаунти-відправники", "Отримувачі", "Інтервал між стартами акаунтів",
                    "Інтервал між діями одного акаунта", "Робочі години", "Попередній розклад"):
        assert present in page_text, present
    assert await page.evaluate("[...document.querySelectorAll('.pr-launch')].map(b => b.textContent)") == ["Запустити"]
    layouts["new-empty"] = await shots(page, "01-new-empty")
    # 2a. Застарілий процес сервера (інша версія контракту): явне попередження, запуск заблоковано.
    with patch.object(priming_batch, "CONTRACT", 2):
        await page.call("Page.reload")
        await page.contains("працює на застарілій версії")
        assert await page.evaluate("document.querySelector('.pr-launch').disabled"), "запуск заблоковано"
        await shots(page, "01b-stale-server")
    await page.call("Page.reload")
    await page.wait("[...document.querySelectorAll('.pr-page input')].some(e => e.value === 'Праймінг №1')")
    assert "застарілій версії" not in await page.evaluate("document.querySelector('.pr-page').innerText")

    # 3. Відправники: пошук, «Лише доступні», рівно перші 10, чипи «+ ще 2».
    await page.click("Вибрати акаунти")
    await page.wait("Boolean(document.querySelector('dialog[open].pr-dialog'))")
    await asyncio.sleep(1)
    assert await page.evaluate("Boolean(document.querySelector('dialog[open].pr-dialog'))"), "вікно вибору закрилося"
    await switch(page, "Лише доступні", False)
    await page.wait("document.querySelectorAll('dialog[open] table[aria-label=\"Акаунти\"] tbody tr').length >= 120")
    await set_value(page, "input[type=search]", "Recruiter 100")
    await page.wait("document.querySelectorAll('dialog[open] table[aria-label=\"Акаунти\"] tbody tr').length === 1")
    await set_value(page, "input[type=search]", "")
    await switch(page, "Лише доступні", True)
    await set_value(page, "input[aria-label='Кількість акаунтів']", "10")
    await page.click("Вибрати перші 10")
    await page.contains("Зберегти вибір (10)")
    await page.contains("Акаунти без публічного username теж можна вибрати")
    layouts["picker"] = await shots(page, "02-account-picker")
    await page.click("Зберегти вибір (10)")
    await page.wait("!document.querySelector('dialog[open]')")
    await page.contains("+ ще 2")
    await page.click("+ ще 2")
    await page.wait("document.querySelectorAll('.pr-chip:not(.pr-chip-more)').length === 10")
    await page.click("Згорнути")

    # 4. Вставлення 108 рядків: лічильники локально, без звернень до Telegram.
    await set_value(page, "textarea[aria-label='Отримувачі']", text)
    await wait_stat(page, "Унікальних", 100)
    assert (await stat(page, "Дублікатів"), await stat(page, "Некоректних")) == ("5", "3")
    await page.contains("100 / 100")
    await page.contains("Рядок 41:")
    await page.wait("document.querySelector('.pr-launch')?.disabled")
    await click_button(page, "Прибрати дублікати")
    await wait_stat(page, "Дублікатів", 0)
    assert await stat(page, "Некоректних") == "3"
    fixed = "\n".join(line for line in (await page.evaluate("document.querySelector('.pr-recipients').value")).split("\n") if line not in BAD)
    await set_value(page, "textarea[aria-label='Отримувачі']", fixed)
    await wait_stat(page, "Некоректних", 0)
    assert fake.calls == [], "введення й розклад не звертаються до Telegram"

    # 5. Username ще не синхронізовано: усі 100 не підтверджені, запуск заблоковано, прямий запит відхиляється.
    await wait_stat(page, "Не підтверджені", 100)
    await page.contains("Не підтверджено (100):")
    await page.wait("document.querySelector('.pr-launch')?.disabled")
    def bypass(mode):
        extra = f", mode: '{mode}'" if mode else ""
        return page.evaluate(f"""fetch('{base}/api/priming/tasks', {{method: 'POST', headers: {{'Content-Type': 'application/json'}},
          body: JSON.stringify({{contract: 3, config: {{name: 'Обхід', sender_ids: {json.dumps(senders[:1])}, recipients_text: '@stranger_person',
          action_gap: {{hours: 0, minutes: 1, seconds: 0}}{extra}}}}})}}).then(r => r.status)""")
    refused = await bypass("real")
    assert refused == 403, refused
    assert await bypass(None) == 422, "без явного режиму завдання не створюється"
    layouts["unverified"] = await shots(page, "03-unverified", lambda: scroll_text(page, "Отримувачі"))
    # 6. Синхронізація username з власних сесій: власні акаунти розпізнаються автоматично.
    await page.evaluate("[...document.querySelectorAll('.pr-unverified button')].find(b => b.textContent === 'Оновити username з Telegram').click(), true")
    await wait_stat(page, "Не підтверджені", 0)
    await wait_stat(page, "Власні акаунти", 100)
    await wait_stat(page, "Підтверджені", 100)
    synced = json.loads(await page.evaluate(f"fetch('{base}/api/priming/batch/accounts').then(r => r.text())"))
    assert sum(bool(row["username"]) for row in synced) == len(rows), "username усіх підключених акаунтів збережено"
    assert {call[0] for call in fake.calls} == {"profile"}, "синхронізація лише читає власні профілі"
    # Довільний username не стає підтвердженим: вбудована помилка й «Прибрати непідтверджені».
    await set_value(page, "textarea[aria-label='Отримувачі']", fixed + "\n@stranger_person")
    await wait_stat(page, "Не підтверджені", 1)
    await page.contains("Не підтверджено (1): @stranger_person")
    await page.wait("document.querySelector('.pr-launch')?.disabled")
    await click_button(page, "Прибрати непідтверджені (1)")
    await wait_stat(page, "Не підтверджені", 0)
    await wait_stat(page, "Унікальних", 100)

    # 7. Інтервали: нульовий блокує запуск, потім 00:00:02 і 00:00:05; 3 одночасні операції.
    await gap(page, "Інтервал між стартами акаунтів", 0, 0, 0)
    await page.contains("Інтервал не може бути нульовим: акаунти стартували б одночасно.")
    await page.wait("document.querySelector('.pr-launch')?.disabled")
    await gap(page, "Інтервал між стартами акаунтів", 0, 0, 2)
    await gap(page, "Інтервал між діями одного акаунта", 0, 0, 5)
    await page.contains("№2 — через 2 с")
    await page.contains("не раніше ніж через 5 с")
    await set_value(page, "input[aria-label='Інтервал між діями одного акаунта: хв']", "75")
    await page.contains("Хвилини: ціле число від 0 до 59.")
    await set_value(page, "input[aria-label='Інтервал між діями одного акаунта: хв']", "0")
    await page.evaluate("document.querySelector('.pr-more > summary').click(), true")
    await set_value(page, "input[aria-label='Максимум одночасних операцій']", "3")
    await page.contains("Одночасні операції: 3")

    # 8. Попередній розклад: 8 рядків, «Показати всі акаунти», «Згорнути».
    await page.wait("document.querySelectorAll('table[aria-label=\"Попередній розклад\"] tbody tr').length === 8")
    await click_button(page, "Показати всі акаунти (10)")
    await page.wait("document.querySelectorAll('table[aria-label=\"Попередній розклад\"] tbody tr').length === 10")
    assert await page.evaluate("document.querySelectorAll('.pr-time[data-kind=first]').length === 10")
    layouts["preview"] = await shots(page, "04-preview", lambda: scroll_text(page, "Попередній розклад"))
    await page.click("Згорнути")

    # 9. Робочі години: 24-годинні поля, дні; повернення до цілодобового режиму.
    await switch(page, "Цілодобово", False)
    await set_value(page, "input[placeholder='ГГ:ХХ']", "22:00")
    await page.contains("Нічне вікно")
    await page.click("Нд")
    await page.wait("document.querySelector('.pr-day[aria-pressed=false]')?.textContent === 'Нд'")
    layouts["hours"] = await shots(page, "05-intervals-hours", lambda: scroll_text(page, "Інтервали"))
    await page.click("Нд")
    await switch(page, "Цілодобово", True)
    await page.wait("!document.querySelector('.pr-launch')?.disabled")
    layouts["ready"] = await shots(page, "06-ready")

    # 10–12. Чернетка: збереження, оновлення сторінки й відкриття нічого не запускають.
    await page.click("Зберегти чернетку")
    await page.contains("Усі зміни збережено")
    await page.call("Page.reload")
    await page.evaluate("window.confirm = () => true; true")
    await page.wait("document.querySelector('.pr-counter')?.textContent === '100 / 100'")
    await page.click("Відкрити чернетку")
    await page.wait("document.querySelectorAll('dialog[open] table[aria-label=\"Чернетки\"] tbody tr').length === 1")
    layouts["drafts"] = await shots(page, "07-drafts")
    await page.click("Відкрити")
    await page.wait("!document.querySelector('dialog[open]')")
    await page.contains("Відкрито серверну чернетку")
    await wait_stat(page, "Підтверджені", 100)
    tasks = await page.evaluate(f"fetch('{base}/api/priming/tasks').then(r => r.json()).then(rows => rows.length)")
    assert tasks == 0 and not [call for call in fake.calls if call[0] != "profile"], "відкриття чернетки нічого не запускає"

    # 13–14. Один клік «Запустити»: без вікон підтвердження → «Завдання», лічильник активних.
    await page.wait("!document.querySelector('.pr-launch')?.disabled")
    await page.click("Запустити")
    await no_dialog(page)
    await page.wait("document.querySelector('.pr-page [role=tab][aria-selected=true]')?.firstChild.textContent === 'Завдання'")
    await page.wait("document.querySelector('.pr-page [role=tab] .ops-count')?.textContent === '1'")
    # 15. Зворотний відлік ЧЧ:ХХ:СС.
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
    layouts["tasks"] = await shots(page, "08-tasks-running")
    # 17. Продовження акаунта й деталі.
    await page.evaluate("""(() => { const row = document.querySelector('table[aria-label="Акаунти завдання"] tbody tr');
      [...row.querySelectorAll('button')].find(b => b.textContent === 'Продовжити').click(); return true })()""")
    await page.wait("""!document.querySelector('table[aria-label="Акаунти завдання"] tbody tr')?.innerText.includes('На паузі')""")
    await page.evaluate("""(() => { [...document.querySelectorAll('table[aria-label="Акаунти завдання"] button')].find(b => b.textContent === 'Деталі').click(); return true })()""")
    await page.contains("Останній старт:")
    # 18. Пауза й продовження всього завдання.
    await page.click("Пауза")
    await page.wait("document.querySelector('.ops-card .ops-card-head .ops-badge')?.textContent === 'На паузі'")
    await page.wait("!document.querySelector('table[aria-label=\"Акаунти завдання\"]')?.innerText.includes('Виконується')")
    await asyncio.sleep(2)
    frozen = await stat(page, "Виконано")
    await asyncio.sleep(4)
    assert await stat(page, "Виконано") == frozen, "на паузі дії не виконуються"
    await page.click("Продовжити")
    await page.wait("document.querySelector('.ops-card .ops-card-head .ops-badge')?.textContent !== 'На паузі'")
    # 19. Завершення: кожен отримувач — рівно одна пара, таймер відновлено.
    async with asyncio.timeout(240):
        while await page.evaluate("document.querySelector('.ops-card .ops-card-head .ops-badge')?.textContent") != "Завершено":
            await asyncio.sleep(1)
    await wait_stat(page, "Прогрес", "100%")
    assert await stat(page, "Виконано") == "100" and await stat(page, "Помилки") == "0"
    enabled = [call for call in fake.calls if call[0] == "set" and call[3]]
    assert len(enabled) == 100 and all(value == 0 for value in fake.ttl.values()), "таймер увімкнено й відновлено для 100 пар"
    layouts["tasks-done"] = await shots(page, "09-tasks-completed")
    await page.wait("!document.querySelector('.pr-page [role=tab] .ops-count')")

    # 20. Результати: 100 рядків, сторінки по 50, фільтри, пошук, сортування.
    await page.click("Переглянути результати")
    await page.wait("document.querySelector('.pr-page [role=tab][aria-selected=true]')?.firstChild.textContent === 'Результати'")
    await page.contains("Рядки 1–50 з 100")
    await page.click("Наступна →")
    await page.contains("Рядки 51–100 з 100")
    await page.click("Підтверджені події")
    await page.contains("Рядки 1–50 з 100")
    await page.click("Симуляція")
    await page.contains("Результатів немає")
    await page.click("Усі")
    await set_value(page, "input[placeholder='@username']", "user_alpha_07")
    await page.wait("document.querySelectorAll('table[aria-label=\"Результати праймінгу\"] tbody tr').length === 10")
    await page.evaluate("[...document.querySelectorAll('table[aria-label=\"Результати праймінгу\"] th button')].find(b => b.textContent.startsWith('Отримувач')).click(), true")
    await page.wait("document.querySelector('table[aria-label=\"Результати праймінгу\"] th[aria-sort]')?.getAttribute('aria-sort') === 'ascending'")
    first = await page.evaluate("document.querySelector('table[aria-label=\"Результати праймінгу\"] tbody tr td:nth-child(2)').textContent")
    assert first.startswith("@user_alpha_070"), first
    await page.evaluate("document.querySelector('table[aria-label=\"Результати праймінгу\"] tbody tr').click(), true")
    await page.contains("Запит прийнято:")
    layouts["results"] = await shots(page, "10-results")
    await set_value(page, "input[placeholder='@username']", "")
    # 21–22. CSV і TXT.
    await click_button(page, "Завантажити CSV")
    table = (await downloaded(downloads, "priming-results-*.csv")).read_bytes()
    assert table.startswith(b"\xef\xbb\xbf") and b"\r\n" in table, table[:60]
    lines = table.decode("utf-8-sig").strip().split("\r\n")
    assert lines[0].startswith("№;Завдання;Режим;Отримувач;Відправник") and len(lines) == 101, (lines[0], len(lines))
    assert all(";Перевірка власних акаунтів;" in line for line in lines[1:]), lines[1]
    await click_button(page, "Завантажити TXT")
    txt = (await downloaded(downloads, "priming-results-*.txt")).read_text(encoding="utf-8")
    assert len(txt.splitlines()) == 100 and "Підтверджено" in txt, txt[:200]

    # 23. Журнал: кольорові рівні, фільтр за подією, вивантаження.
    await tab(page, "Журнал")
    await page.contains("Дію виконано")
    await page.wait("Boolean(document.querySelector('.pr-level[data-level=success]'))")
    await page.fill_named("Тип події", "account_paused")
    await page.wait("[...document.querySelectorAll('table[aria-label=\"Журнал праймінгу\"] tbody tr')].every(r => r.innerText.includes('Акаунт призупинено'))")
    await page.wait("Boolean(document.querySelector('.pr-level[data-level=warning]'))")
    layouts["journal"] = await shots(page, "11-journal")
    await click_button(page, "Експортувати журнал")
    log = (await downloaded(downloads, "priming-log*.csv")).read_text(encoding="utf-8-sig")
    assert "Акаунт призупинено" in log and "session" not in log.lower(), log[:300]
    await page.fill_named("Тип події", "")

    # 24. Історія: дублювання створює неактивну чернетку.
    await tab(page, "Завдання")
    await page.wait("document.querySelectorAll('table[aria-label=\"Історія завдань\"] tbody tr').length === 1")
    # Режим перевірено від бази до відображення: реальне завдання, жодних позначок симуляції.
    stored = json.loads(await page.evaluate(f"fetch('{base}/api/priming/tasks').then(r => r.text())"))
    assert [row["mode"] for row in stored] == ["real"], stored
    history_text = await page.evaluate("document.querySelector('table[aria-label=\"Історія завдань\"]').innerText")
    assert "Перевірка власних акаунтів" in history_text and "Симуляц" not in history_text and "імітовано" not in history_text, history_text
    layouts["history"] = await shots(page, "12-history", lambda: scroll_text(page, "Історія завдань"))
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

    # 26. «Налаштування»: автоматично підтверджені власні акаунти й необов’язковий бот перевірки.
    await page.click("Налаштування")
    await page.contains("Праймінг: підтвердження отримувачів")
    await page.contains("Бот перевірки не налаштовано — це необов’язково")
    await page.wait(f"document.querySelectorAll('table[aria-label=\"Підтверджені отримувачі\"] tbody tr').length === {len(rows)}")
    layouts["settings"] = await shots(page, "13-settings")
    fixture.sender.assert_not_awaited()
    errors = await page.evaluate("window.smokeErrors")
    assert not errors, errors

    import os
    if os.environ.get("MAILING_SCREENSHOTS"):
        from pathlib import Path
        (Path(os.environ["MAILING_SCREENSHOTS"]) / "priming-layout-report.json").write_text(
            json.dumps(layouts, ensure_ascii=False, indent=1), encoding="utf-8")
    print("Chrome priming: 26 steps — no simulation controls, senders, 100 recipients, username sync, owned recipients, "
          "unverified refusal, intervals, preview, drafts, one-click launch with pause/resume, results CSV/TXT, journal, "
          "history, settings passed.", flush=True)


async def seed_picker_accounts(fixture):
    """Як у робочих даних: 38 підключених акаунтів, 37 без username, 12 з антиспам-обмеженням,
    папка лише в частини акаунтів, доступність невідома."""
    import sqlite3
    from contextlib import closing
    moment = fixture.aware_now().replace(tzinfo=None).isoformat(sep=" ")
    with closing(sqlite3.connect(fixture.db_path, timeout=30)) as db, db:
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
    """Відкриття вікна «Вибрати акаунти» на даних із null-полями."""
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

    # Режим один — перевірка власних акаунтів (симуляцію прибрано з інтерфейсу).
    for mode in ("real",):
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
    print("Chrome priming picker: 38 accounts with null fields, search, folder, selection passed.", flush=True)
