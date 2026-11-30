# Прогрес GramGPT

Завершено 80 із 80 кроків (100%).

## Продуктивність перевірки груп

- Копії чотирьох робочих SQLite збережено через Backup API у `data/backups/parser_perf_20261201_013406`. У копії 276 кандидатів і 274 опрацьованих записи. Для 26 кандидатів збережено збіг із пресетом, ще 250 лишаються придатними до перевірки з нижчим пріоритетом.
- За попередні 24 години збережено 264 завершення перевірки і 19 унікальних груп, які відповідають пресету. Із 274 опрацьованих за весь знімок 195 виявилися каналами. Ефективність джерел перетинається за іменами, тому підтвердження між рядками не підсумовуються. Exa має 12 підтверджених груп, Telediscover має 52 позначені канали з 61 імені.
- Незалежність вебпошуку й каталогів, автоматичне відновлення після FloodWait і збереження того самого акаунта перевірено підмінними клієнтами. Робочий backend не перезапускали. Запитів до Telegram або бота не виконували.

## Черга перевірки та TXT

- До змін створено копії чотирьох робочих SQLite через Backup API в `data/backups/block06_20261130_235628_824198`. Усі копії пройшли `quick_check`.
- На копії після повторного застосування пресету `01` допуск зріс із 0 до 471, зокрема відновлено 89 кандидатів бота. Пробна вибірка видала 10 наявних записів. Усі 471 записи черги, історія запитів та ключі збережено. Кількість опрацьованих залишилася 79. За чинним пресетом підтверджено 3, відхилено 74, ще для 2 бракує даних.
- Chrome перевірив повідомлення при порожньому експорті та фактичне завантаження UTF-8-файлу з двома унікальними іменами через кнопку блоку 03. Робочий backend не перезапускали, запитів до Telegram не виконували.

## Історія @en_SearchBot

- Перевірено кнопку TXT у блоці 03. Робочий API повернув HTTP 204, серед 92 зібраних імен немає підтверджених записів для експорту. У Chrome на ізольованій базі перевірено повідомлення при порожньому результаті та фактично завантажений UTF-8-файл із двома унікальними іменами.

- Запуск №32 мав статус `running`, позицію 0 і порожній `task_id`. У SQLite є лише подія створення запуску, запису диспетчера немає. Локальний API підтвердив `running=false`, `paused=false`, `automation.enabled=true`. Зупинений диспетчер був причиною, через яку завдання не дійшло до читання.
- Виправлено порядок читання, обробку змішаних відповідей і відображення стану диспетчера. Підмінний клієнт підтвердив приріст лічильника в порції без кандидатів, передавання двох унікальних груп до черги й відсутність надсилань або натискань. Робочі дані та процеси не змінено.

- Окремий запуск у блоці 03 читає наявні повідомлення порціями через координатор і зберігає курсор разом із результатами. Тест із підмінним клієнтом перевірив дві порції, відсів каналів і ботів, дедуплікацію, загальну чергу та відсутність надсилань і натискань. Пройшли три цільові тести backend і збірка frontend.
- Робоча SQLite містила 102 спостереження для 92 унікальних імен із запусків бота. У черзі вже було 91 ім’я, ще одне позначене як нещодавно перевірене. Нових імен у робочу чергу не додано.
- Живу історію Telegram під час розробки не читали. Новий маршрут потребує погодженого перезапуску робочого backend.

