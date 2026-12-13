// Межа інтервалів — 7 діб, як і в backend.
export const MAX_INTERVAL = 10080 * 60
export const shortDays = ['Пн', 'Вт', 'Ср', 'Чт', 'Пт', 'Сб', 'Нд']
export const paceFields = ['interval_seconds', 'hours', 'max_groups', 'daily_posts']
export const emptyPace = { interval_seconds: null, hours: null, max_groups: null, daily_posts: null }

/** Інтервал у секундах; старі чернетки містять лише хвилини. */
export function intervalSeconds(form, field) {
  const seconds = form[`${field}_seconds`]
  return seconds == null || seconds === '' ? Number(form[`${field}_minutes`] || 0) * 60 : Number(seconds)
}

export function formatDuration(total) {
  if (total == null) return '—'
  if (!total) return 'Вимкнено'
  const parts = [[Math.floor(total / 3600), 'год'], [Math.floor(total % 3600 / 60), 'хв'], [total % 60, 'с']]
  return parts.filter(([value]) => value).map(([value, unit]) => `${value} ${unit}`).join(' ')
}

export function hoursSummary(hours) {
  if (!hours) return 'Без графіка кампанії'
  if (!hours.windows.length) return 'Порожній графік — публікації заблоковано'
  const groups = new Map()
  for (const window of hours.windows) {
    const key = `${window.start}–${window.end}`
    groups.set(key, [...new Set([...(groups.get(key) ?? []), window.weekday])].sort())
  }
  return [...groups].map(([time, days]) => `${days.map(day => shortDays[day]).join(', ')} ${time}`).join('; ')
}

/** Нормалізує власні налаштування для API: лише акаунти профілю й лише непорожні записи. */
export function paceForPayload(pace, accountIds) {
  const allowed = new Set(accountIds.map(String))
  return Object.fromEntries(Object.entries(pace ?? {})
    .filter(([id, value]) => allowed.has(String(id)) && paceFields.some(field => value?.[field] != null))
    .map(([id, value]) => [id, Object.fromEntries(paceFields.map(field => [field, value[field] ?? null]))]))
}
