# GramGPT

GramGPT — локальний застосунок для керування Telegram-акаунтами, дозволеними джерелами, вакансіями та добровільними вхідними зверненнями. Backend працює з SQLite, а frontend відкривається у браузері.

## Підготовка

Виконуйте команди в корені проєкту. Перевірене середовище — Windows, Python 3.13 і Node.js 26. Для Vite використовуйте Node.js, сумісний із зафіксованою версією у `frontend/package-lock.json`.

Якщо середовище вже налаштоване, переходьте до запуску. Для нової інсталяції виконайте:

```powershell
py -3.13 -m venv backend/.venv
& backend/.venv/Scripts/python.exe -m pip install fastapi uvicorn sqlalchemy aiosqlite telethon python-dotenv google-genai pydantic
& backend/.venv/Scripts/python.exe -m pip install -r backend/requirements-scheduling.txt
npm.cmd --prefix frontend ci
```

Застосунок читає `TELEGRAM_API_ID`, `TELEGRAM_API_HASH` та `GEMINI_API_KEY` зі змінних середовища або локальної конфігурації dotenv. Збережіть чинну конфігурацію та сесії. Для відтворення офлайн-тестів можна встановити `httpx2` або `httpx`, якщо клієнта HTTP немає серед залежностей.

## Запуск

```powershell
./scripts/start.ps1
```

Після повідомлення про готовність відкрийте http://127.0.0.1:5173. API працює на http://127.0.0.1:8000, перевірка готовності — `/api/health`. Виконайте `./scripts/stop.ps1` в іншому вікні PowerShell для штатної зупинки. [Інструкції запуску, відновлення та опціонального автозапуску](docs/LOCAL_START.md)

## Робочі сценарії

1. У **Акаунтах** перевірте доступність акаунтів, призначте ролі й синхронізуйте доступні чати.
2. У **Каналах та чатах** перегляньте права акаунтів і дозволи джерел. Кожна автоматична операція має окремий дозвіл.
3. У **Менеджері завдань** налаштуйте робочі години, розклад і пріоритети. Автоматизація початково вимкнена. Аварійна зупинка блокує нові завдання, доки її окремо не скинуть.

Українська є стандартною мовою інтерфейсу всіх поточних і майбутніх модулів GramGPT, включно із заглушками. Назви API, коди станів і службові ідентифікатори зберігаються для сумісності. У графічному інтерфейсі службові коди відображаються українськими підписами, а користувацькі повідомлення, шаблони та промпти відображаються в оригіналі.
4. У **Вакансіях** імпортуйте й перевірте записи, сформуйте та затвердьте чернетку і заплануйте публікацію в погодженому джерелі. План за замовчуванням симулює публікацію.
5. У **Кандидатах** реєструйте лише підтверджені добровільні вхідні звернення. Окрема згода потрібна для AI-аналізу. Тут можна підібрати вакансію, зберегти чернетку відповіді, позначити відмову чи передати питання людині.
6. Використовуйте **Головну** та **Аналітику** для підсумків, статистики акаунтів і джерел, використання Gemini та звітів CSV.

Основна база зберігається у `data/gramgpt.db`, база старого координатора — у `backend/data/coordinator.db`, Telegram-сесії — у `backend/sessions/`. Перед зміною схеми наявної основної бази backend створює перевірену копію. [Резервне копіювання та відновлення SQLite](docs/SQLITE_BACKUP.md)

[Покроковий посібник з Neuro Commenting](NEURO_COMMENTING_GUIDE.md)

[Посібник Parsers](PARSERS_GUIDE.md) · [API й офлайн-перевірки Parsers](docs/PARSERS_BACKEND.md)

## Офлайн-перевірки

```powershell
Push-Location backend
& .venv/Scripts/python.exe -m unittest test_classification_queue test_classification_queue_api test_classification_storage test_job_classification test_backup_sqlite test_parsers_api test_mailing_api
Pop-Location
& backend/.venv/Scripts/python.exe -m unittest discover -s scripts -p test_local_services.py
npm.cmd --prefix frontend run build
npm.cmd --prefix frontend run lint
```

Для офлайн-прогону використовуйте перелік модулів вище. Старі файли `backend/test_gemini.py` і `backend/test_filter.py` можуть використовувати робоче середовище. [Фінальний звіт](FINAL_REPORT.md)

Для перевірки локалізації підготуйте ізольовану збірку за інструкцією браузерного тесту й додайте прапорець `--locale`. Сценарій проходить усі розділи та перевіряє меню на ширинах 1440 і 390 пікселів. [Ізольований тест Chrome](docs/CHAT_MAILINGS_API.md#офлайн-перевірка-chrome)