| Крок | Статус | Файли та результат | Тести або проблеми |
| --- | --- | --- | --- |
| 27. Синхронізація чатів | completed | Backend має каталог з унікальним Telegram ID, членство й права акаунта, API GET та POST. | Попередній локальний прогін: 37 тестів пройшли з підмінними клієнтами. |
| 28. Інтерфейс синхронізації | completed | frontend/src/App.jsx, backend/test_classification_queue_api.py. Accounts показує чати, типи, права, доступ і час синхронізації. Контрольна точка 7f0b819. | 37 тестів backend, повторна перевірка міграції з копією SQLite через Backup API, збірка, lint і браузерний тест пройшли. |
| 29. Центральна база чатів | completed | backend/chat_sync_service.py, backend/main.py, backend/test_classification_queue_api.py, frontend/src/App.jsx. Єдиний каталог і стан кожного пов’язаного акаунта. | 13 тестів API, збірка, lint і браузерний тест пройшли. |
| 30. Імпорт джерел | completed | backend/models.py, backend/chat_sync_service.py, backend/main.py, backend/test_classification_queue_api.py, frontend/src/App.jsx. Імпорт імен, публічних посилань та ID із нормалізацією, дедуплікацією й номерами некоректних рядків. | 14 тестів API, перевірка імпорту після уточнення нормалізації, збірка, lint і браузерний тест. |
| 31. Матриця доступу | completed | backend/chat_sync_service.py, backend/test_classification_queue_api.py, frontend/src/App.jsx. Каталог показує членство, роль, активність і права акаунта, обчислює доступ до читання. | 2 цільові тести API, збірка, lint і браузерний тест пройшли. |
| 32. Дозволи джерел | completed | backend/models.py, backend/chat_sync_service.py, backend/main.py, backend/test_classification_queue_api.py, frontend/src/App.jsx. Окреме керування дозволами джерела, усі початково вимкнені. | 39 тестів backend, збірка, lint і браузерний тест. |
| 33. Доступність акаунтів | completed | backend/main.py, backend/models.py, backend/monitor_service.py, backend/telegram_service.py, backend/test_classification_queue_api.py, frontend/src/App.jsx. Ручна перевірка, збереження стану й останнього успіху, зупинка монітора для недоступного акаунта. | 16 тестів API, збірка, lint і браузерний тест пройшли. |
| 34. Інтеграційне тестування акаунтів | completed | backend/test_classification_queue_api.py. Синтетичні набори з 5, 20 та 50 акаунтів перевіряють ролі, права, дублікати, втрату доступу й збереження налаштувань. | 43 тести backend пройшли. |
| 35. Архітектура координатора | completed | backend/coordinator_service.py, backend/main.py, backend/classification_queue_api.py, backend/test_classification_queue_api.py. Наявний координатор керує запуском і зупинкою зареєстрованих фонових процесів. | 3 цільові тести маршрутизації, завершення роботи та доступності пройшли. |
| 36. Єдина черга завдань | completed | backend/models.py, backend/coordinator_service.py, backend/test_classification_queue_api.py. Завдання з пріоритетом і часовими мітками зберігаються в SQLite. | Пройшли тести конкурентного отримання завдань, їх завершення та міграції. |
| 37. Розподіл завдань | completed | backend/database.py, backend/models.py, backend/coordinator_service.py, backend/test_classification_queue_api.py. Атомарний добір акаунта враховує роль, доступність, членство, права й дозвіл джерела. | 3 тести розподілу, атомарного отримання й міграції пройшли. |
| 38. Захист від конфліктів | completed | backend/database.py, backend/models.py, backend/coordinator_service.py, backend/test_classification_queue_api.py. Акаунт із поточним завданням заблокований для нових призначень. Ключ дедуплікації захищає завдання від повтору. | 4 тести конкуренції, розподілу й міграції пройшли. |
| 39. Пріоритети завдань | completed | backend/coordinator_service.py, backend/main.py, backend/test_classification_queue_api.py. Налаштування пріоритетів для кожного типу завдання через наявний API координатора. | 2 тести збереження, паралельного оновлення й сумісності з дедуплікацією пройшли. |
| 40. Управління навантаженням | completed | backend/coordinator_service.py, backend/main.py, backend/test_classification_queue_api.py. Атомарні ліміти розміру черги й одночасних завдань. | 3 тести конкурентних додавань, отримань та дедуплікації пройшли. |
| 41. Обробка помилок | completed | backend/database.py, backend/models.py, backend/coordinator_service.py, backend/main.py, backend/test_classification_queue_api.py. Категорії помилок, обмежені повтори на тому самому акаунті та збереження паузи при FloodWait. | 4 тести повторів, паузи після перезапуску, черги та міграції пройшли. |
| 42. Журнал координатора | completed | backend/models.py, backend/coordinator_service.py, backend/main.py, backend/test_classification_queue_api.py. Атомарний журнал спроб із типом, часом, статусом, категорією помилки й тривалістю. | 3 тести журналу, паузи та черги пройшли. |
| 43. API координатора | completed | backend/coordinator_service.py, backend/main.py, backend/test_classification_queue_api.py. Запуск, зупинка, пауза, відновлення, статистика й перегляд завдань. Доступний обробник синхронізації. | 3 тести керування, вибірки, обмежень Telegram і локального CORS пройшли. |
| 44. Інтерфейс координатора | completed | frontend/src/App.jsx. Панель Task Manager показує стани, команди, завдання, акаунти та помилки. | 54 тести backend, збірка, lint і браузерний тест пройшли. |
| 45. Планувальник завдань | completed | backend/models.py, backend/coordinator_service.py, backend/main.py, backend/test_classification_queue_api.py. Одноразові й регулярні розклади зберігаються в SQLite і атомарно створюють завдання. | 3 тести відновлення, конкуренції, заповненої черги й явного запуску пройшли. |
| 46. Індивідуальні графіки акаунтів | completed | backend/models.py, backend/work_hours.py, backend/requirements-scheduling.txt, backend/coordinator_service.py, backend/main.py, backend/test_classification_queue_api.py. Робочі інтервали акаунта в IANA-поясі застосовуються при розподілі. | 3 тести графіків, диспетчера й відновлення розкладу пройшли. |
| 47. Групові графіки | completed | backend/models.py, backend/work_hours.py, backend/coordinator_service.py, backend/main.py, backend/test_classification_queue_api.py. Графіки ролей моніторингу й рекрутингу з індивідуальним перевизначенням. | 3 тести успадкування, індивідуального графіка та правил розподілу пройшли. |
| 48. Календар завдань | completed | frontend/src/App.jsx. Розклад у Task Manager згруповано за локальними днями, він показує час, тип, групу та стан. | Збірка, lint і браузерний тест пройшли. |
| 49. Автоматична синхронізація | completed | backend/database.py, backend/models.py, backend/coordinator_service.py, backend/main.py, backend/test_classification_queue_api.py, frontend/src/App.jsx. Інтервал і перемикач синхронізації для конкретного акаунта. | 4 тести backend, міграція, збірка, lint і браузерний тест пройшли. |
| 50. Багатоакаунтний моніторинг | completed | backend/models.py, backend/coordinator_service.py, backend/monitor_service.py, backend/telegram_service.py, backend/main.py, backend/test_classification_queue_api.py. Координатор читає погоджені чати через акаунти з доступом. | 4 тести багатьох акаунтів, дедуплікації, повтору запису та ідентичності джерела пройшли. |
| 51. Автоматичний AI-аналіз | completed | backend/models.py, backend/database.py, backend/classification_queue.py, backend/classification_queue_api.py, backend/main.py, backend/test_classification_queue_api.py. Погоджені пости передаються до наявної черги з повторною перевіркою дозволів. | 10 тестів черги, дозволів, кешу, моніторингу та міграції пройшли. |
| 52. Відновлення після переривання | completed | backend/models.py, backend/coordinator_service.py, backend/main.py, backend/test_classification_queue_api.py. Диспетчер має персистентне блокування власника й відновлює безпечні завдання. | 3 тести переривання, захисту від повторного запуску й сумісності пройшли. |
| 53. Глобальне управління автоматизацією | completed | backend/automation_control.py, backend/models.py, backend/coordinator_service.py, backend/main.py, backend/monitor_service.py, backend/classification_queue.py, backend/classification_queue_api.py, backend/test_classification_queue_api.py, frontend/src/App.jsx. Загальний перемикач, пауза й аварійне блокування. | 4 тести API, збірка, lint і браузерна перевірка пройшли. |
| 54. Тестування планувальника | completed | backend/test_classification_queue_api.py. Наскрізний сценарій паузи, перезапуску, нічного графіка, індивідуального перевизначення та одноразового запуску. | 65 тестів backend пройшли. |
| 55. База вакансій | completed | backend/models.py, backend/vacancy_api.py, backend/main.py, backend/test_classification_queue_api.py. Каталог із полями вакансії, актуальністю, перевіркою й архівуванням. | 2 тести каталогу та міграції пройшли. |
| 56. Імпорт вакансій | completed | backend/vacancy_api.py, backend/test_classification_queue_api.py. Ручний запис і масовий імпорт до 500 вакансій із перевіркою полів та дедуплікацією. | 2 тести каталогу й імпорту, включно з конкурентними запитами, пройшли. |
| 57. Шаблони публікацій | completed | backend/models.py, backend/publication_templates_api.py, backend/main.py, backend/test_classification_queue_api.py, frontend/src/App.jsx. Редактор, перевірка полів і попередній перегляд на вакансії. | 2 тести API, збірка, lint і браузерний тест пройшли. |
| 58. AI-генерація оголошень | completed | backend/ai_service.py, backend/models.py, backend/publication_drafts_api.py, backend/main.py, backend/test_classification_queue_api.py. Gemini визначає структуру, текст складається з перевірених полів і прив’язується до редакції вакансії. | 3 тести структури, застарілих даних і шаблонів пройшли. |
| 59. Дозволені джерела публікацій | completed | backend/chat_sync_service.py, backend/models.py, backend/publication_sources_api.py, backend/work_hours.py, backend/main.py, backend/test_classification_queue_api.py. Правила, часовий пояс, добовий ліміт і явний дозвіл на публікацію. | 2 тести обмежень джерела та незалежних дозволів пройшли. |
| 60. Планування публікацій | completed | backend/models.py, backend/publication_plans_api.py, backend/main.py, backend/test_classification_queue_api.py, frontend/src/App.jsx. Календар, скасування, перевірка актуальності й атомарне резервування ліміту. | 2 тести API, збірка, lint і браузерний тест пройшли. |
| 61. Обробник публікацій | completed | backend/models.py, backend/database.py, backend/publication_rules.py, backend/publication_service.py, backend/publication_plans_api.py, backend/coordinator_service.py, backend/telegram_service.py, backend/main.py, backend/test_classification_queue_api.py. Обробник із симуляцією за замовчуванням і повторною перевіркою перед відправленням. | Пройшли тести підмінного Telegram, невизначеного результату, відкликання дозволу, відновлення та міграції. |
| 62. Інтерфейс вакансій | completed | frontend/src/App.jsx, frontend/src/VacancyWorkflows.jsx. Каталог, імпорт, шаблони, джерела, чернетки, календар та історія. | 4 інтеграційні тести, збірка, lint і наскрізний браузерний тест пройшли. |
| 63. Реєстрація вхідних звернень | completed | backend/models.py, backend/chat_sync_service.py, backend/telegram_service.py, backend/candidate_inquiries_api.py, backend/main.py, backend/test_classification_queue_api.py. Реєстрація підтвердженого прямого вхідного повідомлення з погодженого приватного чату. | 2 тести з підмінним Telegram пройшли. |
| 64. База кандидатів | completed | backend/models.py, backend/candidate_store.py, backend/candidate_inquiries_api.py, backend/main.py, backend/test_classification_queue_api.py. Мінімальні картки, 90-денний строк, локальний доступ, очищення та видалення. | 3 тести міграції, конфіденційності й видалення пройшли. |
| 65. Захист від дублікатів | completed | backend/models.py, backend/database.py, backend/candidate_store.py, backend/candidate_inquiries_api.py, backend/test_classification_queue_api.py. Одне звернення на автора, UTC-час і текст зі збереженням походження. | 3 тести дедуплікації, збереження й видалення пройшли. |
| 66. AI-аналіз вхідних звернень | completed | backend/models.py, backend/candidate_store.py, backend/candidate_analysis_api.py, backend/candidate_matching.py, backend/main.py, backend/test_classification_queue_api.py. Окрема згода, приховування контактів і збереження наміру, професії, країни, релевантності й упевненості. | 3 тести аналізу, дедуплікації й видалення пройшли. |
| 67. Підбір вакансій | completed | backend/candidate_inquiries_api.py, backend/candidate_matching.py, backend/candidate_store.py, backend/test_classification_queue_api.py. Зіставлення професії та країни з чинними перевіреними вакансіями. | 2 тести аналізу й актуальності підбору пройшли. |
| 68. Чернетки відповідей | completed | backend/models.py, backend/candidate_store.py, backend/candidate_matching.py, backend/candidate_replies_api.py, backend/main.py, backend/test_classification_queue_api.py. Локальні чернетки з перевіреними фактами або уточненням. | 3 тести чернеток, відповідностей і конфіденційності пройшли. |
| 69. Обробка діалогів | completed | backend/models.py, backend/candidate_store.py, backend/candidate_inquiries_api.py, backend/candidate_analysis_api.py, backend/candidate_replies_api.py, backend/test_classification_queue_api.py. Стани, передача людині, відмова й видалення. | 3 тести, включно із симуляцією діалогу, пройшли. |
| 70. CRM кандидатів | completed | backend/candidate_inquiries_api.py, backend/candidate_store.py, backend/test_classification_queue_api.py, frontend/src/CandidatesPage.jsx, frontend/src/App.jsx. Фільтри, статуси, історія, відповідності та вибірковий експорт. | 3 тести API, збірка, lint і браузерний тест пройшли. |
| 71. Загальна статистика | completed | backend/analytics_stats.py, backend/main.py, backend/work_hours.py, backend/publication_plans_api.py, backend/test_classification_queue_api.py, frontend/src/App.jsx. Dashboard бере лічильники, графік і останні події з SQLite. | 2 тести API, збірка, lint і браузерна перевірка пройшли. |
| 72. Статистика акаунтів | completed | backend/analytics_stats.py, backend/main.py, backend/test_classification_queue_api.py, frontend/src/AnalyticsPage.jsx, frontend/src/App.jsx. Доступність, завдання, помилки й виміряна тривалість. | 2 тести API, збірка, lint і браузерний тест пройшли. |
| 73. Статистика джерел | completed | backend/analytics_stats.py, backend/main.py, backend/test_classification_queue_api.py, frontend/src/AnalyticsPage.jsx, frontend/src/App.jsx. Дозволені повідомлення, добровільні та релевантні звернення й помилки за джерелом. | 2 тести API, збірка, lint і браузерний тест пройшли. |
| 74. Статистика Gemini | completed | backend/gemini_metrics.py, backend/models.py, backend/ai_service.py, backend/classification_service.py, backend/classification_queue.py, backend/candidate_analysis_api.py, backend/main.py, backend/test_classification_queue_api.py, frontend/src/AnalyticsPage.jsx. Виміряні лічильники й оцінка за доступними токенами. | 18 тестів класифікації та кешу і повторний тест лічильників пройшли. Збірка, lint і браузерний тест пройшли. |
| 75. Періодичні звіти | completed | backend/analytics_reports.py, backend/main.py, backend/test_classification_queue_api.py, frontend/src/AnalyticsPage.jsx, frontend/src/App.jsx. Додано локальні звіти за день, тиждень і місяць із CSV. Конверсія показує частку звернень зі збереженою чернеткою відповіді. | Тест API для меж періодів і CSV, збірка та lint пройшли. |
| 76. Резервне копіювання | completed | backend/backup_sqlite.py, backend/database.py, backend/test_backup_sqlite.py, docs/SQLITE_BACKUP.md. Додано перевірені копії SQLite, автоматичну копію перед зміною схеми та відновлення з попереднім знімком. Створено дві копії робочих баз у data/backups. | 3 тести SQLite та міграції пройшли. |
| 77. Оптимізація ресурсів | completed | backend/classification_queue.py, backend/coordinator_service.py, frontend/src/App.jsx, frontend/src/DashboardChart.jsx. Прибрано холості записи планувальника, обмежено журнали, винесено графік в окремий пакет і виправлено попередження lint. | 8 тестів черги, масштабу і публікацій пройшли. Окремий синтетичний тест 50 акаунтів: пік 126,8 МіБ, 13,97 с CPU за 13,69 с. Збірка і lint пройшли без попереджень. |
| 78. Локальний запуск | completed | scripts/start.ps1, scripts/stop.ps1, scripts/local_services.py, scripts/test_local_services.py, frontend/local_vite.mjs, docs/LOCAL_START.md. Додано керований запуск на loopback, перевірку портів і готовності, штатну зупинку та інструкцію повторного запуску й опціонального автозапуску. | 2 тести на зайнятому порту й підмінних HTTP-процесах, включно з повторним запуском. Синтаксис Node перевірено. |
| 79. Наскрізне тестування | completed | PROGRESS.md, CHANGELOG.md. Перевірено синтетичні акаунти, джерела, вакансії та звернення, міграції, повтори, перезапуск, черги й аварійну зупинку. | 89 тестів backend і 2 тести запуску пройшли. У браузері пройшли фінальні перевірки каталогу, Dashboard, звітів і CSV. |
| 80. Фінальний аудит | completed | README.md, FINAL_REPORT.md. Задокументовано запуск, результати аудиту, розташування копій, обмеження й перевірки власника. | Повторно пройшли 89 тестів backend і 2 тести запуску. Збірка та lint без попереджень. Дві робочі бази й дві копії пройшли перевірку SQLite. |

