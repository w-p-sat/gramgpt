import { useStoredState } from './accountStatus'

// Межі періодів статистики: доба починається опівночі за Києвом незалежно від часового поясу комп’ютера.
const day = new Intl.DateTimeFormat('en-CA', { timeZone: 'Europe/Kyiv', year: 'numeric', month: '2-digit', day: '2-digit' })
const hour = new Intl.DateTimeFormat('en-GB', { timeZone: 'Europe/Kyiv', hour: '2-digit', hourCycle: 'h23' })

export const periods = [['today', 'Сьогодні'], ['yesterday', 'Вчора'], ['week', 'Останні 7 днів'], ['month', 'Останні 30 днів'],
  ['all', 'За весь час'], ['custom', 'Власний період']]

const shift = (value, days) => new Date(Date.parse(value + 'T00:00:00Z') + days * 86_400_000).toISOString().slice(0, 10)

function midnight(value) {
  for (const offset of [2, 3]) {
    const moment = new Date(Date.parse(value + 'T00:00:00Z') - offset * 3_600_000)
    if (day.format(moment) === value && Number(hour.format(moment)) === 0) return moment.toISOString()
  }
  return ''
}

/** Період → `date_from` включно й `date_until` виключно; порожнє значення не обмежує. */
export function periodBounds({ period, from, until }, now = new Date()) {
  const today = day.format(now)
  const [first, last] = {
    today: [today, today], yesterday: [shift(today, -1), shift(today, -1)], week: [shift(today, -6), today],
    month: [shift(today, -29), today], custom: [from, until],
  }[period] ?? ['', '']
  return { date_from: first ? midnight(first) : '', date_until: last ? midnight(shift(last, 1)) : '' }
}

export const emptyFilters = { period: 'all', from: '', until: '', profile_id: '', account_id: '', chat_id: '', material_id: '' }

/** Спільні фільтри вкладки: значення й готові параметри запитів для всіх показників, графіків і таблиць. */
export function useStatsFilters() {
  const [stored, setValues] = useStoredState('mailingStats.filters', emptyFilters)
  const values = { ...emptyFilters, ...stored }
  const { period, from, until, ...scope } = values
  return { values, setValues, scope: { ...scope, ...periodBounds({ period, from, until }) } }
}
