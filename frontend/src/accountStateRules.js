import { statusText } from './accountStatus'
import { json, topicStates } from './mailingData'

export const mediaLabels = { photo: 'фото', video: 'відео', document: 'файли', sticker: 'стікери' }
export const approvalReasons = {
  pending: 'групу не погоджено', source_excluded: 'група в чорному списку', source_rejected: 'групу відхилено',
  ads_forbidden: 'правила забороняють рекламу', not_group: 'це не група', unknown_group: 'групи немає в каталозі',
}

/** Причини, з яких група зараз не отримає публікацію цього акаунта. Остаточно умови перевіряє сервер. */
export function reasonsFor(group, rights) {
  const reasons = []
  if (!rights) reasons.push('жоден вибраний акаунт не є учасником')
  else if (!rights.includes('read')) reasons.push('акаунт не має права читання')
  else if (!rights.includes('text')) reasons.push('акаунт не може писати в групі')
  if (group.approval !== 'approved') reasons.push(approvalReasons[group.approval] ?? 'групу не погоджено')
  else if (group.topic && group.topic.state !== 'confirmed') {
    reasons.push(group.topic.state === 'ready' ? 'підтвердьте гілку форуму' : topicStates[group.topic.state] ?? 'гілку форуму не підтверджено')
  }
  return reasons
}

/** Запит груп одного чи кількох акаунтів: читання збереженого каталогу через POST. */
export const groupsQuery = (request, body) => (path, options) => request(path, { ...options, ...json('POST', body) })

// Стан акаунта для карток: кожен акаунт належить рівно до однієї групи. «Підключені» рахується окремо.
export const accountKinds = {
  clear: 'Без обмежень', limited: 'Тимчасово обмежені', spam: 'SpamBlock', unavailable: 'Недоступні', unknown: 'Стан невідомий',
}
const tones = { clear: 'clear', limited: 'wait', spam: 'error', unavailable: 'error', unknown: 'unknown' }

/** Групування готового серверного статусу. Обмеження в окремих групах не є обмеженням самого акаунта. */
export function accountKind(status) {
  const code = status?.status === 'group_restricted' ? status.antispam?.state : status?.status
  if (code === 'clear') return 'clear'
  if (code === 'flood_wait') return 'limited'
  if (code === 'spam_block' || code === 'spam_block_until') return 'spam'
  if (['banned', 'unauthorized', 'not_connected'].includes(code)) return 'unavailable'
  return 'unknown'
}
export const accountTone = status => tones[accountKind(status)]

export function limitText(status) {
  const kind = accountKind(status)
  if (kind === 'clear') return accountKinds.clear
  if (kind === 'unknown') return status?.antispam?.state === 'check_failed' ? 'Не вдалося перевірити' : 'Не перевірено'
  // Дата завершення показується окремо.
  return status.status === 'flood_wait' ? 'FloodWait' : kind === 'spam' ? 'SpamBlock' : statusText(status)
}

/** Час, який назвав Telegram; внутрішні паузи GramGPT сюди не потрапляють. */
export const limitUntil = status => status?.status === 'flood_wait' ? status.flood_until : status?.antispam?.until ?? null

/** Останній фактичний контакт із Telegram щодо стану акаунта. */
export function stateUpdatedAt(status) {
  return [status?.antispam?.checked_at, status?.antispam?.attempt_at, status?.availability_checked_at]
    .filter(Boolean).reduce((latest, value) => !latest || new Date(value) > new Date(latest) ? value : latest, null)
}
