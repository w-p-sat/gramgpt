import { useSyncExternalStore } from 'react'

// Єдина система сповіщень GramGPT: спливні повідомлення та історія, яку можна переглянути після їх зникнення.
const storageKey = 'gramgpt_notifications'
const limit = 100
// Однакове повідомлення протягом цього часу не дублюється, а збільшує лічильник повторів.
const repeatWindow = 10_000
export const notificationTypes = {
  success: { label: 'Успіх', icon: '✓', duration: 4000 },
  info: { label: 'Інформація', icon: 'i', duration: 5000 },
  warning: { label: 'Попередження', icon: '!', duration: 8000 },
  error: { label: 'Помилка', icon: '×', duration: 10000 },
}

const listeners = new Set()
// Дії спливних повідомлень (наприклад, «Скасувати») живуть лише в пам’яті сторінки й не потрапляють в історію.
const actions = new Map()
let state = { history: load(), toasts: [], unread: 0 }
state.unread = state.history.filter(item => !item.read).length

function load() {
  try {
    const items = JSON.parse(localStorage.getItem(storageKey) ?? '[]')
    return Array.isArray(items) ? items.filter(item => item && notificationTypes[item.type]).slice(0, limit) : []
  } catch {
    return []
  }
}

function persist() {
  try { localStorage.setItem(storageKey, JSON.stringify(state.history.map(({ duration: _duration, ...item }) => item))) } catch { /* Історія лише для зручності. */ }
}

function emit(next) {
  state = { ...next, unread: next.history.filter(item => !item.read).length }
  persist()
  listeners.forEach(listener => listener(state))
}

export function subscribeNotifications(listener) {
  listeners.add(listener)
  return () => listeners.delete(listener)
}

export const notificationState = () => state

/**
 * Додає сповіщення. type: success | info | warning | error.
 * title — операція або місце, message — що сталося та як виправити. toast: false — лише історія.
 * action: { label, run } — кнопка у спливному повідомленні; duration перевизначає час показу.
 */
export function notify({ type = 'info', title = '', message = '', toast = true, action = null, duration = null }) {
  if (!notificationTypes[type] || !(title || message)) return
  if (action) {
    const entry = { id: `${Date.now()}-${Math.random().toString(36).slice(2, 8)}`, type, title, message, at: Date.now(),
      count: 1, read: false, duration }
    actions.set(entry.id, action)
    emit({ history: [entry, ...state.history].slice(0, limit), toasts: [entry, ...state.toasts].slice(0, 4) })
    return entry.id
  }
  const now = Date.now()
  const same = state.history.find(item => item.type === type && item.title === title && item.message === message &&
    now - item.at < repeatWindow)
  if (same) {
    const updated = { ...same, at: now, count: (same.count ?? 1) + 1, read: false }
    emit({
      history: [updated, ...state.history.filter(item => item.id !== same.id)],
      toasts: toast ? [updated, ...state.toasts.filter(item => item.id !== same.id)].slice(0, 4) : state.toasts,
    })
    return
  }
  const entry = { id: `${now}-${Math.random().toString(36).slice(2, 8)}`, type, title, message, at: now, count: 1, read: false }
  emit({ history: [entry, ...state.history].slice(0, limit), toasts: toast ? [entry, ...state.toasts].slice(0, 4) : state.toasts })
}

export const toastAction = id => actions.get(id) ?? null

export function dismissToast(id) {
  actions.delete(id)
  emit({ ...state, toasts: state.toasts.filter(item => item.id !== id) })
}

export function markNotificationsRead() {
  emit({ ...state, history: state.history.map(item => item.read ? item : { ...item, read: true }) })
}

export function clearNotifications() {
  emit({ history: [], toasts: [] })
}

export function useNotifications() {
  return useSyncExternalStore(subscribeNotifications, notificationState)
}
