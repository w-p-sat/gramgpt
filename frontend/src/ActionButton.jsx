import { createContext, use, useCallback, useEffect, useRef, useState } from 'react'
import { cancelledAction, invokeAction } from './buttonActions'
import './actionButton.css'

const submitters = new WeakMap()
const Notification = createContext(() => {})
const labels = [
  [/^(запуст|запуск|почат|розпочат|старт|продовж|віднов)/i, 'Запуск...', 'Запущено'],
  [/^(зупин|стоп|аварійна зупинка)/i, 'Зупинення...', 'Зупинено'],
  [/^(зберег|збереж|застос|додат|створ|підтверд|імпорту)/i, 'Збереження...', 'Збережено'],
  [/^(онов|синхрон|перевір)/i, 'Оновлення...', 'Оновлено'],
  [/^(пауз|призупин)/i, 'Призупинення...', 'Призупинено'],
  [/^(видал|вилуч|очист)/i, 'Видалення...', 'Видалено'],
  [/^(експорт|вивантаж|завантаж|скачат)/i, 'Завантаження...', 'Завантажено'],
  [/^копію/i, 'Копіювання...', 'Скопійовано'],
]

export default function ActionButton({ children, onClick, className = '', disabled, type, ...props }) {
  const node = useRef(null)
  const label = useRef('')
  const pending = useRef(false)
  const expiry = useRef(null)
  const mounted = useRef(true)
  const [feedback, setFeedback] = useState(null)
  const notify = use(Notification)

  function run(handler, event) {
    if (pending.current) {
      event.preventDefault()
      return
    }
    if (!feedback) label.current = props['aria-label'] ?? node.current?.textContent?.trim() ?? ''
    const title = label.current
    const [, progress, success] = labels.find(([pattern]) => pattern.test(title)) ?? [null, 'Виконання...', 'Готово']
    pending.current = true
    const result = invokeAction(handler, event)
    if (!result) {
      pending.current = false
      return
    }
    clearTimeout(expiry.current)
    setFeedback({ state: 'pending', text: progress })
    result.then(error => {
      pending.current = false
      if (error === cancelledAction) {
        if (mounted.current) setFeedback(null)
        return
      }
      const state = { state: error ? 'error' : 'success', text: error ? 'Помилка' : success, error }
      if (!mounted.current || !node.current?.isConnected || node.current.closest('dialog:not([open])')) {
        notify(state)
        return
      }
      setFeedback(state)
      expiry.current = setTimeout(() => setFeedback(null), 3000)
    })
  }

  useEffect(() => {
    mounted.current = true
    return () => { mounted.current = false; clearTimeout(expiry.current) }
  }, [])

  return <button {...props} type={type} className={`action-button ${className}`}
    ref={element => {
      node.current = element
      if (element) submitters.set(element, run)
    }}
    disabled={disabled || feedback?.state === 'pending'} aria-busy={feedback?.state === 'pending' || undefined}
    aria-label={feedback && props['aria-label'] ? feedback.text : props['aria-label']}
    data-action-state={feedback?.state}
    onClick={onClick && (event => run(onClick, event))}>
    {feedback ? <span className="action-button-feedback" role={feedback.error ? 'alert' : 'status'}>
      {feedback.state === 'pending' && <span className="action-button-spinner" aria-hidden="true" />}
      {feedback.text}
      {feedback.error && <small className="action-button-error">{feedback.error}</small>}
    </span> : children}
  </button>
}

export function ActionNotifications({ children }) {
  const [notice, setNotice] = useState(null)
  const expiry = useRef(null)
  useEffect(() => () => clearTimeout(expiry.current), [])
  const notify = useCallback(state => {
    clearTimeout(expiry.current)
    setNotice(state)
    expiry.current = setTimeout(() => setNotice(null), 3000)
  }, [])
  return <Notification value={notify}>
    {children}
    {notice && <div className="action-button-notice" data-action-state={notice.state}
      role={notice.error ? 'alert' : 'status'}>{notice.error ?? notice.text}</div>}
  </Notification>
}

export function ActionForm({ onSubmit, ...props }) {
  return <form {...props} onSubmit={onSubmit && (event => {
    const submit = submitters.get(event.nativeEvent.submitter)
    if (submit) submit(onSubmit, event)
    else onSubmit(event)
  })} />
}
