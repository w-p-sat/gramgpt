// Папки акаунтів, перевірка антиспам-статусів і ручне внесення результату для розділу «Акаунти».
import { useEffect, useRef, useState } from 'react'
import ActionButton from './ActionButton'
import { failedAction } from './buttonActions'
import { why } from './uiState'
import {
  accountRequest, antispamReasons, antispamSources, antispamStateLabels, dateTime, operationLabels, statusDetails, useAccountDirectory,
} from './accountStatus'
import { AccountStatusBadge, StatusLiveNote } from './AccountStatusBadge'

const control = 'rounded-xl border border-white/10 bg-[#111512] px-3 py-2 text-xs text-gray-200 disabled:opacity-50'
const button = 'rounded-xl border border-white/10 px-3 py-2 text-xs text-gray-200 hover:bg-white/5 disabled:opacity-40'

export function FolderTabs({ directory, folder, setFolder }) {
  const tabs = [['all', `Усі акаунти (${directory.total})`], ['none', `Без папки (${directory.unfiled})`],
    ...directory.folders.map(item => [String(item.id), `${item.name} (${item.count})`])]
  return <div className="ui-folders" role="tablist" aria-label="Папки акаунтів">
    {tabs.map(([key, label]) => <ActionButton key={key} type="button" role="tab" aria-selected={String(folder) === key}
      data-folder={key} onClick={() => { setFolder(key) }}>{label}</ActionButton>)}
  </div>
}

export function FolderManager({ directory, folder, setFolder, busy }) {
  const [name, setName] = useState('')
  const [rename, setRename] = useState('')
  const current = directory.folders.find(item => String(item.id) === String(folder))
  return <div className="flex flex-wrap items-end gap-2">
    <label className="grid gap-1 text-xs text-gray-400">Нова папка
      <input className={control} value={name} maxLength={60} placeholder="Назва папки"
        onChange={event => setName(event.target.value)} /></label>
    <ActionButton type="button" className={button} disabled={busy || !name.trim()}
      disabledReason={why([[!name.trim(), 'Вкажіть назву папки.']])} onClick={async () => {
        const created = await accountRequest('account-folders', 'POST', { name })
        setName('')
        setFolder(String(created.id))
      }}>Створити папку</ActionButton>
    {current && <>
      <label className="grid gap-1 text-xs text-gray-400">Нова назва папки «{current.name}»
        <input className={control} value={rename} maxLength={60} placeholder={current.name}
          onChange={event => setRename(event.target.value)} /></label>
      <ActionButton type="button" className={button} disabled={busy || !rename.trim() || rename.trim() === current.name}
        disabledReason={why([[!rename.trim(), 'Вкажіть нову назву папки.'], [rename.trim() === current.name, 'Назва не змінилася.']])}
        onClick={async () => { await accountRequest(`account-folders/${current.id}`, 'PATCH', { name: rename }); setRename('') }}>
        Перейменувати папку</ActionButton>
      <ActionButton type="button" className={button} disabled={busy} onClick={async () => {
        if (!window.confirm(`Видалити папку «${current.name}»? Акаунти (${current.count}) не видаляються і переходять до розділу «Без папки».`)) return
        await accountRequest(`account-folders/${current.id}`, 'DELETE')
        setFolder('all')
      }}>Видалити папку</ActionButton>
    </>}
  </div>
}

export function FolderMove({ directory, selectedIds, busy }) {
  const [target, setTarget] = useState('')
  const none = !selectedIds.length
  return <div className="flex flex-wrap items-center gap-2">
    <select aria-label="Папка для вибраних акаунтів" className={control} value={target} disabled={busy || none}
      onChange={event => setTarget(event.target.value)}>
      <option value="" disabled>Папка для вибраних</option>
      {directory.folders.map(item => <option key={item.id} value={item.id}>{item.name}</option>)}
    </select>
    <ActionButton type="button" className={button} disabled={busy || none || !target}
      disabledReason={why([[none, 'Спочатку виберіть акаунти.'], [!target, 'Виберіть папку.']])}
      onClick={async () => {
        const result = await accountRequest('account-folders/move', 'POST', { account_ids: selectedIds, folder_id: Number(target) })
        return result
      }}>Перемістити вибрані</ActionButton>
    <ActionButton type="button" className={button} disabled={busy || none}
      disabledReason={why([[none, 'Спочатку виберіть акаунти.']])}
      onClick={() => accountRequest('account-folders/move', 'POST', { account_ids: selectedIds, folder_id: null })}>
      Прибрати з папки</ActionButton>
  </div>
}

const resultLabels = {
  clear: 'без обмежень', spam_block: 'SpamBlock', banned: 'заблоковано', missing: 'акаунт не знайдено',
}
const autoBlocked = {
  automation_disabled: 'Автоматизацію GramGPT вимкнено в координаторі — автоматична перевірка чекає.',
  emergency_stop: 'Діє аварійна зупинка — автоматична перевірка не виконується.',
  manual_check: 'Виконується ручна перевірка — автоматична чекає на її завершення.',
}

