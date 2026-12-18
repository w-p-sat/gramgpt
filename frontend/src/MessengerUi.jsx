import { useEffect, useLayoutEffect, useRef, useState } from 'react'
import { Download, X } from 'lucide-react'
import { avatarTone, initials } from './messengerData'

/** Аватар: кешоване фото з сервера або ініціали. Фото завантажується ліниво. */
export function Avatar({ apiUrl, src, name, id, size, status }) {
  const [broken, setBroken] = useState(false)
  const image = src && !broken
  return <span className="msg-avatar-wrap">
    {image
      ? <img className="msg-avatar" data-size={size} src={`${apiUrl}${src}`} alt="" loading="lazy" decoding="async" onError={() => setBroken(true)} />
      : <span className="msg-avatar" data-size={size} style={{ background: avatarTone(id) }} aria-hidden="true">{initials(name)}</span>}
    {status && <span className="msg-state-dot" data-tone={status} />}
  </span>
}

/** Модальне вікно на <dialog>. Без закриття в очищенні ефекту: у StrictMode ефект виконується двічі. */
export function Modal({ title, onClose, children, footer, size, label, actions }) {
  const ref = useRef(null)
  const closing = useRef(onClose)
  useEffect(() => { closing.current = onClose })
  useEffect(() => {
    const node = ref.current
    if (node && !node.open) node.showModal()
  }, [])
  return <dialog ref={ref} className="ops msg-modal" data-size={size} aria-label={label ?? title}
    onClose={event => { if (!event.currentTarget.open) closing.current?.() }}>
    <header className="msg-modal-head">
      <h3>{title}</h3>
      {actions}
      <button type="button" className="msg-icon" aria-label="Закрити" title="Закрити" onClick={() => ref.current?.close()}><X size={16} /></button>
    </header>
    <div className="msg-modal-body">{children}</div>
    {footer && <footer className="msg-modal-foot">{footer}</footer>}
  </dialog>
}

/** Меню в заданій точці екрана: закривається кліком поза ним, Escape або вибором пункту. */
export function PointMenu({ x, y, onClose, label, children }) {
  const ref = useRef(null)
  const [position, setPosition] = useState({ left: x, top: y })
  useLayoutEffect(() => {
    const node = ref.current
    if (!node) return
    const rect = node.getBoundingClientRect()
    setPosition({ left: Math.max(8, Math.min(x, innerWidth - rect.width - 8)), top: Math.max(8, Math.min(y, innerHeight - rect.height - 8)) })
    node.querySelector('button:not(:disabled)')?.focus()
  }, [x, y])
  useEffect(() => {
    const away = event => { if (!ref.current?.contains(event.target)) onClose() }
    const key = event => { if (event.key === 'Escape') onClose() }
    const timer = setTimeout(() => { addEventListener('mousedown', away); addEventListener('contextmenu', away) })
    addEventListener('keydown', key)
    addEventListener('resize', onClose)
    return () => {
      clearTimeout(timer)
      removeEventListener('mousedown', away); removeEventListener('contextmenu', away)
      removeEventListener('keydown', key); removeEventListener('resize', onClose)
    }
  }, [onClose])
  return <div ref={ref} className="ops msg-menu" role="menu" aria-label={label} style={position}
    onClick={event => { if (event.target.closest('[role=menuitem]:not([data-keep])')) onClose() }}>{children}</div>
}

export function MenuItem({ icon: Icon, children, onClick, disabled, keep }) {
  return <button type="button" role="menuitem" className="msg-menu-item" disabled={disabled} data-keep={keep || undefined}
    onClick={onClick}>{Icon && <Icon size={15} />}{children}</button>
}

/** Спливаюча панель біля кнопки: закривається кліком поза нею або Escape. */
export function Popover({ onClose, className = '', label, children, style }) {
  const ref = useRef(null)
  useEffect(() => {
    const away = event => { if (!ref.current?.contains(event.target) && !event.target.closest?.('[data-popover-toggle]')) onClose() }
    const key = event => { if (event.key === 'Escape') onClose() }
    addEventListener('mousedown', away)
    addEventListener('keydown', key)
    return () => { removeEventListener('mousedown', away); removeEventListener('keydown', key) }
  }, [onClose])
  return <div ref={ref} className={`msg-popover ${className}`} role="dialog" aria-label={label} style={style}>{children}</div>
}

export function Skeleton({ rows = 6, height = 52 }) {
  return <div className="msg-list" aria-busy="true" aria-label="Завантаження">
    {Array.from({ length: rows }, (_, index) => <div key={index} className="msg-skeleton" style={{ height, opacity: 1 - index * 0.1 }} />)}
  </div>
}

export function EmptyState({ icon: Icon, title, children, action }) {
  return <div className="msg-empty" role="status">
    {Icon && <Icon size={34} strokeWidth={1.6} />}
    <strong>{title}</strong>
    {children && <p>{children}</p>}
    {action}
  </div>
}

export function Banner({ tone = 'info', children, action }) {
  return <div className="msg-banner" data-tone={tone} role={tone === 'danger' ? 'alert' : 'status'}>
    <span style={{ flex: 1 }}>{children}</span>{action}
  </div>
}

/** Повноекранний перегляд фото й відео з переходом між елементами стрілками. */
export function MediaViewer({ apiUrl, items, index, onClose, onIndex }) {
  const item = items[index]
  useEffect(() => {
    const key = event => {
      if (event.key === 'Escape') onClose()
      if (event.key === 'ArrowRight' && index < items.length - 1) onIndex(index + 1)
      if (event.key === 'ArrowLeft' && index > 0) onIndex(index - 1)
    }
    addEventListener('keydown', key)
    return () => removeEventListener('keydown', key)
  }, [index, items.length, onClose, onIndex])
  if (!item) return null
  const src = `${apiUrl}${item.url}`
  return <div className="ops msg-viewer" role="dialog" aria-modal="true" aria-label="Перегляд медіа" onClick={event => { if (event.target === event.currentTarget) onClose() }}>
    <header>
      <span>{index + 1} / {items.length}{item.text ? ` · ${item.text.slice(0, 80)}` : ''}</span>
      <button type="button" className="msg-icon" disabled={index === 0} aria-label="Попереднє" onClick={() => onIndex(index - 1)}>‹</button>
      <button type="button" className="msg-icon" disabled={index >= items.length - 1} aria-label="Наступне" onClick={() => onIndex(index + 1)}>›</button>
      <a className="msg-icon" href={src} download aria-label="Зберегти" title="Зберегти"><Download size={16} /></a>
      <button type="button" className="msg-icon" aria-label="Закрити перегляд" onClick={onClose}><X size={16} /></button>
    </header>
    <div className="msg-viewer-stage" onClick={event => { if (event.target === event.currentTarget) onClose() }}>
      {item.media_kind === 'video' || item.media_kind === 'round'
        ? <video src={src} controls autoPlay />
        : <img src={src} alt={item.text || 'Фото'} />}
    </div>
  </div>
}

export function Toasts({ items, onOpen, onDismiss }) {
  if (!items.length) return null
  return <div className="ops msg-toasts" aria-live="polite">
    {items.map(item => <div key={item.key} className="msg-toast" role="status" onClick={() => { onOpen(item); onDismiss(item.key) }}>
      <strong>{item.title}</strong><span>{item.text}</span>
    </div>)}
  </div>
}
