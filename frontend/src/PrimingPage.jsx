import ActionButton from './ActionButton'
import { failedAction } from './buttonActions'
import { useEffect, useMemo, useState } from 'react'
import { useStoredState } from './accountStatus'
import { dateLabel } from './mailingData'
import { useDraftState } from './uiHooks'
import { JobControls, JobList, JobLog } from './AccountOperations'
import { commonReasons, itemStatusLabels, opsRequest, requestKey, useJob } from './operationsData'

const base = 'priming'
const tabs = [['new', 'Новий тест'], ['jobs', 'Завдання'], ['results', 'Результати'], ['log', 'Журнал']]
const stepStates = { yes: 'Так', no: 'Ні', simulated: 'Симуляція — не перевірено в Telegram', not_checked: 'Не перевірено' }
const stepOrder = ['request_accepted', 'dialog_visible', 'enable_confirmed', 'disable_accepted', 'disable_confirmed', 'timer_restored', 'push']

function parsePairs(text) {
  return text.split('\n').map(line => line.trim()).filter(Boolean).map(line => line.split(/[;,\t]/).map(part => part.trim()))
}

function Steps({ item, info }) {
  const steps = item.data?.steps ?? {}
  const simulation = item.data?.simulation
  return <div className="account-table"><table aria-label="Етапи тесту">
    <thead><tr><th>Етап</th><th>Результат</th><th>Подробиці</th></tr></thead>
    <tbody>{stepOrder.map(key => {
      const step = steps[key]
      const label = key === 'push' ? 'Push-сповіщення' : info?.steps?.[key] ?? key
      return <tr key={key}><td>{label}</td>
        <td>{step ? stepStates[step.state] ?? step.state : simulation ? stepStates.simulated : 'Не виконано'}</td>
        <td className="account-muted">{step?.message_id ? `ID ${step.message_id} · ` : ''}{step?.event_at ? `${dateLabel(step.event_at)} · ` : ''}
          {step?.period !== undefined ? `таймер ${step.period ? `${step.period / 3600} год` : 'вимкнено'}` : ''}
          {step?.dialog_count_before !== undefined ? `діалогів до: ${step.dialog_count_before}, після: ${step.dialog_count_after ?? '—'}` : ''}</td></tr>
    })}</tbody></table>
    <p className="account-muted">Відповідь сервера Telegram не підтверджує доставку: підтвердженням вважається лише службова подія, яку прочитав акаунт-отримувач. Push-сповіщення програмно не перевіряються.</p>
  </div>
}

function Precheck({ item, info }) {
  const pre = item.data?.precheck
  if (!pre) return null
  const sender = pre.sender_side
  const recipient = pre.recipient_side
  return <div>
    <p>Пара: <strong>{item.data.names}</strong>{pre.recipient_username ? ` · отримувач @${pre.recipient_username}` : ''}</p>
    <ul>
      <li>Історія на боці відправника: {sender ? (sender.has_history ? 'є повідомлення' : 'доступна історія порожня') : 'не прочитано'}</li>
      <li>Початковий таймер: {sender ? (sender.ttl ? `${sender.ttl / 3600} год` : 'вимкнено') : 'невідомо'}</li>
      <li>Список діалогів отримувача: {recipient ? `${recipient.dialog_count} діалогів, ${recipient.present ? 'діалог з відправником уже є' : 'діалогу з відправником немає'}` : 'не прочитано'}</li>
    </ul>
    {item.reason && <p role="alert">Пару пропущено: {info?.reasons?.[item.reason] ?? commonReasons[item.reason] ?? item.reason}</p>}
    <p className="account-muted">Порожня доступна історія не доводить, що переписки ніколи не було. Під час тесту в діалозі обох акаунтів з'являться службові записи про ввімкнення й вимкнення таймера; історія не очищується, текст не надсилається.</p>
  </div>
}

