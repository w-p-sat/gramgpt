// Правила складання профілю на клієнті — ті самі, що в backend/account_profiles.py (compose_about, plan_changes).
// Потрібні для живого перегляду й перевірки довжини до звернення до Telegram; остаточно перевіряє сервер.

export const ABOUT_LIMIT = 70
export const PREMIUM_ABOUT_LIMIT = 140
export const NAME_LIMIT = 64
export const modes = [['replace', 'Замінити опис'], ['append', 'Додати до опису'], ['link_only', 'Змінити посилання']]

const channelInput = /^(?:(?:https?:\/\/)?(?:www\.)?t\.me\/|@)?([A-Za-z][A-Za-z0-9_]{3,31}|\+[A-Za-z0-9_-]{8,64})\/?$/i

/** Довжина в одиницях UTF-16, як рахує Telegram (емодзі-прапор 🇪🇺 = 4). */
export const utf16 = text => [...(text ?? '')].reduce((sum, char) => sum + (char.codePointAt(0) > 0xffff ? 2 : 1), 0)

/** https://t.me/назва | t.me/назва | @назва -> https://t.me/назва; null — порожньо; false — некоректно. */
export function normalizeChannel(value) {
  const text = (value ?? '').trim()
  if (!text) return null
  const match = channelInput.exec(text)
  if (!match || (text.startsWith('@') && match[1].startsWith('+'))) return false
  return `https://t.me/${match[1]}`
}

const joinLines = (...parts) => parts.filter(Boolean).join('\n')

/** Новий опис для поточного (before) або { reason } без змін / з помилкою. Ніколи не обрізає текст. */
export function composeAbout(form, before, override) {
  const text = (override ?? form.about ?? '').trim()
  const normalized = normalizeChannel(form.channel_url)
  const url = normalized || null
  const current = before ?? ''
  if (form.mode === 'link_only') {
    const old = normalizeChannel(form.old_url) || null
    if (!url || !old) return { reason: 'no_changes' }
    if (current.includes(old)) return { after: current.split(old).join(url) }
    return { reason: current.includes(url) ? 'no_changes' : 'old_link_missing' }
  }
  const link = form.link_append ? url : null
  if (form.mode === 'append') {
    let additions = [text, link].filter(part => part && !current.includes(part))
    if (text && link && text.includes(link)) additions = additions.filter(part => part !== link)
    return additions.length ? { after: joinLines(current.trimEnd(), ...additions) } : { reason: 'no_changes' }
  }
  if (!text && !link) return form.clear_about && current ? { after: '' } : { reason: 'no_changes' }
  return { after: !link || text.includes(link) ? text : joinLines(text, link) }
}

/** Чи змінює форма відповідне поле (порожнє значення нічого не стирає). */
export function fieldFlags(form) {
  const url = normalizeChannel(form.channel_url)
  const about = form.mode === 'link_only' ? Boolean(url && normalizeChannel(form.old_url))
    : Boolean(form.about.trim() || (url && form.link_append) || form.clear_about)
  return {
    about, first_name: Boolean(form.first_name.trim()),
    last_name: Boolean(form.last_name.trim() || form.clear_last_name),
    photo: Boolean(form.photo_id),
  }
}

/** Результуючий профіль одного акаунта: поля, довжини й помилки — для перегляду й перевірки. */
export function planAccount(form, accountId, cached) {
  const override = form.overrides?.[accountId]
  const custom = override?.mode === 'custom' ? override : null
  const flags = fieldFlags(form)
  const current = cached ?? null
  const premium = current?.premium ?? null
  const limit = premium ? PREMIUM_ABOUT_LIMIT : ABOUT_LIMIT
  const result = {
    first_name: current?.first_name ?? '', last_name: current?.last_name ?? '', about: current?.about ?? '',
    username: current?.username ?? null, premium, limit, known: Boolean(current), changes: [], problems: [], notes: [],
  }
  if (override?.mode === 'skip') { result.skip = true; return result }
  if (flags.about || custom?.about) {
    const composed = composeAbout(form, current?.about ?? '', custom?.about?.trim() ? custom.about : undefined)
    if (composed.reason === 'old_link_missing') result.problems.push({ field: 'about', code: 'old_link_missing' })
    else if (composed.after !== undefined && composed.after !== (current?.about ?? null)) {
      result.about = composed.after
      result.changes.push('about')
    }
  }
  result.length = utf16(result.about)
  if (result.changes.includes('about') && result.length > limit) {
    result.problems.push({ field: 'about', code: 'about_too_long', over: result.length - limit })
  }
  for (const field of ['first_name', 'last_name']) {
    const value = (custom?.[field]?.trim() || form[field].trim())
    if (!value && !(field === 'last_name' && form.clear_last_name)) continue
    if (utf16(value) > NAME_LIMIT) result.problems.push({ field, code: 'name_too_long' })
    if (value !== (current?.[field] ?? null)) { result[field] = value; result.changes.push(field) }
  }
  if (flags.photo) result.changes.push('photo')
  return result
}

/** Специфікація для сервера (ті самі прапорці, що в ProfileSpec). */
export function specFrom(form, selected) {
  const flags = fieldFlags(form)
  const exceptions = {}
  for (const id of selected) {
    const item = form.overrides?.[id]
    if (!item || item.mode === 'common') continue
    if (item.mode === 'skip') { exceptions[id] = { skip: true }; continue }
    const clean = {}
    for (const key of ['about', 'first_name', 'last_name']) if (item[key]?.trim()) clean[key] = item[key]
    if (Object.keys(clean).length) exceptions[id] = clean
  }
  const custom = Object.values(exceptions)
  const url = normalizeChannel(form.channel_url)
  return {
    mode: form.mode, change_about: flags.about || custom.some(item => item.about), about: form.about,
    clear_about: form.clear_about, channel_url: url || null, link_append: form.link_append,
    old_url: normalizeChannel(form.old_url) || null,
    change_first_name: flags.first_name || custom.some(item => item.first_name), first_name: form.first_name,
    change_last_name: flags.last_name || custom.some(item => item.last_name), last_name: form.last_name,
    clear_last_name: form.clear_last_name, change_photo: flags.photo, photo_id: form.photo_id || null, exceptions,
  }
}

/** Частини тексту з посиланнями для перегляду (без HTML: React екранує текст сам). */
export function linkParts(text) {
  const parts = []
  const pattern = /(https?:\/\/[^\s]+|t\.me\/[^\s]+|@[A-Za-z][A-Za-z0-9_]{3,31})/g
  let last = 0
  for (const match of (text ?? '').matchAll(pattern)) {
    if (match.index > last) parts.push({ text: text.slice(last, match.index) })
    parts.push({ text: match[0], link: true })
    last = match.index + match[0].length
  }
  if (last < (text ?? '').length) parts.push({ text: text.slice(last) })
  return parts
}
