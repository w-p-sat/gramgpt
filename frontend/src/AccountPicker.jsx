import ActionButton from './ActionButton'
import { failedAction, isFailedAction } from './buttonActions'
import { useEffect, useMemo, useRef, useState } from 'react'
import './accountDashboard.css'

import { canSelectNow, connectionLabel, matchAccount, technicalLabels, technicalState, workLabels } from './accountStates'
import { accountStatusLabels, inFolder, useAccountDirectory, useStoredState } from './accountStatus'
import { AccountStatusBadge, FolderSelect } from './AccountStatusBadge'

export default function AccountPicker({ accounts, selected, onConfirm, onClose, title = 'Вибрати акаунти', single = false,
  parser = false, notice = null }) {
  const dialog = useRef(null)
  const [picked, setPicked] = useState(() => new Set(selected))
  const [query, setQuery] = useState('')
  const [status, setStatus] = useState('')
  const [country, setCountry] = useState('')
  const [work, setWork] = useState('')
  const [antispam, setAntispam] = useState('')
  // Папка лише формує список для вибору; права й обмеження акаунтів вона не змінює.
  const storedFolder = useStoredState('accountPicker.folder', 'all')
  // У вікні парсера фільтри згорнуті, тому папка з іншого розділу не має непомітно ховати акаунти.
  const localFolder = useState('all')
  const [folder, setFolder] = parser ? localFolder : storedFolder
  const directory = useAccountDirectory()
  const [page, setPage] = useState(0)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const countries = useMemo(() => [...new Set(accounts.map(item => item.country ?? item.mailing_country).filter(Boolean))]
    .sort((a, b) => a.localeCompare(b, 'uk')), [accounts])
  const names = useMemo(() => new Map(accounts.map(account => [account.id, account.name])), [accounts])
  const rows = useMemo(() => accounts.filter(account => matchAccount(account, query)
    && (!status || (status === 'disconnected' ? account.status !== 'connected'
      : status === 'restricted' ? Boolean(account.retry_at) : technicalState(account) === status))
    && (!country || (account.country ?? account.mailing_country) === country)
    && (!work || (account.workload ?? 'idle') === work)
    && inFolder(directory.statuses.get(account.id), folder)
    && (!antispam || (directory.statuses.get(account.id)?.status ?? 'unchecked') === antispam)),
  [accounts, query, status, country, work, folder, antispam, directory.statuses])
  const available = account => canSelectNow(account) && !directory.statuses.get(account.id)?.publication_blocked
  useEffect(() => { dialog.current.showModal() }, [])
  // Вікно парсера прокручує довгий список усередині себе, тому сторінки в ньому більші.
  const pageSize = parser ? 200 : 25
  const current = Math.min(page, Math.max(0, Math.ceil(rows.length / pageSize) - 1))
  const bulk = values => setPicked(previous => new Set([...previous, ...values.map(account => account.id)]))
  const filter = setter => event => { setter(event.target.value); setPage(0) }
  const toggle = id => setPicked(previous => {
    const next = new Set(single && !previous.has(id) ? [] : previous)
    if (next.has(id)) next.delete(id)
    else next.add(id)
    return next
  })
  const filters = <>
      <label>Технічний статус<select value={status} onChange={filter(setStatus)}>
        <option value="">Усі</option><option value="disconnected">Не підключені</option>
        <option value="restricted">Тимчасово обмежені</option>
        {Object.entries(technicalLabels).map(([key, text]) => <option key={key} value={key}>{text}</option>)}
      </select></label>
      <label>Країна<select value={country} onChange={filter(setCountry)}><option value="">Усі</option>
        {countries.map(value => <option key={value}>{value}</option>)}</select></label>
      <label>Зайнятість<select value={work} onChange={filter(setWork)}><option value="">Усі</option>
        {Object.entries(workLabels).map(([key, text]) => <option key={key} value={key}>{text}</option>)}</select></label>
      <FolderSelect value={folder} directory={directory} onChange={value => { setFolder(value); setPage(0) }} />
      <label>Антиспам-статус<select value={antispam} onChange={filter(setAntispam)}><option value="">Усі</option>
        {Object.entries(accountStatusLabels).map(([key, text]) => <option key={key} value={key}>{text}</option>)}</select></label>
  </>
  return <dialog ref={dialog} onClose={onClose} aria-label={title} className={`account-dialog${parser ? ' account-dialog-parser' : ''}`}>
    <header className="account-bar"><h2>{title}</h2><ActionButton type="button" onClick={() => dialog.current.close()}>Закрити</ActionButton></header>
    <div className="account-bar">
      <label>Назва, номер, ID або username<input value={query} onChange={filter(setQuery)} /></label>
      {!parser && filters}
    </div>
    {parser && <details><summary>Фільтри списку</summary><div className="account-bar">{filters}</div></details>}
    <div className="account-bar">
      {!single && <><ActionButton type="button" onClick={() => bulk(rows)}>
        {folder === 'all' ? 'Вибрати всі' : 'Вибрати всю папку'}</ActionButton>
        <ActionButton type="button" onClick={() => bulk(rows.filter(available))}>Вибрати доступні</ActionButton></>}
      <ActionButton type="button" onClick={() => setPicked(new Set())}>{parser ? 'Зняти вибір' : 'Зняти весь вибір'}</ActionButton>
      <strong>Вибрано {picked.size}</strong>
    </div>
    {picked.size > 0 && <p className="account-muted">{[...picked].slice(0, 8).map(id => names.get(id) ?? `#${id}`).join(', ')}
      {picked.size > 8 && ` · ще ${picked.size - 8}`}</p>}
    {notice && <p role="status">{notice}</p>}
    <div className="account-options">
      {rows.slice(current * pageSize, (current + 1) * pageSize).map(account => <label key={account.id} className="account-option">
        <input type="checkbox" checked={picked.has(account.id)} onChange={() => toggle(account.id)} />
        <span>{account.name} · #{account.id}{account.username && ` · @${account.username}`}</span>
        <small>{connectionLabel(account)} · {account.retry_at ? 'Тимчасове обмеження'
          : technicalLabels[technicalState(account)] ?? technicalLabels.unknown} · {workLabels[account.workload ?? 'idle']}</small>
        <AccountStatusBadge status={directory.statuses.get(account.id)} details />
      </label>)}
      {!rows.length && !notice && <p>Акаунтів не знайдено.</p>}
    </div>
    <div className="account-bar">
      {(!parser || rows.length > pageSize) && <><ActionButton type="button" disabled={!current} onClick={() => setPage(current - 1)}>Попередня</ActionButton>
      <span>{rows.length ? current * pageSize + 1 : 0}–{Math.min(rows.length, (current + 1) * pageSize)} із {rows.length}</span>
      <ActionButton type="button" disabled={(current + 1) * pageSize >= rows.length} onClick={() => setPage(current + 1)}>Наступна</ActionButton></>}
      {parser && <ActionButton type="button" onClick={() => dialog.current.close()}>Скасувати</ActionButton>}
      <ActionButton className="account-accent" type="button" disabled={busy} onClick={async () => {
        setBusy(true); setError('')
        try {
          const result = await onConfirm([...picked])
          if (isFailedAction(result)) return result
          dialog.current.close()
        }
        catch (failure) { setError(failure.message); return failedAction(failure) }
        finally { setBusy(false) }
      }}>{parser ? 'Зберегти' : 'Зберегти акаунти'}</ActionButton>
    </div>
    {error && <p role="alert">{error}</p>}
  </dialog>
}
