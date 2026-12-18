import { useCallback, useEffect, useRef, useState } from 'react'
import { actionFetch } from './buttonActions'

// Спільні частини операцій з акаунтами: стан завдання береться із сервера, тому прогрес, пауза
// й результати переживають оновлення сторінки.
export const jobStatusLabels = {
  previewing: 'Перегляд виконується', ready: 'Перегляд готовий', running: 'Виконується', paused: 'Призупинено',
  stopping: 'Зупиняється', stopped: 'Зупинено', completed: 'Завершено', failed: 'Помилка',
  interrupted: 'Перервано перезапуском — потрібна дія оператора',
}
export const itemStatusLabels = {
  pending: 'Очікує', running: 'Виконується', ready: 'Готово до застосування', done: 'Виконано', failed: 'Помилка',
  skipped: 'Пропущено', needs_preview: 'Потрібен повторний перегляд', conflict: 'Конфлікт із пізнішою правкою',
  restore_required: 'Потрібне відновлення', needs_reconcile: 'Потрібна звірка',
}
export const commonReasons = {
  account_missing: 'Акаунт не знайдено', disabled: 'Акаунт вимкнено', disconnected: 'Акаунт не підключено',
  emergency_stop: 'Діє аварійна зупинка', account_restricted: 'Діє обмеження Telegram (FloodWait)',
  account_busy: 'Акаунт зайнятий іншим завданням', flood_wait: 'FloodWait: дію зупинено до завершення обмеження',
  account_unauthorized: 'Сесія не авторизована', telegram_unavailable: 'Telegram недоступний', timeout: 'Час очікування вичерпано',
  error: 'Помилка виконання', stopped: 'Зупинено оператором', restart: 'Перервано перезапуском', operator: 'Призупинено оператором',
}
export const eventLabels = {
  created: 'Завдання створено', apply: 'Застосування підтверджено', paused: 'Призупинено', resumed: 'Продовжено',
  stopped: 'Зупинено', stop_requested: 'Запит на зупинку', phase_done: 'Етап завершено', item_done: 'Елемент виконано',
  item_failed: 'Помилка елемента', item_blocked: 'Елемент пропущено', flood_wait: 'FloodWait', interrupted: 'Перервано перезапуском',
  profile_changed: 'Профіль змінився після перегляду', chat_done: 'Чат опрацьовано', run_confirmed: 'Запуск підтверджено',
  ttl_enabled_request: 'Запит на ввімкнення таймера', ttl_disabled_request: 'Запит на вимкнення таймера', reconciled: 'Звірка',
}
export const requestKey = () => (globalThis.crypto?.randomUUID?.() ?? `${Date.now()}${Math.random()}`).replace(/[^a-z0-9]/gi, '').slice(0, 32)

export function opsRequest(apiUrl) {
  return async (path, method = 'GET', body) => {
    const response = await actionFetch(`${apiUrl}/api/${path}`, {
      method, headers: body !== undefined ? { 'Content-Type': 'application/json' } : undefined,
      body: body !== undefined ? JSON.stringify(body) : undefined,
    })
    const data = await response.json().catch(() => null)
    if (!response.ok) {
      const detail = data?.detail
      const text = typeof detail === 'string' ? detail
        : Array.isArray(detail) ? detail.map(item => item.msg?.replace(/^Value error, /, '')).join('; ')
          : Array.isArray(detail?.errors) ? detail.errors.map(item => item.text).join(' ')
          : `Помилка запиту (HTTP ${response.status})`
      throw new Error(text)
    }
    return data
  }
}

export function useJob(request, base, jobId) {
  const [state, setState] = useState({ job: null, items: [], events: [], error: '' })
  const load = useCallback(async () => {
    if (!jobId) return null
    try {
      const [job, items, events] = await Promise.all([request(`${base}/jobs/${jobId}`),
        request(`${base}/jobs/${jobId}/items?limit=200`), request(`${base}/jobs/${jobId}/events?limit=100`)])
      setState({ job, items, events, error: '' })
      return job
    } catch (error) { setState(previous => ({ ...previous, error: error.message })); return null }
  }, [request, base, jobId])
  useEffect(() => {
    if (!jobId) return undefined
    const run = { stopped: false, timer: null }
    const tick = async () => {
      const job = await load()
      const active = !job || job.active || ['previewing', 'running', 'stopping'].includes(job.status)
      if (!run.stopped) run.timer = setTimeout(tick, active ? 1200 : 6000)
    }
    tick()
    return () => { run.stopped = true; clearTimeout(run.timer) }
  }, [jobId, load])
  // Без вибраного завдання стан не показується (без окремого скидання в ефекті).
  return jobId && state.job?.id === jobId ? { ...state, reload: load }
    : { job: null, items: [], events: [], error: jobId ? state.error : '', reload: load }
}


function zoneOffset(instant, zone) {
  const parts = Object.fromEntries(new Intl.DateTimeFormat('en-US', { timeZone: zone, hourCycle: 'h23', year: 'numeric',
    month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', second: '2-digit' }).formatToParts(instant)
    .map(part => [part.type, part.value]))
  return (Date.UTC(+parts.year, parts.month - 1, +parts.day, +parts.hour, +parts.minute, +parts.second) - instant.getTime()) / 60000
}

// Місцевий час у вибраному часовому поясі -> ISO з UTC (сервер приймає лише дату з поясом).
export function zonedToIso(local, zone) {
  if (!local) return null
  const [day, time = '00:00'] = local.split('T')
  const [year, month, date] = day.split('-').map(Number)
  const [hour, minute] = time.split(':').map(Number)
  const naive = Date.UTC(year, month - 1, date, hour, minute)
  let guess = naive - zoneOffset(new Date(naive), zone) * 60000
  guess = naive - zoneOffset(new Date(guess), zone) * 60000
  return new Date(guess).toISOString()
}

/** Періодичне оновлення даних із сервера; частіше, поки active(data) істинне. */
export function usePolling(load, key, active = () => false) {
  const [state, setState] = useState({ key: null, data: null, error: '' })
  const activeRef = useRef(active)
  useEffect(() => { activeRef.current = active })
  const refresh = useCallback(async () => {
    if (key === null || key === undefined) return null
    try { const data = await load(); setState({ key, data, error: '' }); return data }
    catch (error) { setState(previous => ({ ...previous, key, error: error.message })); return null }
  }, [load, key])
  useEffect(() => {
    if (key === null || key === undefined) return undefined
    const run = { stopped: false, timer: null }
    const tick = async () => {
      const data = await refresh()
      if (!run.stopped) run.timer = setTimeout(tick, activeRef.current(data) ? 1500 : 8000)
    }
    tick()
    return () => { run.stopped = true; clearTimeout(run.timer) }
  }, [key, refresh])
  return state.key === key ? { ...state, refresh } : { key, data: null, error: '', refresh }
}

/** Завантажити файл, який віддає сервер (з перевіркою відповіді). */
export async function downloadFile(url, filename) {
  const response = await actionFetch(url)
  if (!response.ok) {
    const data = await response.json().catch(() => null)
    throw new Error(typeof data?.detail === 'string' ? data.detail : `Помилка запиту (HTTP ${response.status})`)
  }
  const href = URL.createObjectURL(await response.blob())
  const link = document.createElement('a')
  link.href = href
  link.download = filename
  document.body.appendChild(link)
  link.click()
  link.remove()
  setTimeout(() => URL.revokeObjectURL(href), 1000)
}