function NewTest({ request, info, setJobId, setTab }) {
  const [form, setForm] = useDraftState('priming.form', { mode: 'simulation', pairs: '', sender_id: '', recipient_id: '' })
  const [accounts, setAccounts] = useState([])
  const update = patch => setForm(previous => ({ ...previous, ...patch }))
  useEffect(() => { request(`${base}/accounts`).then(setAccounts).catch(() => {}) }, [request])
  const pairs = parsePairs(form.pairs)
  const pairsValid = pairs.length > 0 && pairs.length <= 200 && pairs.every(pair => pair.length === 2 && pair[0] && pair[1])
  const sender = accounts.find(account => account.id === Number(form.sender_id))
  const realReason = [[!form.sender_id || !form.recipient_id, 'Виберіть два власні акаунти.'],
    [form.sender_id === form.recipient_id, 'Відправник і отримувач мають бути різними акаунтами.'],
    [sender?.antispam_blocked, 'Відправник має антиспам-обмеження: тест не виконується.'],
    [info && !info.ttl_supported, 'Клієнт Telegram не підтримує зміну таймера.']].find(([on]) => on)?.[1]
  const usable = account => account.connected && account.enabled
  return <section aria-label="Новий тест">
    <div className="account-bar" role="radiogroup" aria-label="Режим">
      <label><input type="radio" name="priming-mode" checked={form.mode === 'simulation'} onChange={() => update({ mode: 'simulation' })} /> Симуляція без мережі</label>
      <label><input type="radio" name="priming-mode" checked={form.mode === 'real'} onChange={() => update({ mode: 'real' })} /> Реальний тест двох власних акаунтів</label>
    </div>
    {form.mode === 'simulation' ? <>
      <p className="account-muted">Симуляція працює лише локально: жодних запитів до Telegram. Її результат ніколи не вважається перевіркою Telegram. Формат: «відправник; отримувач» — по одній парі в рядку.</p>
      <label>Пари для симуляції<textarea rows={5} value={form.pairs} onChange={event => update({ pairs: event.target.value })} /></label>
      <ActionButton type="button" disabled={!pairsValid} disabledReason="Вкажіть від 1 до 200 пар у форматі «відправник; отримувач»." onClick={async () => {
        try { const created = await request(`${base}/simulations`, 'POST', { pairs, request_key: requestKey() }); setJobId(created.id); setTab('results') }
        catch (failure) { return failedAction(failure) }
      }}>Запустити симуляцію ({pairs.length})</ActionButton>
    </> : <>
      <p className="account-muted">Реальний тест можливий лише для двох різних власних підключених акаунтів. Сторонні отримувачі не підтримуються: без доступу до другої сторони результат отримання завжди «Не перевірено». Загальні налаштування Telegram не змінюються, Stories не створюються.</p>
      <div className="account-bar">
        <label>Відправник<select value={form.sender_id} onChange={event => update({ sender_id: event.target.value })}>
          <option value="">Виберіть…</option>{accounts.map(account => <option key={account.id} value={account.id} disabled={!usable(account)}>
            {account.name}{account.username ? ` · @${account.username}` : ''}{account.antispam_blocked ? ' · антиспам-обмеження' : ''}{usable(account) ? '' : ' · недоступний'}</option>)}</select></label>
        <label>Отримувач (власний акаунт)<select value={form.recipient_id} onChange={event => update({ recipient_id: event.target.value })}>
          <option value="">Виберіть…</option>{accounts.map(account => <option key={account.id} value={account.id} disabled={!usable(account)}>
            {account.name}{account.username ? ` · @${account.username}` : ''}{usable(account) ? '' : ' · недоступний'}</option>)}</select></label>
      </div>
      <ActionButton type="button" disabled={Boolean(realReason)} disabledReason={realReason} onClick={async () => {
        try {
          const created = await request(`${base}/tests`, 'POST', { sender_id: Number(form.sender_id), recipient_id: Number(form.recipient_id), request_key: requestKey() })
          setJobId(created.id); setTab('results')
        } catch (failure) { return failedAction(failure) }
      }}>Перевірити пару (лише читання)</ActionButton>
    </>}
  </section>
}

