import { useEffect, useRef, useState } from 'react'
import { uiError } from './uk'
export { vacancyFormInput as input } from './VacancyWorkflows'

export const button = 'rounded-lg border border-white/15 px-3 py-2 text-sm text-white hover:bg-white/10 disabled:opacity-40'
export const primary = button + ' bg-[#a3ff12]/15 border-[#a3ff12]/40'
export const grid = 'grid gap-3 sm:grid-cols-2'
export const root = 'chat-mailings'
export const mediaNames = { photo: 'Фото', video: 'Відео', document: 'Документ PDF', sticker: 'Стікер WebP' }
export const json = (method, value = {}) => ({
  method, headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(value),
})
export function route(path, params = {}) {
  const query = new URLSearchParams(Object.entries(params).flatMap(([key, value]) => {
    if (value === '' || value == null) return []
    return Array.isArray(value) ? value.map(item => [key, item]) : [[key, value]]
  }))
  return query.size ? path + '?' + query : path
}
export const statuses = {
  running: 'Виконується', paused: 'На паузі', completed: 'Завершено', stopped: 'Зупинено',
  planned: 'Заплановано', processing: 'В обробці', published: 'Опубліковано', simulated: 'Симуляцію виконано',
  cancelled: 'Скасовано', failed: 'Помилка', review: 'Потребує звірки',
}
export const errors = {
  vacancy_stale: 'Вакансія втратила чинність', content_invalid: 'Текст порожній або задовгий',
  media_unavailable: 'Файл відсутній або пошкоджений', schedule_past: 'Запланований час минув',
  outside_campaign_hours: 'Поза робочими годинами кампанії', source_not_approved: 'Немає чинного погодження',
  media_not_allowed: 'Правила групи забороняють цей тип вкладення', outside_source_hours: 'Поза робочими годинами групи',
  no_account: 'Жоден вибраний рекрутер не має доступу, потрібних прав або робочих годин',
  daily_quota: 'Вичерпано денну квоту', minimum_interval: 'Конфлікт мінімального інтервалу', duplicate: 'Вакансія вже запланована або опублікована в цій групі',
  campaign_publication_limit: 'Кількість груп перевищує ліміт публікацій профілю',
  publication_invalid: 'Слот прострочено або його умови більше не виконуються',
  source_excluded: 'Група в чорному списку розсилок',
  flood_wait: 'Telegram FloodWait', slow_mode: 'Повільний режим Telegram (Slow Mode)', rate_limit: 'Обмеження Telegram',
  timeout: 'Вичерпано час очікування', permanent: 'Публікацію відхилено', unavailable: 'Сервіс недоступний',
  unauthorized: 'Акаунт не авторизовано', interrupted: 'Виконання перервано', task_cancelled: 'Завдання скасовано',
  source_rejected: 'Група у відхилених: публікації заборонені',
  account_limits_missing: 'Не вказано ліміти груп і публікацій на акаунт',
  message_not_found: 'Повідомлення не знайдено двічі, видалення не підтверджено', ads_forbidden: 'Правила групи забороняють рекламу',
  account_group_limit: 'Вичерпано ліміт груп на акаунт', account_daily_limit: 'Вичерпано добовий ліміт публікацій акаунта',
  spam_block: 'SpamBlock: Telegram обмежив акаунт', account_banned: 'Акаунту заборонено публікувати',
  account_unauthorized: 'Сесію акаунта втрачено', account_restricted: 'Акаунт обмежено в цій групі',
  posting_forbidden: 'Публікації в групі заборонені для учасників', plain_forbidden: 'Група забороняє текстові повідомлення',
  media_forbidden: 'Група забороняє вкладення', admin_required: 'Публікувати можуть лише адміністратори',
  write_forbidden: 'Telegram заборонив писати в групу', chat_restricted: 'Групу обмежено для акаунта',
  guest_forbidden: 'Потрібно вступити до групи', access_lost: 'Доступ до групи втрачено',
  removed: 'Акаунт більше не учасник групи', not_sent: 'Повідомлення не надіслано',
  unknown_outcome: 'Результат невідомий, потрібна звірка', campaign_checks: 'Умови кампанії змінилися перед надсиланням',
  limit_changed: 'Змінилися ліміти, доступ або погодження', group_rejected: 'Групу переведено до відхилених',
  message_deleted: 'Повідомлення недоступне, причина не встановлена', message_not_visible: 'Повідомлення не видно: модерація або видалення',
  manual: 'Встановлено вручну', disabled: 'Акаунт вимкнено', disconnected: 'Акаунт не підключено',
  consent_revoked: 'Згоду відкликано', blocked: 'Заблоковано',
}
export function useData(request, path, revision = 0, poll = 0) {
  const [result, setResult] = useState({})
  const manual = useRef(null)
  useEffect(() => {
    if (!path) return
    const controller = new AbortController()
    const generation = { current: 0 }
    const waiting = { current: false }
    // A hidden tab skips polling and refreshes as soon as it becomes visible again.
    const visible = () => {
      if (waiting.current && document.visibilityState === 'visible') { waiting.current = false; load() }
    }
    document.addEventListener('visibilitychange', visible)
    async function load(refreshing = false) {
      if (controller.signal.aborted) return
      if (!refreshing && poll && generation.current && document.visibilityState === 'hidden') { waiting.current = true; return }
      const current = ++generation.current
      try {
        const data = await request(path, { signal: controller.signal })
        if (!controller.signal.aborted && current === generation.current) setResult({ path, data })
      } catch (error) {
        if (!controller.signal.aborted && current === generation.current) setResult({ path, error: uiError(error.message) })
        if (refreshing) throw error
      }
      if (!refreshing && poll && !controller.signal.aborted) setTimeout(load, poll)
    }
    manual.current = () => load(true)
    load()
    return () => { controller.abort(); manual.current = null; document.removeEventListener('visibilitychange', visible) }
  }, [path, poll, request, revision])
  return { ...(path && result.path === path ? result : {}), refresh: () => manual.current?.() }
}

export const dateLabel = value => value ? new Date(value).toLocaleString('uk-UA') : '—'
