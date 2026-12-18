import { Fragment, useCallback, useEffect, useState } from 'react'
import ActionButton from './ActionButton'
import { failedAction } from './buttonActions'
import { Badge, Card, Empty, Progress, Spinner, Stat } from './OpsUi'
import { Modal, Tone } from './PrimingUi'
import { downloadFile, usePolling } from './operationsData'
import { accountStatus, clockText, humanDuration, modeText, smartTime, taskStatusPair } from './primingData'

const LIVE = ['queued', 'running', 'waiting', 'stopping']
const CONTROLLABLE = ['queued', 'running', 'waiting', 'paused']

/** Поточний час сервера з локальним ходом щосекунди (зворотний відлік без запитів). */
function useServerNow(serverNow, receivedAt) {
  const [tick, setTick] = useState(() => Date.now())
  const offset = serverNow && receivedAt ? new Date(serverNow).getTime() - receivedAt : 0
  useEffect(() => {
    const timer = setInterval(() => setTick(Date.now()), 1000)
    return () => clearInterval(timer)
  }, [])
  return tick + offset
}

function AccountRow({ row, task, request, reload, zone, now, reasons }) {
  const [open, setOpen] = useState(false)
  const act = action => async () => {
    try { await request(`priming/tasks/${task.id}/accounts/${row.account_id}/${action}`, 'POST'); await reload() }
    catch (failure) { return failedAction(failure) }
  }
  const finished = !CONTROLLABLE.includes(task.status)
  const left = row.next_at ? (new Date(row.next_at).getTime() - now) / 1000 : null
  const countdown = row.status === 'running' ? <Badge tone="accent">Виконується</Badge>
    : left !== null && !['paused', 'stopped'].includes(row.status) && LIVE.includes(task.status)
      ? <span className="pr-countdown" aria-label="До наступної дії">{left >= 1 ? clockText(left) : 'зараз'}</span>
      : <span className="ops-help">—</span>
  return <>
    <tr>
      <td><strong>{row.name}</strong>{row.current && <div className="ops-help">зараз: @{row.current}</div>}</td>
      <td><Tone pair={accountStatus[row.status]} fallback={row.status} /></td>
      <td className="ops-num">{row.assigned}</td>
      <td className="ops-num">{row.done}</td>
      <td className="ops-num">{row.remaining}</td>
      <td className="ops-num">{row.errors}</td>
      <td>{countdown}</td>
      <td><div className="ops-row pr-controls">
        {row.control === 'paused'
          ? <ActionButton type="button" className="ops-btn ops-btn-small" disabled={finished || row.control === 'stopped'}
            disabledReason="Завдання завершено." onClick={act('resume')}>Продовжити</ActionButton>
          : <ActionButton type="button" className="ops-btn ops-btn-small" disabled={finished || row.control === 'stopped' || !row.remaining}
            disabledReason={!row.remaining ? 'Дій для акаунта не лишилося.' : 'Акаунт зупинено або завдання завершено.'} onClick={act('pause')}>Пауза</ActionButton>}
        <ActionButton type="button" className="ops-btn ops-btn-small ops-btn-danger" disabled={finished || row.control === 'stopped' || !row.remaining}
          disabledReason="Акаунт уже зупинено або дій не лишилося." onClick={async () => {
            if (!window.confirm(`Зупинити акаунт «${row.name}»? Його невиконані дії буде пропущено, іншим акаунтам вони не передаються.`)) return null
            return act('stop')()
          }}>Зупинити</ActionButton>
        <button type="button" className="ops-btn ops-btn-small ops-btn-ghost" aria-expanded={open} onClick={() => setOpen(!open)}>Деталі</button>
      </div></td>
    </tr>
    {open && <tr className="pr-detail"><td colSpan={8}><div className="pr-detail-grid">
      <div><span>Керування: </span>{{ active: 'активний', paused: 'на паузі', stopped: 'зупинено' }[row.control]}</div>
      <div><span>Останній старт: </span>{smartTime(row.last_start_at, zone)}</div>
      <div><span>Наступна дія: </span>{smartTime(row.next_at, zone)}</div>
      <div><span>Пропущено: </span>{row.skipped}</div>
      {row.block && <div><span>Причина: </span>{reasons?.[row.block] ?? row.block}</div>}
      {row.retry_at && <div><span>Обмеження до: </span>{smartTime(row.retry_at, zone)}</div>}
    </div></td></tr>}
  </>
}

