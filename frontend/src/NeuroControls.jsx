import ActionButton, { ActionForm } from './ActionButton'
import { failedAction } from './buttonActions'
import { useEffect, useState } from 'react'
import AccountPicker from './AccountPicker'

const input = 'rounded-lg border border-white/10 bg-[#111827] px-2 py-1 text-sm text-white'
const button = 'rounded-lg border border-white/15 px-3 py-2 text-sm text-white disabled:opacity-40'
const days = ['Понеділок', 'Вівторок', 'Середа', 'Четвер', 'П’ятниця', 'Субота', 'Неділя']
const roles = [['monitoring', 'Моніторинг'], ['recruiting', 'Рекрутинг']]
const json = (method, value) => ({
  method, headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(value),
})

function HoursForm({ path, initial, request, onSave }) {
  const [schedule, setSchedule] = useState(initial ?? {
    timezone: Intl.DateTimeFormat().resolvedOptions().timeZone || 'UTC', windows: [],
  })
  const [busy, setBusy] = useState(false)
  const [message, setMessage] = useState('')
  async function save(clear = false) {
    setBusy(true)
    try {
      await request(path, clear ? { method: 'DELETE' } : json('PUT', schedule))
      if (clear) setSchedule(current => ({ ...current, windows: [] }))
      setMessage(clear ? 'Перевизначення скинуто.' : 'Графік збережено.')
      onSave()
    } catch {
      const message = 'Не вдалося зберегти графік. Перевірте часовий пояс і проміжки.'
      setMessage(message)
      return failedAction(message)
    } finally {
      setBusy(false)
    }
  }
  function edit(index, field, value) {
    setSchedule(current => ({ ...current, windows: current.windows.map(
      (window, i) => i === index ? { ...window, [field]: value } : window,
    ) }))
  }
  return <ActionForm className="space-y-2" onSubmit={event => { event.preventDefault(); return save() }}>
    <label className="flex flex-wrap gap-2 text-sm">Часовий пояс IANA
      <input className={input} required maxLength={64} value={schedule.timezone}
        onChange={event => setSchedule({ ...schedule, timezone: event.target.value })} />
    </label>
    {schedule.windows.length === 0 && <p className="text-xs text-gray-400">
      Збережений графік без проміжків блокує запуск. Скидання повертає графік за замовчуванням.
    </p>}
    {schedule.windows.map((window, index) => <div key={index} className="flex flex-wrap gap-2">
      <select aria-label="День тижня" className={input} value={window.weekday}
        onChange={event => edit(index, 'weekday', Number(event.target.value))}>
        {days.map((day, number) => <option key={day} value={number}>{day}</option>)}
      </select>
      <input aria-label="Початок" type="time" required className={input} value={window.start}
        onChange={event => edit(index, 'start', event.target.value)} />
      <input aria-label="Кінець" type="time" required className={input} value={window.end}
        onChange={event => edit(index, 'end', event.target.value)} />
      <ActionButton type="button" className={button} onClick={() => setSchedule(current => ({
        ...current, windows: current.windows.filter((_, i) => i !== index),
      }))}>Видалити проміжок</ActionButton>
    </div>)}
    <div className="flex flex-wrap gap-2">
      <ActionButton type="button" className={button} disabled={busy || schedule.windows.length >= 28}
        onClick={() => setSchedule(current => ({
          ...current, windows: [...current.windows, { weekday: 0, start: '09:00', end: '17:00' }],
        }))}>Додати проміжок</ActionButton>
      <ActionButton type="submit" className={button} disabled={busy}>Зберегти графік</ActionButton>
      <ActionButton type="button" className={button} disabled={busy} onClick={() => save(true)}>Скинути графік</ActionButton>
    </div>
    {message && <p role="status" className="text-sm">{message}</p>}
  </ActionForm>
}

