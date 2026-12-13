// Перевірка полів до надсилання запиту: повідомлення показуються біля полів, фокус переходить до першої помилки.

/** rules: [[поле, умова_помилки, повідомлення], ...] → { поле: повідомлення } (перше повідомлення для поля). */
export function validate(rules) {
  const errors = {}
  for (const [field, failed, message] of rules) {
    if (failed && !errors[field]) errors[field] = message
  }
  return errors
}

export const hasErrors = errors => Object.keys(errors).length > 0

/** Атрибути поля: aria-invalid і зв’язок із текстом помилки. */
export function fieldProps(errors, field, prefix = 'field') {
  const error = errors?.[field]
  return error ? { 'aria-invalid': true, 'aria-describedby': `${prefix}-${field}-error`, 'data-field': field }
    : { 'data-field': field }
}

/** Переводить фокус на перше поле з помилкою в межах root (або документа). */
export function focusFirstInvalid(root) {
  requestAnimationFrame(() => {
    const node = (root ?? document).querySelector('[aria-invalid="true"]')
    node?.scrollIntoView({ block: 'center', behavior: 'smooth' })
    node?.focus({ preventScroll: true })
  })
}

export const summary = errors => `Перевірте поля: ${Object.values(errors).join(' ')}`

export const isPositiveInteger = (value, { min = 1, max = Number.MAX_SAFE_INTEGER } = {}) => {
  const number = Number(value)
  return String(value).trim() !== '' && Number.isInteger(number) && number >= min && number <= max
}
export const isPhone = value => /^\+?\d[\d\s()-]{6,18}\d$/.test(String(value).trim())
export const isUrl = value => {
  try { return ['http:', 'https:'].includes(new URL(String(value).trim()).protocol) } catch { return false }
}
export const isTelegramName = value => /^(?:https?:\/\/)?(?:t\.me\/)?@?[A-Za-z][A-Za-z0-9_]{3,31}\/?$/.test(String(value).trim())
