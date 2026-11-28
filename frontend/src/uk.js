const messages = {
  'Account not found': 'Акаунт не знайдено.',
  'Account is unavailable': 'Акаунт недоступний.',
  'Telegram account is disabled': 'Акаунт Telegram вимкнено.',
  'Telegram account is not connected': 'Акаунт Telegram не підключено.',
  'Account changed during availability check': 'Акаунт змінено під час перевірки доступності.',
  'This phone number is already registered': 'Цей номер телефону вже зареєстровано.',
  'Account role changed since it was read': 'Роль акаунта змінилася. Оновіть список.',
  'Chat not found': 'Чат не знайдено.',
  'A connected account with an assigned role is required': 'Потрібен підключений акаунт із призначеною роллю.',
  'Account or chat snapshot changed during synchronization': 'Акаунт або список чатів змінився під час синхронізації.',
  'Telegram rate limit': 'Telegram обмежив частоту запитів.',
  'Telegram session is not authorized': 'Сеанс Telegram не авторизовано.',
  'Telegram synchronization timed out': 'Вичерпано час очікування синхронізації з Telegram.',
  'Telegram synchronization failed': 'Не вдалося синхронізуватися з Telegram.',
  'Preset not found': 'Набір налаштувань не знайдено.',
  'Invalid Telegram channel username': 'Неправильне ім’я користувача каналу Telegram.',
  'Channel already exists': 'Цей канал уже існує.',
  'Channel not found': 'Канал не знайдено.',
  'Limit must be between 1 and 100': 'Задайте ліміт від 1 до 100.',
  'Monitoring role is required': 'Потрібна роль моніторингу.',
  'Recruiting role is required': 'Потрібна роль рекрутингу.',
  'Synchronization schedule is disabled': 'Розклад синхронізації вимкнено.',
  'Failed to fetch': 'Не вдалося з’єднатися з локальним сервером.',
  'NetworkError when attempting to fetch resource.': 'Не вдалося з’єднатися з локальним сервером.',
  'Unknown IANA timezone': 'Невідомий часовий пояс IANA.',
  'Work window must have distinct start and end times': 'Початок і кінець робочого проміжку мають відрізнятися.',
  'Template contains an unsupported vacancy field': 'Шаблон містить непідтримуване поле вакансії.',
}

export function uiError(detail, fallback = 'Не вдалося виконати запит. Перевірте заповнені поля.') {
  if (Array.isArray(detail)) return 'Перевірте заповнені поля та повторіть дію.'
  if (typeof detail !== 'string' || !detail.trim()) return fallback
  if (Object.hasOwn(messages, detail)) return messages[detail]
  if (/^HTTP \d{3}$/.test(detail)) return `Помилка запиту (${detail}).`
  return /[А-Яа-яІіЇїЄєҐґ]/u.test(detail) ? detail : fallback
}
