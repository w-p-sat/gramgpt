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

export function actionFetch(...args) {
  const action = currentAction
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