export default function PrimingPage({ apiUrl }) {
  const request = useMemo(() => opsRequest(apiUrl), [apiUrl])
  const [tab, setTab] = useStoredState('priming.tab', 'new')
  const [jobId, setJobId] = useStoredState('priming.job', null)
  const [info, setInfo] = useState(null)
  const [confirm, setConfirm] = useState({ run: false, records: false })
  const job = useJob(request, base, jobId)
  useEffect(() => { request(`${base}/info`).then(setInfo).catch(() => {}) }, [request])
  const current = job.job
  const simulation = current?.payload?.mode === 'simulation'
  const attention = job.items.filter(item => ['restore_required', 'needs_reconcile'].includes(item.status))
  return <section className="account-dashboard" aria-label="Праймінг">
    <div className="account-bar" role="tablist" aria-label="Розділи праймінгу">{tabs.map(([key, label]) =>
      <ActionButton key={key} type="button" role="tab" aria-selected={tab === key} onClick={() => setTab(key)}>{label}</ActionButton>)}</div>
    {attention.length > 0 && <div role="alert" className="account-dashboard">
      <strong>Потрібна дія власниці: таймер автовидалення міг лишитися ввімкненим ({attention.length}).</strong>
      <p>{info?.restore_action}</p>
      <ActionButton type="button" onClick={async () => {
        try { await request(`${base}/tests/${current.id}/reconcile`, 'POST'); await job.reload() } catch (failure) { return failedAction(failure) }
      }}>Звірити й відновити таймер</ActionButton>
    </div>}
    {tab === 'new' && <NewTest request={request} info={info} setJobId={setJobId} setTab={setTab} />}
    {tab === 'jobs' && <>
      <JobList request={request} base={base} current={jobId} onOpen={id => { setJobId(id); setTab('results') }} revision={current?.status} />
      <JobControls request={request} base={base} job={current} reload={job.reload} allowResume={false} />
    </>}
    {tab === 'results' && (current ? <>
      <h3>{current.title}</h3>
      {simulation && <p role="status"><strong>Симуляція.</strong> Це не перевірка Telegram: мережа не використовувалася.</p>}
      <JobControls request={request} base={base} job={current} reload={job.reload} allowResume={false} />
      {job.error && <p role="alert">{job.error}</p>}
      {job.items.map(item => <article key={item.id} className="account-dashboard">
        <p>{item.data?.names ?? `${item.data?.sender} → ${item.data?.recipient}`} · {itemStatusLabels[item.status] ?? item.status}
          {item.reason && item.status !== 'skipped' ? ` · ${info?.reasons?.[item.reason] ?? commonReasons[item.reason] ?? item.reason}` : ''}</p>
        {!simulation && <Precheck item={item} info={info} />}
        {item.data?.action && <p role="alert">{item.data.action}</p>}
        {(item.data?.steps || simulation) && <Steps item={item} info={info} />}
      </article>)}
      {current.status === 'ready' && !simulation && job.items.some(item => item.status === 'ready') && <div className="account-dashboard">
        <p>Під час тесту таймер увімкнеться на добу ({(info?.test_period ?? 86400) / 3600} год) і одразу буде вимкнений. Стан для відновлення фіксується до першої зміни.</p>
        <label><input type="checkbox" checked={confirm.records} onChange={event => setConfirm({ ...confirm, records: event.target.checked })} /> Розумію, що в діалозі пари з'являться службові записи</label>
        <label><input type="checkbox" checked={confirm.run} onChange={event => setConfirm({ ...confirm, run: event.target.checked })} /> Підтверджую запуск реального тесту</label>
        <ActionButton type="button" className="account-accent" disabled={!confirm.run || !confirm.records} disabledReason="Підтвердьте обидва пункти." onClick={async () => {
          try { await request(`${base}/tests/${current.id}/run`, 'POST', { confirm: true, acknowledge_service_records: true }); await job.reload() }
          catch (failure) { return failedAction(failure) }
        }}>Запустити тест</ActionButton>
      </div>}
    </> : <p>Виберіть завдання або створіть новий тест.</p>)}
    {tab === 'log' && <JobLog events={job.events} />}
  </section>
}
