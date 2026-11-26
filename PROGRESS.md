# Прогрес GramGPT

Завершено 50 із 80 кроків (62,5%). Наступний крок — 51.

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
| 51–80 | pending | Послідовність у PLAN.md. | — |

Координатор перевіряє дозволи каталогу під час розподілу завдань. Поточний монітор та AI-черга використовують власні списки джерел. Розподіл вхідних звернень очікує на модель добровільних звернень із кроку 63.

## Початковий аудит

- Робоча копія — кореневі backend і frontend. Вкладений дубль виключено з розробки.
- Синхронізація має окремі таблиці каталогу, членства й стану. Продуктовий список дозволених каналів залишається окремим.
- Наявні сторінка Accounts, керування ролями, AI-черга та сервіс координатора. Розділ Channels & Chats ще не використовує каталог синхронізації.
- Щоб застосувати схему кроку 27, потрібен запуск актуального backend.
