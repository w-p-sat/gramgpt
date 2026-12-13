// Єдиний словник станів процесів GramGPT: значок і текст, колір лише доповнює.
export const processStates = {
  idle: { label: 'Не запущено', icon: '○', tone: 'muted' },
  queued: { label: 'У черзі', icon: '…', tone: 'info' },
  running: { label: 'Виконується', icon: '●', tone: 'active' },
  paused: { label: 'Призупинено', icon: '❚❚', tone: 'warn' },
  waiting: { label: 'Очікує', icon: '◷', tone: 'info' },
  stopped: { label: 'Зупинено', icon: '■', tone: 'muted' },
  finished: { label: 'Завершено', icon: '✓', tone: 'ok' },
  partial: { label: 'Завершено з помилками', icon: '!', tone: 'warn' },
  action: { label: 'Потрібна дія користувача', icon: '!', tone: 'warn' },
  failed: { label: 'Помилка', icon: '×', tone: 'bad' },
  unavailable: { label: 'Недоступно', icon: '⊘', tone: 'muted' },
  enabled: { label: 'Увімкнено', icon: '✓', tone: 'ok' },
  disabled: { label: 'Вимкнено', icon: '○', tone: 'muted' },
}

export const saveStates = {
  dirty: 'Є незбережені зміни',
  saving: 'Збереження…',
  saved: 'Усі зміни збережено ✓',
  error: 'Помилка збереження',
  draft: 'Чернетку збережено в браузері',
  restored: 'Відновлено незбережену чернетку',
  manual: 'Є зміни, які потрібно підтвердити кнопкою',
}

export const timeLabel = value => value ? new Date(value).toLocaleTimeString('uk-UA', { hour: '2-digit', minute: '2-digit' }) : ''

/** Показує щойно створений запис: прокручує до нього, переводить фокус і тимчасово підсвічує. */
export function revealCreated(selector, { attempts = 20 } = {}) {
  let left = attempts
  const tick = () => {
    const node = typeof selector === 'string' ? document.querySelector(selector) : selector
    if (!node) {
      if (--left > 0) requestAnimationFrame(tick)
      return
    }
    node.scrollIntoView({ block: 'center', behavior: 'smooth' })
    if (!node.matches('a, button, input, select, textarea, summary, [tabindex]')) node.setAttribute('tabindex', '-1')
    node.focus({ preventScroll: true })
    node.classList.remove('ui-created')
    void node.offsetWidth
    node.classList.add('ui-created')
    setTimeout(() => node.classList.remove('ui-created'), 2600)
  }
  requestAnimationFrame(tick)
}

/** Перша актуальна причина недоступності: why([[умова, 'пояснення'], ...]). */
export const why = pairs => pairs.find(([condition]) => condition)?.[1]