function TaskMonitor({ request, taskId, info, onResults, onDuplicate, onChanged }) {
  // Час отримання відповіді фіксується разом із даними: відлік іде локально між оновленнями.
  const load = useCallback(async () => ({ ...await request(`priming/tasks/${taskId}`), received: Date.now() }), [request, taskId])
  const { data: task, error, refresh } = usePolling(load, taskId, data => !data || LIVE.includes(data.status))
  const now = useServerNow(task?.now, task?.received)
  if (error && !task) return <div className="ops-alert" data-tone="danger">{error}</div>
  if (!task) return <Spinner />
  const zone = task.config?.timezone
  const reload = async () => { await refresh(); onChanged() }
  const act = action => async () => {
    try { await request(`priming/tasks/${task.id}/${action}`, 'POST'); await reload() } catch (failure) { return failedAction(failure) }
  }
  const live = LIVE.includes(task.status)
  const elapsed = live && task.started_at ? Math.max(0, (now - new Date(task.started_at).getTime()) / 1000) : task.elapsed_seconds
  const counts = task.counts
  return <Card title={task.title} actions={<div className="ops-row">
    <Tone pair={taskStatusPair(task)} fallback={task.status} />
    <Badge tone={task.mode === 'real' ? 'accent' : 'info'}>{modeText[task.mode]}</Badge>
  </div>}>
    <div className="pr-meta">
      <span>Старт: <strong>{smartTime(task.started_at, zone)}</strong></span>
      <span>Минуло: <strong>{humanDuration(elapsed)}</strong></span>
      <span>Орієнтовне завершення: <strong>{smartTime(task.planned_end, zone)}</strong></span>
      <span>Відправників: <strong>{task.senders}</strong></span>
      {task.reason && <span>Причина: <strong>{info?.reasons?.[task.reason] ?? { operator: 'оператор', reconciled: 'після звірки' }[task.reason] ?? task.reason}</strong></span>}
    </div>
    <div className="pr-stats-5">
      <Stat label="Отримувачі" value={counts.total} />
      <Stat label={task.mode === 'simulation' ? 'Імітовано' : 'Виконано'} value={counts.done} tone="accent" />
      <Stat label="Залишилось" value={counts.remaining} tone="info" />
      <Stat label="Помилки" value={counts.errors} tone={counts.errors ? 'danger' : undefined} />
      <Stat label="Прогрес" value={`${task.progress}%`} />
    </div>
    <Progress value={counts.total - counts.remaining} total={counts.total} label="Прогрес завдання" />
    {task.mode === 'simulation' && <p className="ops-help">Симуляція: Telegram не використовувався, результати не є підтвердженням.</p>}
    {task.status === 'recovery_required' && <div className="ops-alert" data-tone="danger">
      <p>Потрібна звірка: дія могла змінити таймер автовидалення, а результат невідомий. Дія не повторюється автоматично.</p>
      <div className="ops-row" style={{ marginTop: 8 }}>
        <ActionButton type="button" className="ops-btn ops-btn-primary" onClick={act('reconcile')}>Звірити й відновити таймер</ActionButton>
      </div>
      {info?.restore_action && <p className="ops-help" style={{ marginTop: 8 }}>{info.restore_action}</p>}
    </div>}
    <div className="ops-row">
      <ActionButton type="button" className="ops-btn" disabled={!['queued', 'running', 'waiting'].includes(task.status)}
        disabledReason="Призупинити можна лише активне завдання." onClick={act('pause')}>Пауза</ActionButton>
      <ActionButton type="button" className="ops-btn" disabled={task.status !== 'paused'}
        disabledReason="Продовжити можна лише завдання на паузі." onClick={act('resume')}>Продовжити</ActionButton>
      <ActionButton type="button" className="ops-btn ops-btn-danger" disabled={!CONTROLLABLE.includes(task.status) && task.status !== 'recovery_required'}
        disabledReason="Завдання вже завершено." onClick={async () => {
          if (!window.confirm('Зупинити завдання? Невиконані дії буде пропущено. Дія, що вже виконується, завершиться з відновленням таймера.')) return null
          return act('stop')()
        }}>Зупинити</ActionButton>
      <ActionButton type="button" className="ops-btn" onClick={async () => {
        try { onDuplicate(await request(`priming/tasks/${task.id}/duplicate`, 'POST')) } catch (failure) { return failedAction(failure) }
      }}>Дублювати</ActionButton>
      <button type="button" className="ops-btn ops-btn-ghost" onClick={() => onResults(task.id)}>Переглянути результати</button>
    </div>
    <div className="ops-table-wrap">
      <table className="ops-table" aria-label="Акаунти завдання">
        <thead><tr><th>Акаунт</th><th>Статус</th><th className="ops-num">Призначено</th><th className="ops-num">Виконано</th>
          <th className="ops-num">Залишилось</th><th className="ops-num">Помилки</th><th>До наступної дії</th><th>Керування</th></tr></thead>
        <tbody>{task.accounts.map(row => <AccountRow key={row.account_id} row={row} task={task} request={request} reload={reload}
          zone={zone} now={now} reasons={info?.reasons} />)}</tbody>
      </table>
    </div>
  </Card>
}