function AutoCheck({ directory, busy, names }) {
  const auto = directory.auto
  const enabled = Boolean(auto?.auto_check)
  return <div className="space-y-1">
    <label className="flex items-center gap-2 text-xs text-gray-300">
      <input type="checkbox" checked={enabled} disabled={busy || !directory.loaded} onChange={async event => {
        const next = event.target.checked
        if (next && !window.confirm('Увімкнути автоматичну перевірку через @SpamBot?\n\nКожен підключений акаунт раз на добу надсилатиме боту /start; між запитами щонайменше 1 хв. Після відмови Telegram під час операції статус уточнюється не частіше разу на годину. Апеляції не надсилаються.')) return
        try { await accountRequest('account-status/settings', 'PUT', { auto_check: next }) } catch (error) { failedAction(error) }
      }} />
      Автоматично перевіряти статуси через @SpamBot (раз на добу на акаунт)
    </label>
    {enabled && auto?.blocked && autoBlocked[auto.blocked] && <p className="text-xs text-orange-300">{autoBlocked[auto.blocked]}</p>}
    {enabled && auto?.last_at && <p className="text-xs text-gray-500">Остання автоматична перевірка: {dateTime(auto.last_at)}</p>}
    {enabled && auto?.next_account && <p className="text-xs text-gray-500" data-auto-next={auto.next_account}>
      Наступна запланована: {names?.get(auto.next_account) ?? `№${auto.next_account}`} · {auto.next_at
        ? `не раніше ${dateTime(auto.next_at)}` : 'найближчим часом'}</p>}
  </div>
}

export function StatusChecks({ directory, selectedIds, busy, names }) {
  const job = directory.job
  const running = job?.status === 'running'
  async function start(body, count) {
    if (!window.confirm(`Перевірити антиспам-статус ${count} акаунтів через офіційний @SpamBot?\n\nКожен акаунт надішле боту /start і прочитає відповідь. Між акаунтами пауза 4 с; кнопки апеляції не натискаються. Акаунти з FloodWait або без підключення буде пропущено з причиною.`)) return
    await accountRequest('account-status/check', 'POST', body)
  }
  const summary = job ? Object.entries(job.summary ?? {}).map(([key, count]) =>
    `${resultLabels[key] ?? antispamReasons[key] ?? key}: ${count}`).join(' · ') : ''
  const failures = job ? Object.entries(job.results ?? {}).filter(([, code]) => !(code in resultLabels)) : []
  return <div className="space-y-2">
    <div className="flex flex-wrap items-center gap-2">
      <ActionButton type="button" className={button} disabled={busy || running || !selectedIds.length}
        disabledReason={why([[running, 'Зачекайте завершення поточної перевірки.'], [!selectedIds.length, 'Спочатку виберіть акаунти.']])}
        onClick={() => start({ account_ids: selectedIds }, selectedIds.length)}>
        Оновити статуси вибраних ({selectedIds.length})</ActionButton>
      <ActionButton type="button" className={button} disabled={busy || running || !directory.total}
        disabledReason={why([[running, 'Зачекайте завершення поточної перевірки.'], [!directory.total, 'Акаунтів немає.']])}
        onClick={() => start({ all: true }, directory.total)}>Оновити статуси всіх акаунтів</ActionButton>
      {running && <ActionButton type="button" className={button}
        onClick={() => accountRequest('account-status/check/stop', 'POST')}>Зупинити перевірку</ActionButton>}
    </div>
    {job && <div role="status" aria-live="polite" className="text-xs text-gray-400">
      <progress aria-label="Прогрес перевірки статусів" className="mr-2 align-middle accent-[#a3ff12]" value={job.done} max={Math.max(job.total, 1)} />
      {running ? `Перевірено ${job.done} із ${job.total}` : `${{ finished: 'Перевірку завершено', stopped: 'Перевірку зупинено', failed: 'Перевірка завершилася помилкою' }[job.status] ?? ''}: ${job.done} із ${job.total}`}
      {summary && ` · ${summary}`}
      {running && job.current && ` · зараз: ${names?.get(job.current) ?? `№${job.current}`}`}
    </div>}
    {failures.length > 0 && <details className="text-xs text-gray-400">
      <summary>Не вдалося перевірити: {failures.length}</summary>
      <ul className="mt-1 space-y-0.5">{failures.map(([id, code]) => <li key={id} data-check-failure={id}>
        {names?.get(Number(id)) ?? `№${id}`} — {antispamReasons[code] ?? code}</li>)}</ul>
    </details>}
    <AutoCheck directory={directory} busy={busy} names={names} />
    <StatusLiveNote directory={directory} />
  </div>
}

/** Розклад автоматичної перевірки акаунта; показується лише тоді, коли її ввімкнено. */
function NextCheck({ status }) {
  const directory = useAccountDirectory()
  if (!directory.auto?.auto_check || !status?.check_scheduled) return null
  return <p className="text-xs text-gray-400" data-next-check>Наступна автоматична перевірка: {status.next_check_at
    ? `не раніше ${dateTime(status.next_check_at)}` : 'найближчим часом'} (запити йдуть по черзі з паузою щонайменше 1 хв)</p>
}

