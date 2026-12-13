import { failedMessage, isFailedAction, setRequestKeepalive as keepRequestsAlive } from './buttonActions'
import { notify } from './notifications'

export const undoDelay = 7000
const pending = new Map()

/**
 * Видалення з можливістю скасування. apply() одразу прибирає запис з інтерфейсу, commit() виконує
 * запит до сервера лише після undoDelay. «Скасувати» в сповіщенні повертає запис через restore().
 * Якщо закрити сторінку до завершення відліку, видалення виконується одразу запитом keepalive.
 */
export function undoableDelete({ title, message = '', apply, restore, commit, done }) {
  apply?.()
  const id = Symbol(title)
  let settled = false
  const finish = async () => {
    if (settled) return
    settled = true
    pending.delete(id)
    try {
      const result = await commit()
      if (isFailedAction(result)) throw new Error(failedMessage(result))
      done?.(result)
    } catch (error) {
      restore?.()
      notify({ type: 'error', title: `${title}: не виконано`, message: `${error?.message || 'Сервер не підтвердив видалення.'} Запис повернуто.` })
    }
  }
  const timer = setTimeout(finish, undoDelay)
  pending.set(id, finish)
  notify({
    type: 'info', title, duration: undoDelay,
    message: `${message ? message + ' ' : ''}Скасувати можна протягом ${undoDelay / 1000} с.`,
    action: {
      label: 'Скасувати',
      run: () => {
        if (settled) return
        settled = true
        clearTimeout(timer)
        pending.delete(id)
        restore?.()
        notify({ type: 'success', title: 'Видалення скасовано', message: title })
      },
    },
  })
}

export const pendingDeletions = () => pending.size

if (typeof window !== 'undefined') {
  window.addEventListener('pagehide', () => {
    if (!pending.size) return
    keepRequestsAlive(true)
    try {
      for (const finish of [...pending.values()]) finish()
    } finally {
      keepRequestsAlive(false)
    }
  })
}
