import { uiError } from './uk'

let currentAction
const failure = Symbol('button action failure')
export const cancelledAction = Symbol('cancelled button action')

export function failedAction(error) {
  return { [failure]: uiError(error?.message ?? error) }
}

export function isFailedAction(result) {
  return Boolean(result?.[failure])
}

export function failedMessage(result) {
  return result?.[failure] ?? ''
}

export function invokeAction(handler, event) {
  const action = { requests: [], error: null }
  const previous = currentAction
  currentAction = action
  try {
    const result = handler(event)
    if (!action.requests.length && typeof result?.then !== 'function' && !result?.[failure]) return null
    return Promise.resolve(result)
      .then(value => {
        if (value?.[failure]) action.error = value[failure]
        return value
      }, error => {
        action.error = failedAction(error)[failure]
      })
      .then(async value => {
        await Promise.all(action.requests)
        return action.error ?? (value === cancelledAction ? cancelledAction : null)
      })
  } catch (error) {
    return Promise.resolve(failedAction(error)[failure])
  } finally {
    currentAction = previous
  }
}

let keepalive = false
// Під час закриття сторінки запити мають пережити її вивантаження (відкладені видалення).
export function setRequestKeepalive(value) {
  keepalive = value
}

export function actionFetch(...args) {
  const action = currentAction
  if (keepalive) args = [args[0], { ...(args[1] ?? {}), keepalive: true }]
  const response = fetch(...args)
  if (action) {
    action.requests.push(response.then(async result => {
      if (result.ok) return
      const body = await result.clone().json().catch(() => null)
      action.error ??= uiError(body?.detail?.message ?? body?.detail ?? body?.message ?? body?.error,
                               `Помилка запиту (HTTP ${result.status}).`)
    }, error => {
      action.error ??= failedAction(error)[failure]
    }))
  }
  return response
}

export const clientHeader = 'X-GramGPT-Client'

// Позначає запити інтерфейсу, щоб сервер відхиляв випадкові повторні створення записів
// (подвійне натискання, Enter разом із кнопкою, повтор після збою мережі).
export function installClientHeader(target = globalThis) {
  const original = target.fetch
  if (!original || original.gramgptClient) return
  const wrapped = (input, init = {}) => {
    const method = (init.method ?? (input instanceof Request ? input.method : 'GET')).toUpperCase()
    const url = typeof input === 'string' ? input : input?.url ?? String(input)
    if (method !== 'POST' || !url.includes('/api/') || input instanceof Request) return original(input, init)
    const headers = new Headers(init.headers)
    if (!headers.has(clientHeader)) headers.set(clientHeader, 'web')
    return original(input, { ...init, headers })
  }
  wrapped.gramgptClient = true
  target.fetch = wrapped
}
