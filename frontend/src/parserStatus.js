import { dateLabel } from './mailingData'

// Фактичний стан процесів парсера. «Виконується» показується лише тоді, коли процес справді може працювати зараз.
const result = (status, tone, reason = null, until = null) => ({ status, tone, reason, until })
const working = reason => result('Виконується', 'run', reason)
const idle = { paused: result('На паузі', 'pause'), stopped: result('Зупинено', 'stop'), completed: result('Завершено', 'stop') }
const flood = until => result('FloodWait', 'wait', 'Telegram обмежив запити парсера', until)

const unknownQuota = new Set(['bot_quota_refresh_required', 'bot_quota_keyboard_missing', 'bot_reply_unrecognized',
  'bot_start_pending', 'bot_start_unconfirmed'])
export const botErrorText = bot => ({
  unconfirmed_action: 'Немає даних для безпечного відновлення попередньої дії.',
  group_filter_missing: 'Бот не повернув однозначну кнопку фільтра груп.',
  group_filter_unconfirmed: 'Бот не підтвердив застосування фільтра груп.',
  ambiguous_reply: 'Не вдалося однозначно пов’язати відповідь із поточним пошуком. Перевірте діалог із ботом. Якщо потрібну відповідь неможливо визначити, пропустіть поточне слово.',
  previous_unconfirmed_action: 'Це слово вже має непідтверджену дію в попередньому запуску. Перевірте діалог або пропустіть слово.',
  legacy_unfiltered_page: 'Попередню сторінку збережено без підтвердження фільтра груп.',
  message_changed: 'Збережена сторінка змінилася.',
  pagination_changed: 'На сторінці більше немає однозначної кнопки переходу.',
  pagination_missing: 'Бот показує наступну сторінку, але кнопку переходу не розпізнано.',
  service_limit: 'Бот повідомив про обмеження доступу.',
  bot_grant_expired: 'Строк підтвердженої квоти минув. Курсор збережено.',
  bot_action_permission_required: bot.next_action === 'next'
    ? 'Бот має підтвердити доступність безплатного режиму для переходу.'
    : 'Бот має підтвердити доступність безплатного режиму для дії.',
  bot_user_confirmation_required: 'Підтвердження користувача вимкнено. Курсор збережено.',
  bot_quota_refresh_required: 'Квоту не підтверджено: після попередньої дії бот ще не показав у відповіді My залишок пошуків і переглядів. Прогрес збережено. '
    + (bot.next_cycle_at ? `Наступна перевірка квоти — ${dateLabel(bot.next_cycle_at)}.` : 'Натисніть «Продовжити» у блоці SearchBot, щоб перевірити квоту знову.'),
  bot_quota_keyboard_missing: 'Не знайдено однозначної кнопки My. Курсор збережено.',
  bot_quota_exhausted: 'За останньою відповіддю My залишку недостатньо для безпечної дії.',
  bot_reply_unrecognized: 'Бот відповів, але лічильники квоти не розпізнано. Залишок невідомий. Прогрес збережено.',
  bot_terms_required: 'Бот просить прийняти умови використання. Прийміть або відхиліть їх у Telegram самостійно, потім натисніть «Продовжити».',
  bot_initialization_permission_required: 'Для автоматичного Start вкажіть підтвердження дозволу сервісу або запустіть бота вручну.',
  bot_manual_action: 'Діалог існує, але пошук недоступний. Перевірте його вручну.',
  bot_start_pending: 'Команду Start надіслано. Відновіть пошук після відповіді бота.',
  bot_start_unconfirmed: 'Відповідь на Start ще не підтверджено. Перевірте діалог вручну.',
  telegram_flood_wait: 'Telegram вимагає зачекати.',
  reply_timeout: 'Час очікування відповіді минув.',
}[bot.error] ?? `Помилка Telegram · ${bot.error}`)

export const engineWait = {
  disabled: 'Вимкнено', not_in_preset: 'Не вибрано в пресеті', auth_error: 'API відхилив ключ',
  free_credit_required: 'Підтвердьте безкоштовний залишок', free_credit_exhausted: 'Безкоштовний залишок вичерпано',
  quota: 'Вичерпано квоту сервісу', local_quota: 'Вичерпано загальний ліміт GramGPT', preset_quota: 'Вичерпано квоту пресету',
  paused: 'На паузі', stopped: 'Зупинено', pacing: 'Пауза між запитами', error: 'Помилка, очікує повтору',
  rate_limited: 'Обмеження частоти сервісу', low_yield: 'Пауза після 12 порожніх відповідей',
  no_new_queries: 'Усі фрази виконано', waiting_cycle: 'Очікує наступного циклу',
}
const quotaWaits = new Set(['quota', 'local_quota', 'preset_quota', 'free_credit_required', 'free_credit_exhausted'])