export function HoursLoader({ path, request, onSave }) {
  const [result, setResult] = useState(null)
  useEffect(() => {
    const controller = new AbortController()
    request(path, { signal: controller.signal }).then(value => {
      if (!controller.signal.aborted) setResult({ value })
    }).catch(() => {
      if (!controller.signal.aborted) setResult({ failed: true })
    })
    return () => controller.abort()
  }, [path, request])
  if (!result) return <p role="status">Завантаження графіка…</p>
  if (result.failed) return <p role="alert">Не вдалося завантажити графік.</p>
  return <HoursForm path={path} initial={result.value} request={request} onSave={onSave} />
}

function QueueLimits({ settings, request }) {
  const [values, setValues] = useState(settings)
  const [message, setMessage] = useState('')
  const [busy, setBusy] = useState(false)
  const fields = [['task_concurrency', 'Паралельність', 1, 8], ['task_queue_limit', 'Місткість черги', 1, 1000],
    ['task_max_retries', 'Повторні спроби', 0, 5]]
  async function save(event) {
    event.preventDefault()
    setBusy(true)
    try {
      const payload = Object.fromEntries(fields.map(([key]) => [key, Number(values[key])]))
      payload.task_priorities = Object.fromEntries(
        Object.entries(values.task_priorities).map(([key, value]) => [key, Number(value)]),
      )
      await request('coordinator/settings', json('PUT', payload))
      setMessage('Налаштування черги збережено.')
    } catch {
      const message = 'Не вдалося зберегти налаштування.'
      setMessage(message)
      return failedAction(message)
    } finally {
      setBusy(false)
    }
  }
  const priorities = [['monitoring', 'Моніторинг'], ['ai_analysis', 'AI-аналіз'], ['sync', 'Синхронізація'],
    ['publication', 'Публікації']]
  return <ActionForm className="space-y-3" onSubmit={save}>
    <div className="flex flex-wrap gap-3">{fields.map(([key, label, min, max]) =>
      <label key={key} className="grid gap-1 text-sm">{label}
        <input type="number" required min={min} max={max} className={input} value={values[key]}
          onChange={event => setValues({ ...values, [key]: event.target.value })} />
      </label>)}</div>
    <fieldset className="flex flex-wrap gap-3">
      <legend className="text-sm">Пріоритети завдань</legend>
      {priorities.map(([key, label]) => <label key={key} className="grid gap-1 text-sm">{label}
        <input type="number" required min={-100} max={100} className={input} value={values.task_priorities[key] ?? 0}
          onChange={event => setValues({ ...values, task_priorities: {
            ...values.task_priorities, [key]: event.target.value,
          } })} />
      </label>)}
    </fieldset>
    <ActionButton type="submit" className={button} disabled={busy}>Зберегти параметри черги</ActionButton>
    {message && <p role="status">{message}</p>}
  </ActionForm>
}

