import { createContext, use, useCallback, useEffect, useRef, useState } from 'react'
import { cancelledAction, invokeAction } from './buttonActions'
import { notify } from './notifications'
import { Toasts } from './NotificationCenter'
import './actionButton.css'

const submitters = new WeakMap()
const Notification = createContext(() => {})
// Стан дії за першим словом напису кнопки: процес → результат, підтверджений backend.
const labels = [
  [/^(зберег|збереж)/i, 'Збереження…', 'Збережено ✓'],
  [/^створ/i, 'Створення…', 'Створено ✓'],
  [/^(додат|додай)/i, 'Додавання…', 'Додано ✓'],
  [/^імпорт/i, 'Імпорт…', 'Імпортовано ✓'],
  [/^експорт/i, 'Експорт…', 'Експортовано ✓'],
  [/^синхрон/i, 'Синхронізація…', 'Синхронізовано ✓'],
  [/^онов/i, 'Оновлення…', 'Оновлено ✓'],
  [/^перевір/i, 'Перевірка…', 'Перевірено ✓'],
  [/^застос/i, 'Застосування…', 'Застосовано ✓'],
  [/^підтверд/i, 'Підтвердження…', 'Підтверджено ✓'],
  [/^признач/i, 'Призначення…', 'Призначено ✓'],
  [/^(запуст|запуск|почат|розпочат|старт)/i, 'Запуск…', 'Запущено ✓'],
  [/^(продовж|віднов)/i, 'Відновлення…', 'Відновлено ✓'],
  [/^(зупин|стоп|аварійна зупинка)/i, 'Зупинення…', 'Зупинено ✓'],
  [/^(пауз|призупин)/i, 'Призупинення…', 'Призупинено ✓'],
  [/^(видал|вилуч)/i, 'Видалення…', 'Видалено ✓'],
  [/^очист/i, 'Очищення…', 'Очищено ✓'],
  [/^скасув/i, 'Скасування…', 'Скасовано ✓'],
  [/^(архів|архівув)/i, 'Архівування…', 'Архівовано ✓'],
  [/^(завантаж|вивантаж|скачат)/i, 'Завантаження…', 'Завантажено ✓'],
  [/^копію/i, 'Копіювання…', 'Скопійовано ✓'],
  [/^(згенер|генер)/i, 'Генерація…', 'Згенеровано ✓'],
  [/^(надісл|надіш|відправ)/i, 'Надсилання…', 'Надіслано ✓'],
  [/^підключ/i, 'Підключення…', 'Підключено ✓'],
  [/^(відключ|від’єдн|від'єдн)/i, 'Відключення…', 'Відключено ✓'],
  [/^увімкн/i, 'Увімкнення…', 'Увімкнено ✓'],
  [/^вимкн/i, 'Вимкнення…', 'Вимкнено ✓'],
  [/^(знайт|шука|пошук)/i, 'Пошук…', 'Пошук завершено ✓'],
  [/^вступ/i, 'Постановка в чергу…', 'У черзі ✓'],
  [/^познач/i, 'Позначення…', 'Позначено ✓'],
  [/^зареєстр/i, 'Реєстрація…', 'Зареєстровано ✓'],
  [/^симул/i, 'Симуляція…', 'Симуляцію завершено ✓'],
  [/^скин/i, 'Скидання…', 'Скинуто ✓'],
  [/^оброб/i, 'Обробка…', 'Оброблено ✓'],
  [/^(повтор)/i, 'Повторення…', 'Виконано ✓'],
  [/^(верн|поверн)/i, 'Повернення…', 'Повернуто ✓'],
  [/^(відхил)/i, 'Відхилення…', 'Відхилено ✓'],
  [/^(погод|схвал)/i, 'Погодження…', 'Погоджено ✓'],
]
const successDuration = 3000
const errorDuration = 7000

const textOf = node => typeof node === 'string' || typeof node === 'number' ? String(node)
  : Array.isArray(node) ? node.map(textOf).join('') : node?.props ? textOf(node.props.children) : ''

// Пояснення для недоступної кнопки, якщо місце виклику не передало власне (disabledReason).
function defaultDisabledReason(label) {
  const text = label.trim().toLowerCase()
  if (/^(попередн|назад|←)/.test(text)) return 'Недоступно: це перша сторінка.'
  if (/^(наступн|далі|→)/.test(text)) return 'Недоступно: це остання сторінка.'
  if (/^(скасувати вибір|зняти)/.test(text)) return 'Недоступно: нічого не вибрано.'
  if (/\(0\)|вибран|позначен/.test(text)) return 'Недоступно: спочатку виберіть елементи у списку.'
  if (/^(зберег|збереж)/.test(text)) return 'Недоступно: немає незбережених змін або не заповнено обов’язкові поля.'
  if (/^(зупин|пауз|призупин)/.test(text)) return 'Недоступно: процес зараз не виконується.'
  if (/^(запуст|почат|відновит|продовж)/.test(text)) return 'Недоступно: процес уже виконується або не виконано умов запуску.'
  return 'Недоступно: заповніть потрібні поля або дочекайтеся завершення поточної операції.'
}

// Дії, що зараз виконуються: дозволяють пояснити недоступність інших кнопок назвою конкретної дії.
const running = []
const busyPattern = /виконується інша операція/
function busyReason(own) {
  const other = [...running].reverse().find(name => name && name !== own)
  return other ? `Зачекайте завершення дії «${other}».` : 'Зачекайте завершення попереднього запиту цього розділу.'
}

const clock = () => new Date().toLocaleTimeString('uk-UA', { hour: '2-digit', minute: '2-digit', second: '2-digit' })

export default function ActionButton({ children, onClick, className = '', disabled, disabledReason, type, title, ...props }) {
  const node = useRef(null)
  const label = useRef('')
  const pending = useRef(false)
  const expiry = useRef(null)
  const mounted = useRef(true)
  const [feedback, setFeedback] = useState(null)
  const [last, setLast] = useState(null)
  const notify = use(Notification)

  function run(handler, event) {
    if (pending.current) {
      event.preventDefault()
      return
    }
    if (!feedback) label.current = props['aria-label'] ?? node.current?.textContent?.trim() ?? ''
    const name = label.current
    const [, progress, success] = labels.find(([pattern]) => pattern.test(name)) ?? [null, 'Виконання…', 'Виконано ✓']
    pending.current = true
    running.push(name)
    const release = () => {
      const index = running.indexOf(name)
      if (index >= 0) running.splice(index, 1)
    }
    const result = invokeAction(handler, event)
    if (!result) {
      pending.current = false
      release()
      return
    }
    clearTimeout(expiry.current)
    setFeedback({ state: 'pending', text: progress })
    result.then(error => {
      pending.current = false
      release()
      if (error === cancelledAction) {
        if (mounted.current) setFeedback(null)
        return
      }
      const state = { state: error ? 'error' : 'success', text: error ? 'Помилка' : success, error, title: name }
      const hidden = !mounted.current || !node.current?.isConnected || node.current.closest('dialog:not([open])')
      // Історія зберігає кожен результат; спливне повідомлення — лише якщо кнопку вже не видно.
      notify({ ...state, toast: Boolean(hidden) })
      if (hidden) return
      setFeedback(state)
      setLast(`${error ? `Помилка: ${error}` : success} · ${clock()}`)
      expiry.current = setTimeout(() => setFeedback(null), error ? errorDuration : successDuration)
    })
  }

  useEffect(() => {
    mounted.current = true
    return () => { mounted.current = false; clearTimeout(expiry.current) }
  }, [])

  const blocked = disabled && feedback?.state !== 'pending'
  const ownName = props['aria-label'] ?? textOf(children)
  const explicit = blocked ? disabledReason : null
  const reason = !blocked ? null : explicit ? (busyPattern.test(explicit) ? busyReason(ownName) : explicit)
    : defaultDisabledReason(ownName)
  return <button {...props} type={type} className={`action-button ${className}`}
    ref={element => {
      node.current = element
      if (element) submitters.set(element, run)
    }}
    title={reason ?? title ?? (last ? `Остання дія: ${last}` : undefined)}
    data-disabled-reason={reason ?? undefined}
    data-disabled-source={blocked ? (explicit ? 'explicit' : 'auto') : undefined}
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
  const record = useCallback(state => notify({
    type: state.state === 'error' ? 'error' : 'success',
    title: state.title || (state.state === 'error' ? 'Дію не виконано' : 'Дію виконано'),
    message: state.error ?? state.text, toast: state.toast,
  }), [])
  return <Notification value={record}>
    {children}
    <Toasts />
  </Notification>
}

export function ActionForm({ onSubmit, ...props }) {
  return <form {...props} onSubmit={onSubmit && (event => {
    const submit = submitters.get(event.nativeEvent.submitter)
    if (submit) submit(onSubmit, event)
    else onSubmit(event)
  })} />
}