function History({ request, apiUrl, tasks, current, onOpen, onResults, onDuplicate, onDeleted }) {
  const [removing, setRemoving] = useState(null)
  if (!tasks) return <Spinner />
  return <Card title="Історія завдань" subtitle="Дублювання створює неактивну чернетку — нічого не запускається автоматично.">
    {tasks.length ? <div className="ops-table-wrap">
      <table className="ops-table" aria-label="Історія завдань">
        <thead><tr><th>Назва</th><th>Створено</th><th>Режим</th><th className="ops-num">Акаунтів</th><th className="ops-num">Отримувачів</th>
          <th className="ops-num">Виконано</th><th className="ops-num">Помилки</th><th>Тривалість</th><th>Статус</th><th>Дії</th></tr></thead>
        <tbody>{tasks.map(task => <Fragment key={task.id}><tr data-selected={task.id === current || undefined}>
          <td><strong>{task.title}</strong></td>
          <td>{smartTime(task.created_at, task.config?.timezone)}</td>
          <td>{modeText[task.mode]}</td>
          <td className="ops-num">{task.senders}</td>
          <td className="ops-num">{task.counts.total}</td>
          <td className="ops-num">{task.mode === 'simulation' ? `${task.counts.done} (імітовано)` : task.counts.done}</td>
          <td className="ops-num">{task.counts.errors}</td>
          <td>{humanDuration(task.elapsed_seconds)}</td>
          <td><Tone pair={taskStatusPair(task)} fallback={task.status} /></td>
          <td><div className="ops-row">
            <button type="button" className="ops-btn ops-btn-small" onClick={() => onOpen(task.id)}>Переглянути</button>
            <ActionButton type="button" className="ops-btn ops-btn-small" onClick={async () => {
              try { onDuplicate(await request(`priming/tasks/${task.id}/duplicate`, 'POST')) } catch (failure) { return failedAction(failure) }
            }}>Дублювати</ActionButton>
            <button type="button" className="ops-btn ops-btn-small ops-btn-ghost" onClick={() => onResults(task.id)}>Відкрити результати</button>
            <ActionButton type="button" className="ops-btn ops-btn-small ops-btn-ghost" onClick={async () => {
              try { await downloadFile(`${apiUrl}/api/priming/results.csv?task_id=${task.id}`, `priming-${task.id}.csv`) } catch (failure) { return failedAction(failure) }
            }}>Завантажити звіт</ActionButton>
            <button type="button" className="ops-btn ops-btn-small ops-btn-danger" disabled={[...CONTROLLABLE, 'stopping', 'recovery_required'].includes(task.status)}
              title={[...CONTROLLABLE, 'stopping', 'recovery_required'].includes(task.status) ? 'Спершу зупиніть завдання або виконайте звірку.' : undefined}
              onClick={() => setRemoving(task)}>Видалити</button>
          </div></td>
        </tr></Fragment>)}</tbody>
      </table>
    </div> : <Empty title="Завдань ще немає">Створіть завдання на вкладці «Новий тест».</Empty>}
    {removing && <Modal title="Видалити завдання з історії?" size="small" onClose={() => setRemoving(null)} footer={<>
      <button type="button" className="ops-btn ops-btn-ghost" onClick={() => setRemoving(null)}>Скасувати</button>
      <ActionButton type="button" className="ops-btn ops-btn-danger" onClick={async () => {
        try {
          await request(`priming/tasks/${removing.id}?confirm=true`, 'DELETE')
          setRemoving(null); onDeleted(removing.id)
          return null
        } catch (failure) { return failedAction(failure) }
      }}>Видалити назавжди</ActionButton>
    </>}>
      <p>Завдання «{removing.title}», його результати й журнал буде видалено. Дії в Telegram це не скасовує.</p>
    </Modal>}
  </Card>
}

export default function PrimingTasks({ request, apiUrl, info, taskId, setTaskId, onResults, onDuplicate, revision, onChanged }) {
  const loadList = useCallback(() => request('priming/tasks?limit=100'), [request])
  const list = usePolling(loadList, revision, data => data?.some(task => LIVE.includes(task.status)))
  const tasks = list.data ?? (list.error ? [] : null)
  const loadTasks = list.refresh
  const active = (tasks ?? []).filter(task => [...CONTROLLABLE, 'stopping', 'recovery_required'].includes(task.status))
  // Збережене завдання могли видалити: тоді показується активне або найновіше.
  const known = taskId && (tasks === null || tasks.some(task => task.id === taskId))
  const shown = known ? taskId : active[0]?.id ?? tasks?.[0]?.id ?? null
  return <div className="ops-stack">
    {active.length > 1 && <div className="ops-row" role="group" aria-label="Активні завдання">
      <span className="ops-help">Активні:</span>
      {active.map(task => <button key={task.id} type="button" className="ops-btn ops-btn-small" aria-pressed={task.id === shown}
        onClick={() => setTaskId(task.id)}>{task.title}</button>)}
    </div>}
    {shown ? <TaskMonitor key={shown} request={request} taskId={shown} info={info} onResults={onResults}
      onDuplicate={onDuplicate} onChanged={() => { loadTasks(); onChanged() }} />
      : tasks && <Empty title="Активних завдань немає">Запустіть симуляцію або перевірку на вкладці «Новий тест».</Empty>}
    <History request={request} apiUrl={apiUrl} tasks={tasks} current={shown} onOpen={setTaskId} onResults={onResults}
      onDuplicate={onDuplicate} onDeleted={id => { if (id === shown) setTaskId(null); loadTasks(); onChanged() }} />
  </div>
}
