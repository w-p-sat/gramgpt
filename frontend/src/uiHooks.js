import { useCallback, useEffect, useRef, useState } from 'react'
import { failedMessage, isFailedAction } from './buttonActions'

/** Попереджає браузером перед закриттям або перезавантаженням сторінки з незбереженими змінами. */
export function useUnsavedWarning(active) {
  useEffect(() => {
    if (!active) return
    const warn = event => { event.preventDefault(); event.returnValue = '' }
    window.addEventListener('beforeunload', warn)
    return () => window.removeEventListener('beforeunload', warn)
  }, [active])
}

const draftPrefix = 'gramgpt.draft.'

export function readDraft(key) {
  try {
    const stored = JSON.parse(localStorage.getItem(draftPrefix + key) ?? 'null')
    return stored && typeof stored === 'object' && 'value' in stored ? stored : null
  } catch {
    return null
  }
}

function strip(value, omit) {
  if (!omit.length || !value || typeof value !== 'object') return value
  return Object.fromEntries(Object.entries(value).filter(([name]) => !omit.includes(name)))
}

/**
 * useState із локальною чернеткою: значення автоматично зберігається в браузері й відновлюється
 * після перезавантаження. Поля з omit (паролі, коди, ключі) ніколи не записуються.
 * Повертає [value, setValue, draft], де draft = { state, savedAt, restored, clear(next) }.
 */
export function useDraftState(key, initial, { omit = [], delay = 500 } = {}) {
  const omitRef = useRef(omit)
  const [start] = useState(() => {
    const stored = key ? readDraft(key) : null
    const base = typeof initial === 'function' ? initial() : initial
    if (!stored) return { value: base, restored: false, savedAt: null }
    const value = base && typeof base === 'object' && !Array.isArray(base) ? { ...base, ...stored.value } : stored.value
    return { value, restored: true, savedAt: stored.savedAt }
  })
  const [value, setValue] = useState(start.value)
  const [meta, setMeta] = useState({ state: start.restored ? 'restored' : null, savedAt: start.savedAt })
  const baseline = useRef(start.restored ? null : JSON.stringify(start.value))

  useEffect(() => {
    if (!key) return
    const serialized = JSON.stringify(value)
    if (serialized === baseline.current) return
    const timer = setTimeout(() => {
      const savedAt = new Date().toISOString()
      try {
        localStorage.setItem(draftPrefix + key, JSON.stringify({ value: strip(value, omitRef.current), savedAt }))
        setMeta({ state: 'draft', savedAt })
      } catch {
        setMeta({ state: 'error', savedAt: null, error: 'браузер не дозволив зберегти чернетку' })
      }
    }, delay)
    return () => clearTimeout(timer)
  }, [key, value, delay])

  const clear = useCallback(next => {
    if (key) localStorage.removeItem(draftPrefix + key)
    if (next !== undefined) {
      baseline.current = JSON.stringify(next)
      setValue(next)
    } else {
      baseline.current = JSON.stringify(value)
    }
    setMeta({ state: null, savedAt: null })
  }, [key, value])

  return [value, setValue, { ...meta, restored: start.restored, clear, dirty: meta.state === 'draft' || meta.state === 'restored' }]
}

/**
 * Локальна чернетка для форми, стан якої розкладено на окремі useState: snapshot — об’єкт усіх полів.
 * Початкові значення беруться з readDraft(key)?.value; індикатор показує час останнього запису.
 */
export function useDraftSnapshot(key, snapshot, { delay = 700 } = {}) {
  const [initial] = useState(() => readDraft(key))
  const [meta, setMeta] = useState(initial ? { state: 'restored', savedAt: initial.savedAt } : { state: null, savedAt: null })
  // Без відновленої чернетки перший знімок форми вважається вихідним і не записується.
  const baseline = useRef(initial ? null : undefined)
  const [generation, setGeneration] = useState(0)
  const serialized = JSON.stringify(snapshot)
  useEffect(() => {
    if (baseline.current === undefined) {
      baseline.current = serialized
      return
    }
    if (serialized === baseline.current) return
    const timer = setTimeout(() => {
      const savedAt = new Date().toISOString()
      try {
        localStorage.setItem(draftPrefix + key, JSON.stringify({ value: JSON.parse(serialized), savedAt }))
        setMeta({ state: 'draft', savedAt })
      } catch {
        setMeta({ state: 'error', savedAt: null, error: 'браузер не дозволив зберегти чернетку' })
      }
    }, delay)
    return () => clearTimeout(timer)
  }, [key, serialized, delay, generation])
  // Після збереження або вибору іншого запису поточний стан форми (після оновлення) стає вихідним.
  const clear = useCallback(() => {
    localStorage.removeItem(draftPrefix + key)
    baseline.current = undefined
    setMeta({ state: null, savedAt: null })
    setGeneration(value => value + 1)
  }, [key])
  return { ...meta, clear }
}

/**
 * Автозбереження на сервер для налаштувань без побічних дій: після паузи викликає save(value).
 * blocked — пояснення, чому зміну потрібно підтвердити кнопкою (наприклад, увімкнення автоматизації).
 */
export function useAutosave(value, save, { enabled = true, delay = 1200, blocked = '' } = {}) {
  const [status, setStatus] = useState({ state: null, savedAt: null, error: '' })
  const saveRef = useRef(save)
  const last = useRef(null)
  const sequence = useRef(0)
  useEffect(() => { saveRef.current = save })

  const serialized = enabled ? JSON.stringify(value) : null
  useEffect(() => {
    if (serialized === null) return
    if (last.current === null) {
      last.current = serialized
      return
    }
    if (serialized === last.current) {
      const timer = setTimeout(() => setStatus(current => current.state === 'manual' ? { state: null, savedAt: null, error: '' } : current), 0)
      return () => clearTimeout(timer)
    }
    if (blocked || !saveRef.current) {
      const timer = setTimeout(() => setStatus({ state: 'manual', savedAt: null, error: blocked || 'збережіть зміни кнопкою.' }), 0)
      return () => clearTimeout(timer)
    }
    const timer = setTimeout(async () => {
      const id = ++sequence.current
      setStatus(current => ({ ...current, state: 'saving', error: '' }))
      try {
        const result = await saveRef.current(JSON.parse(serialized))
        if (isFailedAction(result)) throw new Error(failedMessage(result) || 'Не вдалося зберегти зміни.')
        if (id !== sequence.current) return
        last.current = serialized
        setStatus({ state: 'saved', savedAt: new Date().toISOString(), error: '' })
      } catch (error) {
        if (id === sequence.current) setStatus({ state: 'error', savedAt: null, error: error?.message ?? String(error) })
      }
    }, delay)
    return () => clearTimeout(timer)
  }, [serialized, blocked, delay])

  const markSaved = useCallback(next => {
    last.current = JSON.stringify(next)
    setStatus({ state: 'saved', savedAt: new Date().toISOString(), error: '' })
  }, [])
  const reset = useCallback(next => {
    last.current = next === undefined ? null : JSON.stringify(next)
    setStatus({ state: null, savedAt: null, error: '' })
  }, [])
  return { ...status, markSaved, reset, dirty: status.state === 'manual' || status.state === 'error' || status.state === 'saving' }
}