export function nativeStatus(progress, floodUntil) {
  if (!progress) return idle.stopped
  const { status, waiting_reason: reason, next_check_at: until } = progress
  const skipped = [progress.skipped_queries && `повторів пропущено ${progress.skipped_queries}`,
    progress.filtered_queries && `відсіяно фільтрами ${progress.filtered_queries}`].filter(Boolean).join(', ')
  const exhausted = `Нових допустимих фраз немає${skipped ? ` · ${skipped}` : ''}`
  if (status === 'completed' && reason) return result(until ? 'Очікує наступного циклу' : 'Очікує нових фраз', 'wait', exhausted, until)
  if (status !== 'running') return idle[status] ?? idle.stopped
  if (reason === 'coordinator_paused') return result('Потрібна ручна дія', 'error', 'Автоматизацію або координатор призупинено')
  if (reason === 'flood_wait' || floodUntil) return flood(until ?? floodUntil)
  if (reason === 'no_new_queries') return result('Очікує нових фраз', 'wait', exhausted, until)
  if (reason === 'account_cooldown') return result('Очікує доступного акаунта', 'wait', 'Усі акаунти запуску мають обмеження Telegram', until)
  if (reason === 'connection_retry') return result('Помилка', 'error', 'Помилка з’єднання, повтор автоматичний', until)
  return working()
}

export function webStatus(web) {
  if (!web) return idle.stopped
  if (web.state !== 'running') return idle[web.state] ?? idle.stopped
  const enabled = web.engines.filter(engine => engine.enabled && engine.wait_reason !== 'not_in_preset')
  if (!enabled.length) return result('Потрібна ручна дія', 'error', 'Немає ввімкнених джерел, вибраних у пресеті')
  const waits = enabled.filter(engine => engine.wait_reason && engine.wait_reason !== 'pacing')
  if (waits.length < enabled.length) return working(waits.length
    ? `Очікують: ${waits.map(engine => `${engine.name} — ${engineWait[engine.wait_reason] ?? engine.wait_reason}`).join('; ')}` : null)
  const until = waits.map(engine => engine.wait_until).filter(value => value && value < '9999').sort()[0] ?? web.next_at
  const reason = waits.map(engine => `${engine.name} — ${engineWait[engine.wait_reason] ?? engine.wait_reason}`).join('; ')
  if (waits.every(engine => quotaWaits.has(engine.wait_reason))) return result('Вичерпано квоту', 'wait', reason, until)
  if (web.waiting_for_cycle) return result('Очікує наступного циклу', 'wait', reason, web.next_at)
  if (waits.some(engine => engine.wait_reason === 'no_new_queries')) return result('Очікує нових фраз', 'wait', reason, until)
  return result('Помилка', 'error', reason, until)
}

export function botStatus(bot, floodUntil) {
  if (!bot || !bot.id) return idle.stopped
  if (bot.state === 'stopped' || bot.state === 'completed') {
    return bot.next_cycle_at ? result('Очікує наступного циклу', 'wait', null, bot.next_cycle_at) : idle[bot.state]
  }
  if (bot.wait_reason === 'telegram_cooldown' || floodUntil) return flood(bot.retry_at ?? floodUntil)
  if (bot.error === 'telegram_flood_wait') return flood(bot.retry_at)
  if (bot.error === 'bot_quota_exhausted') return result('Вичерпано квоту', 'wait', botErrorText(bot), bot.next_cycle_at)
  if (unknownQuota.has(bot.error)) return result('Квота невідома', 'wait', botErrorText(bot), bot.next_cycle_at)
  if (bot.state === 'paused' && bot.next_cycle_at) {
    return result('Очікує повтору', 'wait', bot.error ? botErrorText(bot) : null, bot.next_cycle_at)
  }
  if (bot.error) return result('Потрібна ручна дія', 'error', botErrorText(bot))
  if (bot.wait_reason === 'account_cooldown') return result('Очікує доступного акаунта', 'wait', 'Акаунт бота має обмеження Telegram', bot.retry_at)
  if (bot.state === 'paused') return idle.paused
  if (['coordinator_not_running', 'automation_disabled', 'coordinator_paused'].includes(bot.wait_reason)) {
    return result('Потрібна ручна дія', 'error', 'Автоматизацію або координатор призупинено')
  }
  return working({ waiting_for_task: 'Очікує завдання координатора', telegram_pacing: 'Пауза між запитами Telegram' }[bot.wait_reason])
}

export function catalogStatus(sources) {
  if (!sources) return idle.stopped
  if (sources.state !== 'running') return idle[sources.state] ?? idle.stopped
  return sources.waiting_for_cycle ? result('Очікує наступного циклу', 'wait', null, sources.next_at) : working()
}

export function verificationState(data) {
  if (!data) return idle.stopped
  if (data.state !== 'running') return idle[data.state] ?? idle.stopped
  if (data.retry_at) return flood(data.retry_at)
  if (!data.coordinator_ready) return result('Потрібна ручна дія', 'error', data.idle_reason ?? 'Автоматизацію або координатор призупинено')
  if (data.accounts && !data.accounts.selected) return result('Очікує доступного акаунта', 'wait', 'Не вибрано акаунтів для перевірки')
  if (!data.eligible_queued) return result('Очікує кандидатів', 'wait', data.queued ? 'Кандидати в черзі ще не допущені до перевірки' : 'Черга порожня')
  if (!data.accounts?.active && data.idle_reason) return result('Очікує доступного акаунта', 'wait', data.idle_reason)
  return working()
}

export function overallStatus(processes) {
  const rank = [item => item.status === 'Виконується', item => item.status === 'FloodWait', item => item.tone === 'error',
    item => item.tone === 'wait', item => item.tone === 'pause']
  for (const match of rank) {
    const found = processes.find(match)
    if (found) return found
  }
  return idle.stopped
}