Координатор перевіряє дозволи каталогу під час розподілу завдань. Вхідні звернення реєструються вручну з підтвердженням згоди й перевіркою одного повідомлення.

## Додаткова вимога після плану

| Вимога | Статус | Перевірка й наступний крок |
| --- | --- | --- |
| До 100 активних Telegram-акаунтів | completed | Чотири офлайн-навантаження та браузерний тест пройшли. Результат стосується одного backend-процесу, дозованого паралелізму та синтетичних клієнтів. Оновлення підготовлено в коді, робочий процес не перезапускався. [Вимірювання й обмеження](FINAL_REPORT.md#навантажувальна-перевірка-100-акаунтів) |
| Аудит Neuro Commenting | completed | Виправлено доступи до джерел і додано GUI для робочих годин, планування, параметрів черги, промпта та локальних чернеток. Зміни перевірено офлайн. [Статуси й обмеження](FINAL_REPORT.md#аудит-neuro-commenting) |
| Повторний аудит Neuro Commenting | completed | Додано автоматичні локальні Gemini-чернетки, вимкнені за замовчуванням. Пройшли 96 офлайн-тестів backend, збірка, lint і браузерна перевірка увімкнення Gemini-чернеток та масового призначення ролі 100 акаунтам. [Статуси аудиту](FINAL_REPORT.md#аудит-neuro-commenting) |
| Наскрізна перевірка 6410138 | completed | Два прогони GUI → FastAPI → координатор → моніторинг → AI-черга → локальні чернетки → SQLite → GUI з підмінними провайдерами. Перевірено паузу, відновлення, аварійну зупинку та перезапуск. |
| Фінальне введення Neuro Commenting у роботу | completed | Резервні копії, штатний запуск, міграція та звірка наявних даних. Перевірено вісім робочих розділів, 98 офлайн-тестів, збірку, lint і вимкнену автоматизацію. Додано [посібник](NEURO_COMMENTING_GUIDE.md). |
| Аудит і проєктування Parsers | completed | Підтверджено заглушку Parser, описано спільні компоненти, прогалини й умови допуску до збору та AI. Сформовано [план реалізації](PARSERS_PLAN.md). |
| Сервер Parsers | completed | API профілів і запусків, дозволи, спільний координатор, SQLite, пошук, три формати експорту, ліміти та видалення. Пройшли 11 офлайн-тестів Parsers. Реальний AI заблоковано. [Документація сервера](docs/PARSERS_BACKEND.md) |
| Інтерфейс Parsers | completed | Реалізовано профілі, вибір акаунтів і джерел, розклади, керування, статистику, серверну пагінацію, вибіркове видалення, експорт і перехід у Neuro Commenting. Пройшли 108 комбінованих тестів backend, браузерний тест, збірка й lint. [Інтерфейс та API](docs/PARSERS_BACKEND.md) |
| Фінальне введення Parsers у роботу | completed | Повний браузерний цикл, чотири заміри до 100 000 повідомлень, оптимізація SQLite, міграція після резервного копіювання та дев’ять розділів на робочому стеку. Обробники вимкнено. [Звіт](FINAL_REPORT.md#фінальна-перевірка-parsers) · [Посібник](PARSERS_GUIDE.md) |
| Аудит і проєктування Chat Mailings | completed | Підтверджено заглушку Campaigns, перевірено чинні публікації вакансій, SQLite та координатор. Підготовлено [план реалізації](CHAT_MAILINGS_PLAN.md). |
| Сервер Chat Mailings | completed | FastAPI, додаткова схема SQLite, профілі, дозволи, медіа, перегляд і симуляція, спільна черга, історія, звіти й офлайн-тести. Робочі дані залишено поза етапом. [API](docs/CHAT_MAILINGS_API.md) |
| Інтерфейс Chat Mailings | completed | Сім вкладок Campaigns, погоджені джерела, вкладення, симуляція, керування, звірка й звіти. Додано сценарій Chrome на ізольованій SQLite. [Інтерфейс та API](docs/CHAT_MAILINGS_API.md#інтерфейс-campaigns) |
| Фінальна перевірка Chat Mailings | completed | Серверна пагінація редактора, спільна дедуплікація з Вакансіями, синтетичні заміри, копії SQLite та робоча міграція. Автоматизація вимкнена. [Звіт](FINAL_REPORT.md#фінальна-перевірка-chat-mailings) |
| Українська локалізація GramGPT | completed | Українські підписи в усіх розділах, включно із заглушками. Підтримку локалі закріплено в README та AGENTS.md. |

## Блокери робочого запуску

- Блокер портів 8000 і 5173 закрито. Під час фінального запуску обидва порти були вільні. Штатні frontend і backend запущено на loopback. [Інструкція](docs/LOCAL_START.md)

## Аудит джерел Parser V3

- Перевірено відкриті набори й каталоги. Підтверджено завантаження CSV-вибірки TeraGram і JSON TGSonar. [Результати](PARSER_V3_SOURCES_AUDIT.md)
- Блокер перевірки повного TeraGram — GRO.data не відповів. Точна кількість російськомовних груп у повному наборі залишається невідомою.
- Для локальної контрольної точки знайдено портативний Git без системної інсталяції.

## Реалізація Parser V3

- Для @en_SearchBot реалізовано підтвердження фільтра 👥, пагінацію ➡️, показ поточного слова і захищене відновлення курсора. Запуск №29 у робочій SQLite залишився на паузі 10/60. [Звіт](PARSER_V3_REPORT.md#фільтр-груп-і-пагінація-en_searchbot)

- Усунено блокування запусків Telegram і @en_SearchBot простроченим FloodWait. Обидві позиції 0/60 збережено. Цільовий каталог приймає доступні публічні групи з неперевіреним або обмеженим правом писати. Оновлений стек запущено з вимкненою загальною автоматизацією. [Діагностика](PARSER_V3_REPORT.md#діагностика-черги-і-критерії-доступності)

- Підготовлено автоматичний запуск @en_SearchBot в блоці 03. На підмінному Telethon перевірено надсилання слова пресету, перехід між сторінками, повтори, чергу, експорт і FloodWait. Робочий backend не перезапускали. [Звіт](PARSER_V3_REPORT.md#автоматизація-en_searchbot)

- Виправлено TXT і копіювання саме в журналі знайдених спільнот блоку 07. Обсяг «Підтверджені відкриті» використовує ті самі критерії, що й список груп. [Звіт](PARSER_V3_REPORT.md#txt-із-журналу-знайдених-спільнот)

- Виправлено вивантаження TXT у блоці 07. Chrome завантажив 21 унікальне ім’я з робочого каталогу. Для @en_SearchBot лишається блокер дозволу на автоматизацію та чинна заборона надсилання в Telegram під час розробки. [Звіт](PARSER_V3_REPORT.md#перевірка-en_searchbot-і-вивантаження-txt)

- Підключено Telediscover та автоматичне сканування погоджених каталогів до активного пресету. Спільний запуск керує пошуком і перевіркою. Публічний запит Telediscover повернув 7 каналів, які відсіює перевірка типу. Робочі 21 підтверджена група й 301 вебкандидат збережені. Підтвердження цілі 500 груп за 24 години потребує дозволеного живого прогону. [Звіт](PARSER_V3_REPORT.md#спільний-запуск-і-telediscover)

- Додано спільне керування пошуком, сім згортаних блоків, імпорт результатів і TXT-експорт. Офлайн-аудит оновленого пресету з початковою мовою `ru` дав 21 підтверджену групу. Робочі 1 784 записи каталогу та 301 вебкандидат збережено. [Фінальна перевірка Parser V3](PARSER_V3_REPORT.md#фінальна-перевірка-цілі-та-джерел)
- Блокер продуктивності. Показник 500 нових підтверджених груп за 24 години не підтверджено. Робочий координатор зберігає FloodWait. Правила розробки обмежують перевірку Telegram і ботів підмінними клієнтами.

- Встановлено початковий редагований пресет «Працевлаштування». Офлайн знайдено 32 унікальні підтверджені цільові групи. Робочу інвентаризацію 1 784 груп і 301 вебкандидата збережено. Вебпошук на паузі, загальна автоматизація та перевірка зупинені. [Звіт](PARSER_V3_REPORT.md#цільові-пресети-та-офлайн-аудит)

- Додано незалежний блок «Перевірка кандидатів» із запуском, паузою, відновленням та зупинкою. Після перезапуску активна перевірка переходить на паузу зі збереженням прогресу. У Chrome перевірено команди, показники та мобільну верстку. У робочій SQLite збережено 370 кандидатів і 1 776 груп. Загальна автоматизація вимкнена, вебпошук на паузі. [Звіт](PARSER_V3_REPORT.md#незалежна-перевірка-кандидатів)

- Прибрано 81 повторний рядок із черги вебпошуку. Збережено 370 унікальних кандидатів і 1 776 груп каталогу. [Звіт](PARSER_V3_REPORT.md#дедуплікація-черги-каталогу-та-експорту)

- Відновлено 380 унікальних вебкандидатів із наявної черги й перенесено одну раніше підтверджену групу без нових зовнішніх запитів. У Chrome звірено каталог з 1 776 групами, діагностику та причини по запитах. Вебпошук на паузі.

- Усунено обмеження одного запиту на рушій за інтервал. Додано SQLite-чергу, видимий прогрес та коректну перевірку Tavily. Збережено резервну копію робочої бази вебпошуку. [Діагностика](PARSER_V3_REPORT.md#діагностика-розкладу-і-квот)

- Додано вебпошук окремих груп. Безкоштовні публічні виклики Common Crawl і Wikimedia відповіли. Жива перевірка Tavily, Serper і Exa потребує ключів безкоштовних акаунтів. [Звіт](PARSER_V3_REPORT.md#вебпошук-telegram-груп)
- Пройшли 16 цільових тестів backend, lint, збірка та перевірка в Chrome. Створено чотири резервні копії. Вебпошук зупинено.

- Усунено HTTP 404 від застарілого запущеного backend штатним перезапуском. У реальному Chrome перевірено керування джерелами й усі 1 731 записи на 70 сторінках без запиту. Автоматизація вимкнена.

- Додано обов’язковий модуль автоматичного пошуку джерел. Перевірено публічні API п’яти платформ, створено реєстр, розклад і панель керування. [Звіт](PARSER_V3_REPORT.md#автоматичний-пошук-джерел)

- Створено незалежний каталог SQLite FTS5 із потоковим імпортом, джерелами, фільтрами та статистикою. У робочий каталог імпортовано 1 731 унікальний запис TGSonar.
- Інтегровано каталог із чинним пошуком і перевіркою прав. Основну SQLite та каталог скопійовано через SQLite Backup API. [Звіт](PARSER_V3_REPORT.md)
- Пройшли перевірки форматів і ліцензій, 7 вибіркових регресій суміжних модулів, lint і збірка frontend. В ізольованому замірі імпортовано 50 000 синтетичних рядків CSV.
- Блокер повного TeraGram — GRO.data не відповів на запит метаданих. Живе підтвердження імпортованих чатів обмежене правилами розробки.

## Початковий аудит

- Робоча копія — кореневі backend і frontend. Вкладений дубль виключено з розробки.
- Синхронізація має окремі таблиці каталогу, членства й стану. Продуктовий список дозволених каналів залишається окремим.
- Наявні сторінка Accounts, керування ролями, AI-черга та сервіс координатора. Розділ Channels & Chats ще не використовує каталог синхронізації.
- Щоб застосувати схему кроку 27, потрібен запуск актуального backend.
