import { useEffect, useRef, useState } from 'react'
import { Bell } from 'lucide-react'
import {
  clearNotifications, dismissToast, markNotificationsRead, notificationTypes, toastAction, useNotifications,
} from './notifications'
import ActionButton from './ActionButton'
import './ui.css'

const time = value => new Date(value).toLocaleTimeString('uk-UA', { hour: '2-digit', minute: '2-digit', second: '2-digit' })
const day = value => new Date(value).toLocaleDateString('uk-UA')

function Toast({ item }) {
  const [paused, setPaused] = useState(false)
  useEffect(() => {
    if (paused) return
    const timer = setTimeout(() => dismissToast(item.id), item.duration ?? notificationTypes[item.type].duration)
    return () => clearTimeout(timer)
  }, [item.id, item.at, item.type, item.duration, paused])
  const kind = notificationTypes[item.type]
  const action = toastAction(item.id)
  return <div className="ui-toast" data-type={item.type} role={item.type === 'error' ? 'alert' : 'status'}
    onMouseEnter={() => setPaused(true)} onMouseLeave={() => setPaused(false)}>
    <span className="ui-toast-icon" aria-hidden="true">{kind.icon}</span>
    <div className="ui-toast-body">
      <strong>{item.title || kind.label}{item.count > 1 && <span className="ui-toast-count"> ×{item.count}</span>}</strong>
      {item.message && <p>{item.message}</p>}
      {action && <ActionButton type="button" className="ui-toast-action" onClick={() => {
        dismissToast(item.id)
        return action.run()
      }}>{action.label}</ActionButton>}
    </div>
    <ActionButton type="button" className="ui-toast-close" aria-label="Закрити сповіщення" onClick={() => dismissToast(item.id)}>×</ActionButton>
  </div>
}

export function Toasts() {
  const { toasts } = useNotifications()
  return <div className="ui-toasts" aria-live="polite">{toasts.map(item => <Toast key={item.id} item={item} />)}</div>
}

export function NotificationBell() {
  const { history, unread } = useNotifications()
  const [open, setOpen] = useState(false)
  const [filter, setFilter] = useState('')
  const panel = useRef(null)
  useEffect(() => {
    if (!open) return
    const close = event => { if (!panel.current?.contains(event.target)) setOpen(false) }
    const escape = event => { if (event.key === 'Escape') setOpen(false) }
    document.addEventListener('mousedown', close)
    document.addEventListener('keydown', escape)
    return () => { document.removeEventListener('mousedown', close); document.removeEventListener('keydown', escape) }
  }, [open])
  const items = filter ? history.filter(item => item.type === filter) : history
  return <div className="ui-bell" ref={panel}>
    <ActionButton type="button" className="ui-bell-button" aria-expanded={open} aria-haspopup="dialog"
      aria-label={unread ? `Сповіщення: непрочитаних ${unread}` : 'Сповіщення'}
      onClick={() => { setOpen(value => !value); if (!open && unread) markNotificationsRead() }}>
      <Bell size={17} aria-hidden="true" />
      {unread > 0 && <span className="ui-bell-badge">{unread > 99 ? '99+' : unread}</span>}
    </ActionButton>
    {open && <section className="ui-bell-panel" role="dialog" aria-label="Історія сповіщень">
      <header>
        <strong>Історія сповіщень</strong>
        <select aria-label="Тип сповіщень" value={filter} onChange={event => setFilter(event.target.value)}>
          <option value="">Усі ({history.length})</option>
          {Object.entries(notificationTypes).map(([key, kind]) =>
            <option key={key} value={key}>{kind.label} ({history.filter(item => item.type === key).length})</option>)}
        </select>
        <ActionButton type="button" className="ui-link" disabled={!history.length}
          disabledReason="Недоступно: історія порожня."
          onClick={() => { if (window.confirm('Очистити історію сповіщень? Записи буде видалено лише з цього браузера.')) clearNotifications() }}>
          Очистити</ActionButton>
      </header>
      {items.length ? <ol>{items.map(item => <li key={item.id} data-type={item.type}>
        <span className="ui-toast-icon" aria-hidden="true">{notificationTypes[item.type].icon}</span>
        <div>
          <strong>{item.title || notificationTypes[item.type].label}{item.count > 1 ? ` ×${item.count}` : ''}</strong>
          {item.message && <p>{item.message}</p>}
          <time dateTime={new Date(item.at).toISOString()}>{notificationTypes[item.type].label} · {day(item.at)} {time(item.at)}</time>
        </div>
      </li>)}</ol> : <p className="ui-empty">Сповіщень ще немає. Тут з'являтимуться результати дій, попередження та помилки.</p>}
    </section>}
  </div>
}
