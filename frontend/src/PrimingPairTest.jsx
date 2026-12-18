import { useEffect, useState } from 'react'
import ActionButton from './ActionButton'
import { failedAction } from './buttonActions'
import { Card, Check, Field } from './OpsUi'
import { Modal, Tone } from './PrimingUi'
import { commonReasons, itemStatusLabels, jobStatusLabels, requestKey, useJob } from './operationsData'
import { stepText } from './primingData'

// Збережений сценарій попередньої версії: тест таймера між двома власними акаунтами з переглядом стану
// перед запуском. Отримувач — власний акаунт, тому підтвердження події читається з його сесії.

const STEPS = ['request_accepted', 'dialog_visible', 'enable_confirmed', 'disable_accepted', 'disable_confirmed', 'timer_restored', 'push']

function Pair({ item, info }) {
  const pre = item.data?.precheck
  const steps = item.data?.steps ?? {}
  return <Card title={item.data?.names ?? 'Пара'} actions={<Tone pair={[itemStatusLabels[item.status] ?? item.status,
    item.status === 'done' ? 'ok' : ['failed', 'restore_required', 'needs_reconcile'].includes(item.status) ? 'danger' : 'info']} />}>
    {pre && <ul className="ops-help" style={{ margin: 0, paddingLeft: 18 }}>
      <li>Історія на боці відправника: {pre.sender_side ? (pre.sender_side.has_history ? 'є повідомлення' : 'доступна історія порожня') : 'не прочитано'}</li>
      <li>Початковий таймер: {pre.sender_side ? (pre.sender_side.ttl ? `${pre.sender_side.ttl / 3600} год` : 'вимкнено') : 'невідомо'}</li>
      <li>Діалоги отримувача: {pre.recipient_side ? `${pre.recipient_side.dialog_count}, ${pre.recipient_side.present ? 'діалог з відправником уже є' : 'діалогу з відправником немає'}` : 'не прочитано'}</li>
    </ul>}
    {item.reason && <div className="ops-alert" data-tone="warn">{info?.reasons?.[item.reason] ?? commonReasons[item.reason] ?? item.reason}</div>}
    {item.data?.action && <div className="ops-alert" data-tone="danger">{item.data.action}</div>}
    {Object.keys(steps).length > 0 && <div className="pr-detail-grid">{STEPS.map(key => <div key={key}>
      <span>{key === 'push' ? 'Push-сповіщення' : info?.steps?.[key] ?? key}: </span>{steps[key] ? stepText[steps[key].state] ?? steps[key].state : 'не виконано'}</div>)}</div>}
  </Card>
}

export default function PrimingPairTest({ request, onClose }) {
  const [info, setInfo] = useState(null)
  const [accounts, setAccounts] = useState([])
  const [pair, setPair] = useState({ sender: '', recipient: '' })
  const [jobId, setJobId] = useState(null)
  const [confirm, setConfirm] = useState({ run: false, records: false })
  const job = useJob(request, 'priming', jobId)
  useEffect(() => {
    request('priming/info').then(setInfo).catch(() => {})
    request('priming/accounts').then(setAccounts).catch(() => {})
  }, [request])
  const usable = account => account.connected && account.enabled
  const sender = accounts.find(account => account.id === Number(pair.sender))
  const reason = [[!pair.sender || !pair.recipient, 'Виберіть два власні акаунти.'],
    [pair.sender === pair.recipient, 'Відправник і отримувач мають бути різними акаунтами.'],
    [sender?.antispam_blocked, 'Відправник має антиспам-обмеження: тест не виконується.'],
    [info && !info.ttl_supported, 'Клієнт Telegram не підтримує зміну таймера.']].find(([on]) => on)?.[1]
  const current = job.job
  const option = account => <option key={account.id} value={account.id} disabled={!usable(account)}>
    {account.name}{account.username ? ` · @${account.username}` : ''}{usable(account) ? '' : ' · недоступний'}</option>
  return <Modal title="Тест пари власних акаунтів" onClose={onClose} footer={<span className="ops-help">
    Спершу стан пари лише читається. Таймер змінюється тільки після окремого підтвердження.</span>}>
    <div className="ops-grid-2">
      <Field label="Відправник"><select aria-label="Відправник" className="ops-select" value={pair.sender} onChange={event => setPair({ ...pair, sender: event.target.value })}>
        <option value="">Виберіть…</option>{accounts.map(option)}</select></Field>
      <Field label="Отримувач (власний акаунт)"><select aria-label="Отримувач (власний акаунт)" className="ops-select" value={pair.recipient} onChange={event => setPair({ ...pair, recipient: event.target.value })}>
        <option value="">Виберіть…</option>{accounts.map(option)}</select></Field>
    </div>
    <div className="ops-row">
      <ActionButton type="button" className="ops-btn" disabled={Boolean(reason)} disabledReason={reason} onClick={async () => {
        try {
          const created = await request('priming/tests', 'POST', { sender_id: Number(pair.sender), recipient_id: Number(pair.recipient), request_key: requestKey() })
          setJobId(created.id); setConfirm({ run: false, records: false })
          return null
        } catch (failure) { return failedAction(failure) }
      }}>Перевірити пару (лише читання)</ActionButton>
      {current && <strong role="status">№{current.id} · {jobStatusLabels[current.status] ?? current.status}</strong>}
    </div>
    {job.error && <div className="ops-alert" data-tone="danger">{job.error}</div>}
    {job.items.map(item => <Pair key={item.id} item={item} info={info} />)}
    {current?.status === 'ready' && job.items.some(item => item.status === 'ready') && <div className="ops-stack">
      <div className="ops-alert" data-tone="warn">Таймер увімкнеться на {(info?.test_period ?? 86400) / 3600} год і одразу буде вимкнений.
        У діалозі пари з’являться службові записи; історія не очищується, текст не надсилається.</div>
      <Check label="Розумію, що в діалозі пари з’являться службові записи" checked={confirm.records} onChange={value => setConfirm({ ...confirm, records: value })} />
      <Check label="Підтверджую запуск реального тесту" checked={confirm.run} onChange={value => setConfirm({ ...confirm, run: value })} />
      <ActionButton type="button" className="ops-btn ops-btn-primary" disabled={!confirm.run || !confirm.records} disabledReason="Підтвердьте обидва пункти."
        onClick={async () => {
          try { await request(`priming/tests/${current.id}/run`, 'POST', { confirm: true, acknowledge_service_records: true }); await job.reload(); return null }
          catch (failure) { return failedAction(failure) }
        }}>Запустити тест</ActionButton>
    </div>}
    {job.items.some(item => ['restore_required', 'needs_reconcile'].includes(item.status)) && <ActionButton type="button" className="ops-btn"
      onClick={async () => {
        try { await request(`priming/tests/${current.id}/reconcile`, 'POST'); await job.reload(); return null } catch (failure) { return failedAction(failure) }
      }}>Звірити й відновити таймер</ActionButton>}
  </Modal>
}
