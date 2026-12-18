import { useMemo, useState } from 'react'
import { PanelLeftClose, PanelLeftOpen, Users } from 'lucide-react'
import { Avatar, EmptyState, Skeleton } from './MessengerUi'
import { accountStatusText, plural } from './messengerData'

const sorts = [['unread', 'Непрочитані'], ['name', 'Назва'], ['unanswered', 'Без відповіді'], ['status', 'Статус']]
const statusOrder = { connected: 0, restricted: 1, error: 2, unauthorized: 3, disconnected: 4, disabled: 5 }

export default function MessengerAccounts({ apiUrl, accounts, selected, onSelect, collapsed, onCollapse, totals }) {
  const [search, setSearch] = useState('')
  const [sort, setSort] = useState('unread')
  const rows = useMemo(() => {
    const needle = search.trim().toLowerCase().replace(/^@/, '')
    const list = (accounts ?? []).filter(row => !needle || `${row.name} ${row.username ?? ''}`.toLowerCase().includes(needle))
    const by = {
      unread: (a, b) => b.unread - a.unread || a.name.localeCompare(b.name, 'uk'),
      unanswered: (a, b) => b.unanswered - a.unanswered || a.name.localeCompare(b.name, 'uk'),
      name: (a, b) => a.name.localeCompare(b.name, 'uk'),
      status: (a, b) => (statusOrder[a.status] ?? 9) - (statusOrder[b.status] ?? 9) || a.name.localeCompare(b.name, 'uk'),
    }[sort]
    return [...list].sort(by)
  }, [accounts, search, sort])
  return <aside className="msg-panel msg-accounts" aria-label="Telegram-акаунти">
    <div className="msg-panel-head">
      <h2>Акаунти</h2>
      <button type="button" className="msg-icon msg-icon-plain" aria-label={collapsed ? 'Розгорнути панель акаунтів' : 'Згорнути панель акаунтів'}
        title={collapsed ? 'Розгорнути' : 'Згорнути'} onClick={onCollapse}>{collapsed ? <PanelLeftOpen size={17} /> : <PanelLeftClose size={17} />}</button>
    </div>
    <div className="msg-accounts-tools">
      <input className="msg-search" type="search" aria-label="Пошук акаунтів" placeholder="Пошук акаунтів" value={search} onChange={event => setSearch(event.target.value)} />
      <select aria-label="Сортування акаунтів" value={sort} onChange={event => setSort(event.target.value)}>
        {sorts.map(([value, label]) => <option key={value} value={value}>{label}</option>)}
      </select>
    </div>
    <div className="msg-scroll">
      {accounts === null ? <div style={{ padding: 8 }}><Skeleton rows={5} height={46} /></div> : <div className="msg-accounts-list">
        <button type="button" className="msg-account" aria-pressed={selected === null} title="Усі акаунти" onClick={() => onSelect(null)}>
          <span className="msg-avatar-wrap"><span className="msg-avatar" aria-hidden="true"><Users size={17} /></span></span>
          <span style={{ minWidth: 0 }}><span className="msg-account-name">Усі акаунти</span>
            <span className="msg-account-sub">{plural(accounts.length, ['акаунт', 'акаунти', 'акаунтів'])}</span></span>
          <span className="msg-account-counts">{totals?.unread > 0 && <span className="msg-count">{totals.unread}</span>}</span>
        </button>
        {rows.map(row => {
          const [label, tone] = accountStatusText[row.status] ?? [row.status, 'muted']
          return <button key={row.id} type="button" className="msg-account" aria-pressed={selected === row.id}
            title={`${row.name} · ${label}${row.error_text ? ` — ${row.error_text}` : ''}`} onClick={() => onSelect(row.id)}>
            <Avatar apiUrl={apiUrl} src={row.avatar} name={row.name} id={row.id} status={tone} />
            <span style={{ minWidth: 0 }}>
              <span className="msg-account-name">{row.name}</span>
              <span className="msg-account-sub">{row.username ? `@${row.username}` : 'без username'} · {label}</span>
            </span>
            <span className="msg-account-counts">
              {row.unread > 0 && <span className="msg-count" title="Непрочитані">{row.unread}</span>}
              {row.unanswered > 0 && <span className="msg-count" data-tone="warn" title="Без відповіді">{row.unanswered}</span>}
            </span>
          </button>
        })}
        {!rows.length && accounts.length > 0 && <EmptyState title="Акаунтів не знайдено">Змініть пошуковий запит.</EmptyState>}
      </div>}
    </div>
  </aside>
}