function ScheduleForm({ chats, accounts, request, onSave }) {
  const [kind, setKind] = useState('monitoring')
  const [target, setTarget] = useState('')
  const [start, setStart] = useState('')
  const [minutes, setMinutes] = useState('')
  const [enabled, setEnabled] = useState(false)
  const [busy, setBusy] = useState(false)
  const [message, setMessage] = useState('')
  const [picker, setPicker] = useState(false)
  const [plannedAccount, setPlannedAccount] = useState(null)
  const isSync = kind === 'sync'
  const options = chats
    .filter(chat => ['group', 'supergroup', 'channel'].includes(chat.chat_type) && chat.permissions[kind])
    .map(chat => [chat.telegram_chat_id, chat.title])
  async function save(event) {
    event.preventDefault()
    setBusy(true)
    try {
      const path = isSync ? `accounts/${target}/sync-schedule` : 'coordinator/schedules'
      const payload = isSync ? { enabled, interval_minutes: Number(minutes) } : {
        task_type: kind, chat_id: Number(target), account_id: plannedAccount,
        run_at: new Date(start).toISOString(), enabled,
        interval_seconds: minutes ? Number(minutes) * 60 : null,
      }
      await request(path, json(isSync ? 'PUT' : 'POST', payload))
      setMessage('Розклад збережено.')
      onSave()
    } catch {
      const message = 'Не вдалося зберегти розклад.'
      setMessage(message)
      return failedAction(message)
    } finally {
      setBusy(false)
    }
  }
  return <ActionForm className="flex flex-wrap items-end gap-3" onSubmit={save}>
    <label className="grid gap-1 text-sm">Операція
      <select className={input} value={kind} onChange={event => { setKind(event.target.value); setTarget('') }}>
        <option value="monitoring">Моніторинг</option><option value="ai_analysis">AI-аналіз</option>
        <option value="sync">Синхронізація акаунта</option>
      </select>
    </label>
    {isSync ? <div>
      <ActionButton type="button" className={button} onClick={() => setPicker(true)}>Вибрати акаунт синхронізації</ActionButton>
      {target && <span> · {accounts.find(account => account.id === Number(target))?.name}</span>}
    </div> : <label className="grid gap-1 text-sm">Дозволене джерело розкладу
      <select className={input} required value={target} onChange={event => setTarget(event.target.value)}>
        <option value="">Виберіть…</option>
        {options.map(([id, title]) => <option key={id} value={id}>{title}</option>)}
      </select>
    </label>}
    {!isSync && <ActionButton type="button" className={button} onClick={() => setPicker(true)}>
      {accounts.find(account => account.id === plannedAccount)?.name ?? 'Вибрати акаунт розкладу'}
    </ActionButton>}
    {picker && <AccountPicker accounts={accounts} single
      selected={isSync ? target ? [Number(target)] : [] : plannedAccount ? [plannedAccount] : []}
      onConfirm={ids => { if (isSync) setTarget(String(ids[0] ?? '')); else setPlannedAccount(ids[0] ?? null) }}
      onClose={() => setPicker(false)} />}
    {!isSync && <label className="grid gap-1 text-sm">Перший запуск (місцевий час браузера)
      <input className={input} type="datetime-local" required value={start} onChange={event => setStart(event.target.value)} />
    </label>}
    <label className="grid gap-1 text-sm">Період, хв
      <input className={input} type="number" min={1} max={10080} required={isSync}
        placeholder={isSync ? '60' : 'Одноразово'} value={minutes} onChange={event => setMinutes(event.target.value)} />
    </label>
    <label className="flex gap-2 text-sm"><input type="checkbox" checked={enabled}
      onChange={event => setEnabled(event.target.checked)} /> Увімкнути розклад</label>
    <ActionButton className={button} type="submit" disabled={busy || !target}>Зберегти розклад</ActionButton>
    {message && <p role="status" className="w-full text-sm">{message}</p>}
  </ActionForm>
}

export default function NeuroControls({ Section, accounts, request, onSave }) {
  const [scope, setScope] = useState('role:monitoring')
  const [data, setData] = useState(null)
  const [failed, setFailed] = useState(false)
  useEffect(() => {
    const controller = new AbortController()
    Promise.all(['chats', 'coordinator/settings'].map(path => request(path, { signal: controller.signal })))
      .then(([chats, settings]) => {
        if (!controller.signal.aborted) setData({ chats, settings })
      }).catch(() => { if (!controller.signal.aborted) setFailed(true) })
    return () => controller.abort()
  }, [request])
  const [type, id] = scope.split(':')
  const path = type === 'role' ? `coordinator/role-work-hours/${id}` : `accounts/${id}/work-hours`
  return <>
    <Section title="Робочі години">
      <label className="flex flex-wrap gap-2 text-sm">Груповий або індивідуальний графік
        <select className={input} value={scope} onChange={event => setScope(event.target.value)}>
          <optgroup label="Ролі">{roles.map(([id, label]) => <option key={id} value={`role:${id}`}>{label}</option>)}</optgroup>
          <optgroup label="Акаунти">{accounts.map(account =>
            <option key={account.id} value={`account:${account.id}`}>{account.name}</option>)}</optgroup>
        </select>
      </label>
      <HoursLoader key={path} path={path} request={request} onSave={onSave} />
    </Section>
    {data && <>
      <Section title="Додати розклад"><ScheduleForm chats={data.chats} accounts={accounts} request={request} onSave={onSave} /></Section>
      <Section title="Параметри черги координатора"><QueueLimits settings={data.settings} request={request} /></Section>
    </>}
    {failed && <p role="alert">Не вдалося завантажити параметри розкладів і черги.</p>}
  </>
}
