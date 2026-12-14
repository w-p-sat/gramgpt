export const technicalLabels = {
  available: 'Сесія активна', unknown: 'Статус невідомий', unauthorized: 'Помилка авторизації',
  session_invalid: 'Сесія недійсна', unavailable: 'Недоступний', network_error: 'Помилка мережі',
  spam_block: 'Спам-блок', banned: 'Акаунт заблоковано',
}
export const workLabels = { running: 'У роботі', pending: 'У черзі', idle: 'Без завдань' }
export const connectionLabel = account => account.status === 'connected' ? 'Підключений' : 'Не підключений'
export const technicalState = account => account.technical ?? account.availability?.state ?? 'unknown'
export const canSelectNow = account => account.ready ?? (
  account.enabled && account.status === 'connected' && ['available', 'unknown'].includes(technicalState(account))
)
export const matchAccount = (account, query) => {
  const term = query.trim().replace(/^@/, '').toLocaleLowerCase('uk')
  return [account.name, account.phone, account.id, account.username]
    .some(value => String(value ?? '').toLocaleLowerCase('uk').includes(term))
}

