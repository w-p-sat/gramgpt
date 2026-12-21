import { useMemo, useState } from 'react'
import { Search, SlidersHorizontal, Users } from 'lucide-react'
import ActionButton from './ActionButton'
import { AccountStatusBadge, StatusLiveNote } from './AccountStatusBadge'
import { useAccountDirectory } from './accountStatus'
import { matchAccount, workLabels } from './accountStates'
import { Block } from './MailingLayout'
import { button, dateLabel, input } from './mailingData'

const step = 50
const byName = (a, b) => (a.name ?? '').localeCompare(b.name ?? '', 'uk', { numeric: true }) || a.id - b.id

/** Акаунти для розсилки: вибір, пошук, стан і кількість груп кожного акаунта. */
export default function MailingAccounts({ accounts, selected, onChange, counts, onPicker }) {
  const directory = useAccountDirectory()
  const [query, setQuery] = useState('')
  const [chosenOnly, setChosenOnly] = useState(false)
  const [limit, setLimit] = useState(step)
  const chosen = useMemo(() => new Set(selected), [selected])
  const rows = useMemo(() => accounts.filter(account => matchAccount(account, query) && (!chosenOnly || chosen.has(account.id)))
    .sort(byName), [accounts, query, chosenOnly, chosen])
  // Кампанія могла зберегти акаунти, які потім видалили з GramGPT: сервер відхиляє такий список.
  const missing = useMemo(() => {
    const known = new Set(accounts.map(account => account.id))
    return accounts.length ? selected.filter(id => !known.has(id)) : []
  }, [accounts, selected])
  return <Block id="mailing-step-accounts" title="Акаунти для розсилки" Icon={Users} count={selected.length}
    actions={<ActionButton className={button + ' mailing-icon-button'} type="button" title="Фільтри, папки й масовий вибір"
      onClick={onPicker}><SlidersHorizontal aria-hidden="true" className="mailing-inline-icon" />Вибрати акаунти</ActionButton>}>
    <div className="mailing-search"><Search aria-hidden="true" className="mailing-inline-icon" />
      <input className={input} type="search" aria-label="Пошук акаунта за назвою" placeholder="Пошук за назвою" maxLength={120} value={query}
        onChange={event => { setQuery(event.target.value); setLimit(step) }} /></div>
    <div className="mailing-list-tools">
      <span aria-live="polite">Вибрано {selected.length} із {accounts.length}</span>
      <button type="button" className="mailing-text-action" onClick={() => setChosenOnly(value => !value)}>
        {chosenOnly ? 'Показати всі' : 'Лише вибрані'}</button>
      {selected.length > 0 && <button type="button" className="mailing-text-action" onClick={() => onChange([])}>Очистити вибір</button>}
    </div>
    {missing.length > 0 && <div role="alert" className="mailing-list-tools mailing-reason">
      <span>Акаунтів кампанії вже немає у GramGPT: {missing.length} (ID {missing.join(', ')}). Поки вони у списку, кампанія не зберігається.</span>
      <button type="button" className="mailing-text-action" onClick={() => onChange(selected.filter(id => !missing.includes(id)))}>Прибрати з кампанії</button>
    </div>}
    <ul className="mailing-list" aria-label="Акаунти">
      {rows.slice(0, limit).map(account => <li key={account.id} data-selected={chosen.has(account.id) || undefined}>
        <label className="mailing-list-row">
          <input type="checkbox" checked={chosen.has(account.id)}
            onChange={event => onChange(event.target.checked ? [...selected, account.id] : selected.filter(id => id !== account.id))} />
          <span className="mailing-list-main mailing-list-inline"><strong>{account.name}</strong>
            <AccountStatusBadge status={directory.statuses.get(account.id)} compact />
            {account.enabled === false && <span className="mailing-badge mailing-bad">вимкнено</span>}</span>
          <span className="mailing-list-side" title={counts?.[account.id]?.synced_at
            ? `Список груп оновлено ${dateLabel(counts[account.id].synced_at)}` : 'Список груп ще не отримано з Telegram'}>
            груп: {counts?.[account.id]?.groups ?? '—'}</span>
        </label>
      </li>)}
    </ul>
    {!rows.length && <p className="mailing-state">{accounts.length ? 'Акаунтів не знайдено.' : 'Акаунтів ще немає.'}</p>}
    {rows.length > limit && <button type="button" className="mailing-text-action" onClick={() => setLimit(value => value + step)}>
      Показати ще ({rows.length - limit})</button>}
  </Block>
}

/** Вкладка «Стан акаунтів»: фактичні статуси вибраних акаунтів кампанії. */
export function AccountsState({ accounts, selected, counts }) {
  const directory = useAccountDirectory()
  const rows = accounts.filter(account => selected.includes(account.id)).sort(byName)
  return <Block title="Акаунти кампанії" Icon={Users} count={rows.length}>
    <StatusLiveNote directory={directory} />
    {rows.length ? <div className="mailing-scroll mailing-scroll-tall"><table className="mailing-stats-table">
      <thead><tr><th>Акаунт</th><th>Стан</th><th>Зайнятість</th><th>Груп</th><th>Групи оновлено</th></tr></thead>
      <tbody>{rows.map(account => <tr key={account.id}>
        <td><strong>{account.name}</strong>{account.enabled === false && <small className="mailing-bad block">Вимкнено</small>}</td>
        <td><AccountStatusBadge status={directory.statuses.get(account.id)} details /></td>
        <td>{workLabels[account.workload ?? 'idle']}{account.retry_at && <small className="block text-amber-300">до {dateLabel(account.retry_at)}</small>}</td>
        <td>{counts?.[account.id]?.groups ?? '—'}</td>
        <td>{dateLabel(counts?.[account.id]?.synced_at)}</td>
      </tr>)}</tbody>
    </table></div> : <p className="mailing-state">Виберіть акаунти у вкладці «Кампанія».</p>}
  </Block>
}
