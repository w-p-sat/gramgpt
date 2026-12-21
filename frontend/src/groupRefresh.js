import { useRef, useState } from 'react'
import { root } from './mailingData'
import { uiError } from './uk'

const pause = milliseconds => new Promise(resolve => setTimeout(resolve, milliseconds))
export const refreshable = account => account.status === 'connected' && account.enabled !== false

/**
 * Оновлення груп усіх підключених акаунтів по черзі: лише читання діалогів, без кампанії.
 * Помилка одного акаунта не зупиняє інших; FloodWait та обмеження акаунта обробляє сервер без повторів.
 */
export function useGroupRefresh({ accounts, request, onChange }) {
  const [state, setState] = useState(null)
  const stop = useRef(false)
  async function run() {
    const targets = accounts.filter(refreshable)
    if (!targets.length || state?.running) return
    if (!window.confirm(`Оновити списки груп підключених акаунтів (${targets.length})?\n\nАкаунти лише читають свої діалоги в Telegram: без вступу в групи й без повідомлень. Вибрані групи кампанії не зміняться.`)) return
    stop.current = false
    const results = {}
    setState({ running: true, total: targets.length, done: 0, current: targets[0].id, results })
    for (const [index, account] of targets.entries()) {
      if (stop.current) break
      setState(current => ({ ...current, current: account.id }))
      try {
        results[account.id] = await request(`${root}/accounts/${account.id}/groups/sync`, { method: 'POST' })
      } catch (error) {
        results[account.id] = { synced: false, error: uiError(error.message) }
      }
      setState(current => ({ ...current, done: index + 1, results: { ...results } }))
      onChange()
      // Невелика пауза між акаунтами, щоб не створювати сплеску запитів до Telegram.
      if (index + 1 < targets.length && !stop.current) await pause(1000)
    }
    setState(current => ({ ...current, running: false, current: null, stopped: stop.current }))
  }
  return { state, run, stop: () => { stop.current = true } }
}
