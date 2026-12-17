"""Chrome-сценарій «--account-operations»: масове оформлення профілів, автори повідомлень і праймінг.

Працює на тимчасовій SQLite фікстури з підмінними адаптерами Telegram; реальні сесії не підключаються.
"""
import json
from datetime import timedelta
from unittest.mock import patch

URL = "https://t.me/vocation_euu"


async def exercise_account_operations(page, base, fixture, chat_id):
    import account_operations
    import account_profiles
    import message_authors
    import priming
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
    for name in ("read_parser_authors_page", "read_chat_admin_ids"):
        fixture.enterContext(patch(f"telegram_service.{name}", getattr(authors, name)))
    now = fixture.aware_now().replace(tzinfo=None)
    # ID зростають разом із часом, як в історії Telegram.
    authors.histories = {chat_id: [
        author(chat_id, 1, now - timedelta(days=30), 9, username="too_old"),
        author(chat_id, 2, now - timedelta(days=1), 7, username="anna"),
        author(chat_id, 3, now - timedelta(hours=20), 7, username="anna"),
        author(chat_id, 4, now - timedelta(hours=10), 8, username=None),
        author(chat_id, 5, now - timedelta(hours=9), None, kind="service"),
    ]}
    before = {phone: dict(row) for phone, row in profiles.profiles.items()}

    await page.call("Page.enable")
    await page.call("Emulation.setDeviceMetricsOverride", width=1500, height=1400, deviceScaleFactor=1, mobile=False)
    await page.call("Page.navigate", url=base + "/index.html")
    await page.evaluate("window.confirm = () => true; window.prompt = () => null; true")
    await page.click("Акаунти")
    await page.click("Оформити профілі")
    await page.contains("1. Акаунти")
    await page.fill("Пошук", "Recruiter")
    await page.fill("N", "5")
    await page.click("Вибрати перші N")
    await page.contains("Вибрано: Recruiter 1, Recruiter 2, Recruiter 3, Recruiter 4, Recruiter 5")
    await page.fill("Змінити «Про себе»", True)
    await page.fill("Про себе", "Шукаємо водіїв")
    await page.fill("Посилання на канал", URL)
    await page.click("Переглянути зміни (5)")
    await page.wait("[...document.querySelectorAll('button')].some(b => b.innerText.trim() === 'Застосувати до 5 акаунтів' && !b.disabled)")
    await page.contains("@user_1")  # профіль Telegram окремо від локальної назви
    await page.contains(f"Шукаємо водіїв\n{URL}")
    await page.capture("account-profiles-preview")
    await page.evaluate("window.confirm = () => true; true")
    await page.click("Застосувати до 5 акаунтів")
    await page.contains("Виконано: 5")
    for index, phone in enumerate(phones, 1):
        expected = f"Шукаємо водіїв\n{URL}" if index <= 5 else before[phone]["about"]
        assert profiles.profiles[phone]["about"] == expected, (index, profiles.profiles[phone]["about"])
    # Стан завдання й вибір переживають оновлення сторінки.
    await page.call("Page.reload")
    await page.evaluate("window.confirm = () => true; window.prompt = () => null; true")
    await page.click("Оформити профілі")
    await page.contains("Виконано: 5")
    await page.contains("Вибрано 5")
    await page.click("Відновити попередні значення")
    await page.wait("[...document.querySelectorAll('button')].some(b => b.innerText.trim() === 'Відновити 5 акаунтів' && !b.disabled)")
    await page.evaluate("window.confirm = () => true; true")
    await page.click("Відновити 5 акаунтів")
    await page.contains("Виконано: 5")
    assert all(profiles.profiles[phone]["about"] == before[phone]["about"] for phone in phones)
    await page.capture("account-profiles-restore")
    await page.click("Закрити оформлення")

    # Парсер: вкладки зберігають стан пошуку груп.
    await page.click("Парсер")
    await page.click("02. Внутрішній пошук Telegram")
    await page.fill("Один запит на рядок", "Вакансії водіїв")
    await page.click("Автори повідомлень")
    await page.contains("Враховуються лише ті, хто писав")
    await page.fill("Акаунт з доступом", "1")
    await page.fill_named(f"Дозвіл для Fixture {chat_id}", "contacts")
    await page.wait(f"document.querySelector('[aria-label=\"Вибрати Fixture {chat_id}\"]')?.disabled === false")
    await page.fill_named(f"Вибрати Fixture {chat_id}", True)
    await page.click("Запустити аналіз авторів")
    await page.contains("@anna")
    await page.contains("Авторів: 2")
    await page.contains("службові події — 1")
    assert not await page.evaluate("document.body.innerText.includes('too_old')")
    await page.capture("message-authors")
    await page.click("Пошук груп")
    value = await page.wait("""(() => {
        const label = [...document.querySelectorAll('label')].find(e => [...e.childNodes].filter(n => n.nodeType === 3)
            .map(n => n.textContent).join('').trim() === 'Один запит на рядок');
        const field = label?.control ?? label?.querySelector('textarea,input');
        return field && field.getClientRects().length ? JSON.stringify(field.value) : null })()""")
    assert json.loads(value) == "Вакансії водіїв", value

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
    print("Account operations: profiles 5/101, authors, priming simulation and own-pair test passed.", flush=True)
    return json.dumps({"profiles": 5})
