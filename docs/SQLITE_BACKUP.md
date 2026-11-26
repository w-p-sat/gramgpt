# Резервне копіювання SQLite

Команди виконуються в корені GramGPT. Копія створюється через SQLite Backup API та перевіряється перед появою в `data/backups/`. Можна копіювати відкриту базу, зокрема за наявності WAL.

```powershell
& backend/.venv/Scripts/python.exe backend/backup_sqlite.py create data/gramgpt.db
& backend/.venv/Scripts/python.exe backend/backup_sqlite.py create backend/data/coordinator.db
& backend/.venv/Scripts/python.exe backend/backup_sqlite.py verify "data/backups/ІМʼЯ.db"
```

Другу команду використовуйте, якщо існує окрема база старого координатора. Перед зміною схеми наявної основної бази backend автоматично створює перевірену копію. Копії містять робочі дані, зберігайте їх у захищеному сховищі й видаляйте за своєю політикою зберігання.

Для відновлення зупиніть GramGPT і закрийте інші підключення до бази. Перевірте потрібну копію, передайте шлях до відповідної бази і підтвердьте зупинку. Утиліта збереже поточну ціль перед відновленням і перевірить результат. Для відкату відновіть попередню копію тією самою командою.

```powershell
& backend/.venv/Scripts/python.exe backend/backup_sqlite.py restore "data/backups/ІМʼЯ.db" --destination data/gramgpt.db --confirm-stopped
```

SQLite-копії охоплюють тільки базу. Сесії Telegram і конфігурацію зберігайте окремо.
