import { CalendarClock } from 'lucide-react'
import { Field, Hours } from './MailingControls'
import { Block } from './MailingLayout'
import { Duration } from './MailingPace'
import { input } from './mailingData'
import { intervalSeconds, shortDays } from './mailingPaceUtils'

const workdays = [0, 1, 2, 3, 4]
const browserZone = Intl.DateTimeFormat().resolvedOptions().timeZone
const zones = [...new Set(['Europe/Kyiv', 'Europe/Warsaw', 'Europe/Berlin', 'UTC',
  ...(Intl.supportedValuesOf?.('timeZone') ?? []).filter(zone => zone !== 'Europe/Kiev')])]
const makeWindows = (days, start, end) => [...days].sort().map(weekday => ({ weekday, start, end }))

/** Один проміжок, спільний для всіх вибраних днів, або null, якщо графік складніший. */
function simple(hours) {
  const windows = hours.windows
  if (!windows.length) return { days: [], start: '09:00', end: '18:00' }
  const { start, end } = windows[0]
  const days = windows.map(item => item.weekday)
  return windows.every(item => item.start === start && item.end === end) && new Set(days).size === days.length ? { days, start, end } : null
}

function WorkHours({ value, onChange }) {
  const plan = value && simple(value)
  const set = changes => {
    const next = { ...plan, ...changes }
    onChange({ ...value, windows: makeWindows(next.days, next.start, next.end) })
  }
  return <>
    <fieldset className="mailing-question">
      <legend>У які години працювати?</legend>
      <div className="mailing-segments" role="group" aria-label="Робочі години кампанії">
        <button type="button" aria-pressed={!value} onClick={() => onChange(null)}>Без обмежень</button>
        <button type="button" aria-pressed={Boolean(value)} onClick={() => value || onChange({
          timezone: zones.includes(browserZone) ? browserZone : 'Europe/Kyiv', windows: makeWindows(workdays, '09:00', '18:00') })}>За графіком</button>
      </div>
      {plan && <div className="mailing-time-range">
        <input type="time" className={input} aria-label="Початок роботи" value={plan.start} disabled={!plan.days.length}
          onChange={event => event.target.value && set({ start: event.target.value })} />
        <span aria-hidden="true">—</span>
        <input type="time" className={input} aria-label="Кінець роботи" value={plan.end} disabled={!plan.days.length}
          onChange={event => event.target.value && set({ end: event.target.value })} />
      </div>}
      {plan && plan.start === plan.end && <p className="mailing-reason">Початок і кінець мають відрізнятися.</p>}
    </fieldset>
    {value && <fieldset className="mailing-question">
      <legend>У які дні працювати?</legend>
      {plan ? <div className="mailing-days" role="group" aria-label="Робочі дні">
        {shortDays.map((day, weekday) => <button key={day} type="button" aria-pressed={plan.days.includes(weekday)}
          onClick={() => set({ days: plan.days.includes(weekday) ? plan.days.filter(item => item !== weekday) : [...plan.days, weekday] })}>{day}</button>)}
      </div> : <p className="mailing-state">Для днів задано різні години — змініть їх у додаткових налаштуваннях.</p>}
      {plan && !plan.days.length && <p className="mailing-reason">Виберіть хоча б один день: порожній графік блокує публікації.</p>}
    </fieldset>}
    {value && <Field label="Часовий пояс"><select className={input} value={value.timezone} onChange={event => onChange({ ...value, timezone: event.target.value })}>
      {!zones.includes(value.timezone) && <option value={value.timezone}>{value.timezone}</option>}
      {zones.map(zone => <option key={zone} value={zone}>{zone}</option>)}
    </select></Field>}
  </>
}

/** Кілька проміжків або різні години для окремих днів; звичайний графік задається в блоці «Коли надсилати». */
export function DetailedHours({ value, onChange }) {
  return value ? <Hours title="Різні години для окремих днів" windowsOnly value={value} onChange={onChange} />
    : <p className="mailing-state">Різні години для окремих днів: спершу виберіть «За графіком» у блоці «Коли надсилати».</p>
}

export default function MailingSchedule({ form, edit }) {
  return <Block id="mailing-schedule" title="Коли надсилати" Icon={CalendarClock}>
    <div className="mailing-schedule-grid">
      <Field label="Коли почати розсилку?"><input className={input} type="datetime-local" title={`Час вашого комп’ютера: ${browserZone}`}
        value={form.scheduled_at} onChange={event => edit('scheduled_at', event.target.value)} /></Field>
      <Field label="Скільки груп може обробити один акаунт?"><input className={input} type="number" min="1" max="100" required
        value={form.max_groups_per_account ?? ''} onChange={event => edit('max_groups_per_account', event.target.value)} /></Field>
      <Field label="Скільки повідомлень може надіслати акаунт за день?"><input className={input} type="number" min="1" max="100" required
        value={form.daily_posts_per_account ?? ''} onChange={event => edit('daily_posts_per_account', event.target.value)} /></Field>
      <Duration label="Скільки чекати між повідомленнями одного акаунта?" value={intervalSeconds(form, 'account_min_interval')}
        onChange={value => edit('account_min_interval_seconds', value)} />
      <WorkHours value={form.hours} onChange={value => edit('hours', value)} />
    </div>
  </Block>
}