export function StatusDialog({ account, status, onClose }) {
  const dialog = useRef(null)
  const [history, setHistory] = useState(null)
  const [reply, setReply] = useState(null)
  const [state, setState] = useState('spam_block')
  const [until, setUntil] = useState('')
  const [reason, setReason] = useState('')
  useEffect(() => { dialog.current.showModal() }, [])
  useEffect(() => {
    let alive = true
    accountRequest(`account-status/${account.id}/history`).then(rows => alive && setHistory(rows)).catch(() => alive && setHistory([]))
    accountRequest(`account-status/${account.id}/reply`).then(data => alive && setReply(data?.text ?? null)).catch(() => alive && setReply(null))
    return () => { alive = false }
  }, [account.id, status?.antispam?.changed_at, status?.antispam?.attempt_at])
  return <dialog ref={dialog} onClose={onClose} aria-label={`Статус акаунта ${account.name}`}
    className="m-auto w-[min(94vw,40rem)] rounded-xl border border-white/10 bg-[#111512] p-5 text-sm text-gray-200 backdrop:bg-black/70">
    <div className="flex items-center justify-between gap-3">
      <h2 className="text-base font-semibold text-white">{account.name} · статус Telegram</h2>
      <ActionButton type="button" className={button} onClick={() => dialog.current.close()}>Закрити</ActionButton>
    </div>
    <div className="mt-3 space-y-1">
      <AccountStatusBadge status={status} details />
      <p className="text-xs text-gray-400">{statusDetails(status)}</p>
      <NextCheck status={status} />
      {reply && <details className="text-xs text-gray-400"><summary>Текст останньої відповіді @SpamBot</summary>
        <p className="mt-1 whitespace-pre-wrap rounded border border-white/10 p-2 text-gray-300" dir="auto">{reply}</p></details>}
    </div>
    <div className="mt-4 flex flex-wrap gap-2">
      <ActionButton type="button" className={button} disabled={status?.connection !== 'connected'}
        disabledReason={why([[status?.connection !== 'connected', 'Акаунт не підключено або втрачено авторизацію.']])}
        onClick={async () => {
          if (!window.confirm(`Перевірити статус ${account.name} через @SpamBot? Акаунт надішле боту /start і прочитає відповідь.`)) return
          await accountRequest('account-status/check', 'POST', { account_ids: [account.id] })
        }}>Перевірити статус акаунта</ActionButton>
    </div>
    <fieldset className="mt-4 space-y-2 rounded-lg border border-white/10 p-3">
      <legend className="px-1 text-xs text-gray-400">Внести підтверджений результат вручну (наприклад, з @SpamBot у застосунку Telegram)</legend>
      <div className="flex flex-wrap items-end gap-2">
        <label className="grid gap-1 text-xs text-gray-400">Стан<select className={control} value={state} onChange={event => setState(event.target.value)}>
          <option value="clear">Без обмежень</option><option value="spam_block">SpamBlock</option><option value="banned">Акаунт заблоковано</option>
        </select></label>
        {state === 'spam_block' && <label className="grid gap-1 text-xs text-gray-400">До (необов’язково)
          <input type="datetime-local" className={control} value={until} onChange={event => setUntil(event.target.value)} /></label>}
        {state !== 'clear' && <label className="grid gap-1 text-xs text-gray-400">Причина<select className={control} value={reason} onChange={event => setReason(event.target.value)}>
          <option value="">Не вказано</option>
          {['user_reports', 'antispam_system', 'terms_violation', 'account_frozen', 'operator_note'].map(key =>
            <option key={key} value={key}>{antispamReasons[key]}</option>)}
        </select></label>}
        <ActionButton type="button" className={button} onClick={async () => {
          if (state === 'clear' && !window.confirm('Підтвердити, що @SpamBot повідомив про відсутність обмежень? Публікації акаунта знову стануть доступними.')) return
          try {
            await accountRequest(`account-status/${account.id}`, 'PUT', {
              state, until: state === 'spam_block' && until ? new Date(until).toISOString() : null,
              reason: state !== 'clear' && reason ? reason : null,
            })
          } catch (error) { return failedAction(error) }
        }}>Зберегти результат</ActionButton>
      </div>
    </fieldset>
    <h3 className="mt-4 text-xs font-semibold uppercase tracking-wider text-gray-400">Історія змін</h3>
    {history === null ? <p className="text-xs text-gray-500">Завантаження…</p> : !history.length
      ? <p className="text-xs text-gray-500">Змін ще не було.</p>
      : <ul className="mt-1 max-h-48 space-y-1 overflow-y-auto text-xs text-gray-300">
        {history.map((item, index) => <li key={index}>{dateTime(item.occurred_at)} · {item.previous_state
          ? `${antispamStateLabels[item.previous_state] ?? item.previous_state} → ` : ''}{antispamStateLabels[item.state] ?? item.state}
          {item.until && ` до ${dateTime(item.until)}`} · {antispamSources[item.source] ?? item.source}
          {item.operation && ` · ${operationLabels[item.operation] ?? item.operation}`}
          {item.reason && ` · ${antispamReasons[item.reason] ?? item.reason}`}</li>)}
      </ul>}
  </dialog>
}
