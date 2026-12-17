import { useEffect, useMemo, useRef, useState } from 'react'
import { actionFetch, failedAction } from './buttonActions'
import ActionButton from './ActionButton'
import { Badge, Card, Field, Segmented, Switch } from './OpsUi'
import ProfilePreviewCard from './ProfilePreviewCard'
import { ABOUT_LIMIT, modes, normalizeChannel, planAccount, utf16 } from './profileCompose'

const photoTypes = { jpeg: 'image/jpeg', png: 'image/png', webp: 'image/webp' }

/** Тип файлу за вмістом, а не за розширенням. */
async function sniff(file) {
  const head = new Uint8Array(await file.slice(0, 12).arrayBuffer())
  if (head[0] === 0xff && head[1] === 0xd8 && head[2] === 0xff) return 'jpeg'
  if (head[0] === 0x89 && head[1] === 0x50 && head[2] === 0x4e && head[3] === 0x47) return 'png'
  const text = String.fromCharCode(...head)
  if (text.startsWith('RIFF') && text.slice(8, 12) === 'WEBP') return 'webp'
  return null
}

function loadImage(url) {
  return new Promise((resolve, reject) => {
    const image = new Image()
    image.onload = () => resolve(image)
    image.onerror = () => reject(new Error('Не вдалося прочитати зображення.'))
    image.src = url
  })
}

/** Квадратне обрізання по центру й перетворення WEBP на JPEG у браузері (Telegram приймає JPEG/PNG). */
async function prepare(file, kind, square) {
  if (kind !== 'webp' && !square) return { blob: file, type: photoTypes[kind] }
  const url = URL.createObjectURL(file)
  try {
    const image = await loadImage(url)
    const side = square ? Math.min(image.naturalWidth, image.naturalHeight) : null
    const width = Math.min(1280, side ?? image.naturalWidth)
    const height = Math.min(1280, side ?? image.naturalHeight)
    const canvas = document.createElement('canvas')
    canvas.width = width
    canvas.height = side ? width : Math.round(height * (width / (side ?? image.naturalWidth)))
    const context = canvas.getContext('2d')
    if (side) {
      context.drawImage(image, (image.naturalWidth - side) / 2, (image.naturalHeight - side) / 2, side, side, 0, 0, width, width)
    } else {
      context.drawImage(image, 0, 0, canvas.width, canvas.height)
    }
    const blob = await new Promise(resolve => canvas.toBlob(resolve, 'image/jpeg', 0.92))
    return { blob, type: 'image/jpeg' }
  } finally { URL.revokeObjectURL(url) }
}

function PhotoCard({ apiUrl, form, update, preview, setPreview }) {
  const input = useRef(null)
  const [message, setMessage] = useState({ text: '', tone: '' })
  const [over, setOver] = useState(false)
  const [square, setSquare] = useState(true)
  async function accept(file) {
    setMessage({ text: '', tone: '' })
    if (!file) return
    const kind = await sniff(file)
    if (!kind) { setMessage({ text: 'Підтримуються JPG, JPEG, PNG і WEBP (перевіряється вміст файлу).', tone: 'danger' }); return }
    try {
      const { blob, type } = await prepare(file, kind, square)
      if (blob.size > 5 * 1024 * 1024) { setMessage({ text: 'Фото більше за 5 МБ.', tone: 'danger' }); return }
      const response = await actionFetch(`${apiUrl}/api/account-profiles/photos`, { method: 'POST', headers: { 'Content-Type': type }, body: blob })
      const data = await response.json().catch(() => null)
      if (!response.ok) { setMessage({ text: data?.detail ?? 'Не вдалося завантажити фото.', tone: 'danger' }); return }
      setPreview(URL.createObjectURL(blob))
      update({ photo_id: data.id })
      setMessage({ text: `Фото перевірено: ${data.width}×${data.height}, ${Math.round(data.bytes / 1024)} КБ${kind === 'webp' ? ' (WEBP перетворено на JPEG)' : ''}.`, tone: 'ok' })
    } catch (error) { setMessage({ text: error.message, tone: 'danger' }) }
  }
  const src = preview ?? (form.photo_id ? `${apiUrl}/api/account-profiles/photos/${form.photo_id}` : null)
  return <Card title="Фото профілю" subtitle="Необов’язково. Нове фото додається поверх наявних — старі фото не видаляються.">
    <div className={`pe-drop ${over ? 'pe-drop-over' : ''}`} onDragOver={event => { event.preventDefault(); setOver(true) }}
      onDragLeave={() => setOver(false)} onDrop={event => { event.preventDefault(); setOver(false); accept(event.dataTransfer.files?.[0]) }}>
      {src ? <img className="pe-photo-large" src={src} alt="Нове фото профілю" /> : <span className="pe-photo-large pe-photo-empty" aria-hidden="true">+</span>}
      <div className="ops-stack">
        <p className="ops-help">Перетягніть фото сюди або виберіть файл. JPG, JPEG, PNG, WEBP · до 5 МБ · щонайменше 160×160.</p>
        <div className="ops-row">
          <input ref={input} type="file" accept="image/jpeg,image/png,image/webp" hidden aria-label="Файл фото профілю"
            onChange={event => { accept(event.target.files?.[0]); event.target.value = '' }} />
          <button type="button" className="ops-btn" onClick={() => input.current.click()}>{form.photo_id ? 'Замінити' : 'Завантажити фото'}</button>
          {form.photo_id && <button type="button" className="ops-btn ops-btn-ghost" onClick={() => { update({ photo_id: null }); setPreview(null); setMessage({ text: 'Зміну фото скасовано.', tone: '' }) }}>Скасувати зміну</button>}
        </div>
        <Switch label="Обрізати до квадрата" hint="По центру, як круглий аватар у Telegram" checked={square} onChange={setSquare} />
      </div>
    </div>
    {message.text && <p className={message.tone === 'danger' ? 'ops-error-text' : 'ops-help'} role="status">{message.text}</p>}
  </Card>
}

function Templates({ request, form, setForm }) {
  const [templates, setTemplates] = useState([])
  const [revision, setRevision] = useState(0)
  const [chosen, setChosen] = useState('')
  const [name, setName] = useState('')
  useEffect(() => { request('account-profiles/templates').then(setTemplates).catch(() => {}) }, [request, revision])
  const current = templates.find(item => String(item.id) === chosen)
  const body = title => ({
    name: title, about: form.about, channel_url: normalizeChannel(form.channel_url) || null, first_name: form.first_name || null,
    last_name: form.last_name || null, photo_id: form.photo_id || null, mode: form.mode, link_append: form.link_append,
  })
  const save = async (path, method, payload, done) => {
    try { const row = await request(path, method, payload); setRevision(value => value + 1); done?.(row) }
    catch (error) { return failedAction(error) }
  }
  return <details className="ops-fold">
    <summary>Шаблони оформлення <span className="ops-count">{templates.length}</span></summary>
    <div className="ops-fold-body">
      <p className="ops-help">Шаблон заповнює поля форми; текст після завантаження можна змінювати. Без шаблону BIO вводиться напряму.</p>
      <div className="pe-template-grid">
        <Field label="Шаблон">
          <select className="ops-select" value={chosen} onChange={event => { setChosen(event.target.value); setName(templates.find(item => String(item.id) === event.target.value)?.name ?? '') }}>
            <option value="">Виберіть шаблон…</option>
            {templates.map(item => <option key={item.id} value={item.id}>{item.name}</option>)}
          </select>
        </Field>
        <Field label="Назва шаблону">
          <input className="ops-input" value={name} maxLength={100} placeholder="Наприклад: Рекрутер ЄС" onChange={event => setName(event.target.value)} />
        </Field>
      </div>
      <div className="ops-row">
        <button type="button" className="ops-btn" disabled={!current} onClick={() => setForm(previous => ({
          ...previous, about: current.about ?? '', channel_url: current.channel_url ?? '', first_name: current.first_name ?? '',
          last_name: current.last_name ?? '', photo_id: current.photo_id ?? previous.photo_id, mode: current.mode ?? 'replace',
          link_append: current.link_append ?? true }))}>Вибрати шаблон</button>
        <ActionButton type="button" className="ops-btn" disabled={!name.trim() || templates.some(item => item.name === name.trim())}
          disabledReason="Вкажіть нову назву шаблону." onClick={() => save('account-profiles/templates', 'POST', body(name.trim()), row => setChosen(String(row.id)))}>Створити шаблон</ActionButton>
        <ActionButton type="button" className="ops-btn" disabled={!current || !name.trim()} disabledReason="Виберіть шаблон."
          onClick={() => save(`account-profiles/templates/${current.id}`, 'PUT', body(name.trim()))}>Зберегти поточне оформлення</ActionButton>
        <ActionButton type="button" className="ops-btn" disabled={!current} disabledReason="Виберіть шаблон."
          onClick={() => save('account-profiles/templates', 'POST', { ...body(`${current.name} (копія)`), about: current.about,
            channel_url: current.channel_url, first_name: current.first_name, last_name: current.last_name, photo_id: current.photo_id,
            mode: current.mode, link_append: current.link_append }, row => { setChosen(String(row.id)); setName(row.name) })}>Дублювати шаблон</ActionButton>
        <ActionButton type="button" className="ops-btn ops-btn-danger" disabled={!current} disabledReason="Виберіть шаблон." onClick={async () => {
          if (!window.confirm(`Видалити шаблон «${current.name}»?`)) return
          try { await request(`account-profiles/templates/${current.id}`, 'DELETE'); setChosen(''); setName(''); setRevision(value => value + 1) }
          catch (error) { return failedAction(error) }
        }}>Видалити шаблон</ActionButton>
      </div>
      <p className="ops-help">«Редагувати шаблон»: виберіть його, змініть поля форми й назву, потім натисніть «Зберегти поточне оформлення».</p>
    </div>
  </details>
}

const overrideModes = [['common', 'Загальні налаштування'], ['custom', 'Індивідуальне оформлення'], ['skip', 'Не змінювати']]

function Overrides({ selected, accounts, form, setForm }) {
  const overrides = form.overrides ?? {}
  const custom = selected.filter(id => overrides[id]?.mode && overrides[id].mode !== 'common').length
  const set = (id, patch) => setForm(previous => ({ ...previous, overrides: { ...previous.overrides, [id]: { ...(previous.overrides?.[id] ?? {}), ...patch } } }))
  return <details className="ops-fold">
    <summary>Індивідуальні налаштування <span className="ops-count">{custom}</span></summary>
    <div className="ops-fold-body">
      {!selected.length && <p className="ops-help">Спершу виберіть акаунти.</p>}
      {selected.map(id => {
        const item = overrides[id] ?? {}
        const mode = item.mode ?? 'common'
        return <div key={id} className="pe-override" data-mode={mode}>
          <div className="ops-row ops-row-between">
            <strong>{accounts.get(id)?.name ?? `#${id}`}</strong>
            <div className="ops-row">
              <Segmented label={`Оформлення ${accounts.get(id)?.name ?? id}`} options={overrideModes} value={mode} onChange={value => set(id, { mode: value })} />
              {mode !== 'common' && <button type="button" className="ops-btn ops-btn-small ops-btn-ghost" onClick={() => set(id, { mode: 'common' })}>Повернути до загальних налаштувань</button>}
            </div>
          </div>
          {mode === 'custom' && <div className="ops-stack">
            <Field label="Власний опис (BIO)" help="Порожнє поле — використовується загальний текст.">
              <textarea className="ops-textarea pe-override-bio" rows={3} value={item.about ?? ''} onChange={event => set(id, { about: event.target.value })}
                placeholder="Індивідуальний текст для цього акаунта…" />
            </Field>
            <div className="ops-grid-2">
              <Field label="Ім'я"><input className="ops-input" value={item.first_name ?? ''} placeholder="Як у загальних налаштуваннях" onChange={event => set(id, { first_name: event.target.value })} /></Field>
              <Field label="Прізвище"><input className="ops-input" value={item.last_name ?? ''} placeholder="Як у загальних налаштуваннях" onChange={event => set(id, { last_name: event.target.value })} /></Field>
            </div>
          </div>}
        </div>
      })}
    </div>
  </details>
}

export default function ProfileDesign({ apiUrl, request, form, setForm, selected, accounts, cache, photoPreview, setPhotoPreview }) {
  const update = patch => setForm(previous => ({ ...previous, ...patch }))
  const [previewId, setPreviewId] = useState(null)
  const shownId = selected.includes(previewId) ? previewId : selected[0] ?? null
  const plans = useMemo(() => new Map(selected.map(id => [id, planAccount(form, id, cache[id])])), [form, selected, cache])
  const shown = shownId ? plans.get(shownId) : planAccount(form, 0, null)
  const urlState = normalizeChannel(form.channel_url)
  const oldState = normalizeChannel(form.old_url)
  const tooLong = [...plans.values()].filter(plan => plan.problems.some(problem => problem.code === 'about_too_long'))
  const over = Math.max(0, ...tooLong.map(plan => plan.problems.find(problem => problem.code === 'about_too_long').over))
  const missingOld = [...plans.values()].filter(plan => plan.problems.some(problem => problem.code === 'old_link_missing')).length
  const unknown = [...plans.values()].filter(plan => !plan.known).length
  const length = shown?.changes.includes('about') ? utf16(shown.about) : utf16(planAccount({ ...form, mode: form.mode === 'link_only' ? 'replace' : form.mode }, 0, null).about)
  const limit = shown?.limit ?? ABOUT_LIMIT
  return <div className="ops-split ops-split-60">
    <div className="ops-stack">
      <Card title="Про себе (BIO)" subtitle="Головне поле оформлення. Текст з’явиться в розділі «Про себе» кожного вибраного акаунта." className="pe-bio-card">
        <Segmented label="Режим опису" options={modes} value={form.mode} onChange={mode => update({ mode })} full />
        {form.mode !== 'link_only' ? <>
          <Field htmlFor="pe-bio" label={form.mode === 'append' ? 'Текст, який буде додано в кінці наявного опису' : 'Новий текст опису'}>
            <textarea id="pe-bio" className="ops-textarea pe-bio" value={form.about} maxLength={400}
              aria-invalid={tooLong.length > 0} aria-describedby="pe-bio-counter"
              placeholder="Напишіть текст, який буде відображатися в розділі «Про себе» вашого Telegram-профілю..."
              onChange={event => update({ about: event.target.value })} />
          </Field>
          <div className="pe-counter-row">
            <span className="ops-help">{form.mode === 'append' ? 'Наявний опис зберігається; повтори не додаються.' : 'Поточний опис буде замінено.'}</span>
            <span id="pe-bio-counter" className="pe-counter" data-over={length > limit || undefined}>{length} / {limit}</span>
          </div>
          {tooLong.length > 0 && <p className="ops-error-text" role="alert">Перевищено ліміт на {over} символ{over === 1 ? '' : 'ів'} для {tooLong.length} акаунт{tooLong.length === 1 ? 'а' : 'ів'}. Текст не обрізається — скоротіть його.</p>}
          {unknown > 0 && <p className="ops-help">Для {unknown} акаунтів поточний профіль і Premium ще не прочитано — точний ліміт перевіриться в Telegram на кроці «Попередній перегляд».</p>}
          {form.mode === 'replace' && <Switch label="Дозволити очищення опису" hint="Лише якщо текст і посилання порожні" checked={form.clear_about} onChange={clear_about => update({ clear_about })} />}
        </> : <p className="ops-help">Змінюється лише вибране посилання; решта тексту опису лишається без змін.</p>}
        {form.mode === 'link_only' && <Field htmlFor="pe-old-url" label="Посилання, яке замінити" help={missingOld ? `Цього посилання немає в описі ${missingOld} акаунтів — для них змін не буде.` : 'Вкажіть старе посилання з поточного опису.'}
          error={form.old_url && oldState === false ? 'Формат: https://t.me/назва, t.me/назва або @назва' : ''}>
          <input id="pe-old-url" className="ops-input pe-url" value={form.old_url} placeholder="https://t.me/old_channel" onChange={event => update({ old_url: event.target.value })} />
        </Field>}
        <Field htmlFor="pe-url" label="Посилання на Telegram-канал"
          error={form.channel_url && urlState === false ? 'Формат: https://t.me/назва_каналу, t.me/назва_каналу або @назва_каналу' : ''}
          help={urlState ? `Буде записано як ${urlState}. Довжина BIO враховує текст, переноси рядків і посилання.` : 'Необов’язково. Посилання не додається, доки ви його не введете.'}>
          <input id="pe-url" className="ops-input pe-url" value={form.channel_url} placeholder="https://t.me/vocation_euu"
            aria-invalid={Boolean(form.channel_url && urlState === false)} onChange={event => update({ channel_url: event.target.value })} />
        </Field>
        {form.mode !== 'link_only' && <Switch label="Додати посилання в кінці BIO" hint="Окремим рядком, без повторів" checked={form.link_append} onChange={link_append => update({ link_append })} />}
        <p className="ops-help">Прикріплення особистого каналу в профілі Telegram — окрема функція; тут посилання записується лише текстом в описі.</p>
      </Card>
      <Card title="Ім'я профілю" subtitle="Порожнє поле нічого не змінює. Ім'я й прізвище змінюються незалежно.">
        <div className="ops-grid-2">
          <Field htmlFor="pe-first" label="Ім'я" error={utf16(form.first_name) > 64 ? 'Не більше 64 символів.' : ''}>
            <input id="pe-first" className="ops-input" value={form.first_name} maxLength={128} placeholder="Введіть ім'я" onChange={event => update({ first_name: event.target.value })} />
          </Field>
          <Field htmlFor="pe-last" label="Прізвище" error={utf16(form.last_name) > 64 ? 'Не більше 64 символів.' : ''}>
            <input id="pe-last" className="ops-input" value={form.last_name} maxLength={128} placeholder="Введіть прізвище" onChange={event => update({ last_name: event.target.value })} />
          </Field>
        </div>
        <Switch label="Очистити прізвище" hint="Лише якщо поле «Прізвище» порожнє" checked={form.clear_last_name} onChange={clear_last_name => update({ clear_last_name })} />
      </Card>
      <PhotoCard apiUrl={apiUrl} form={form} update={update} preview={photoPreview} setPreview={setPhotoPreview} />
      <Templates request={request} form={form} setForm={setForm} />
      <Overrides selected={selected} accounts={accounts} form={form} setForm={setForm} />
    </div>
    <aside className="pe-preview-col">
      <Card title="Живий перегляд" subtitle="Оновлюється під час введення. Нічого не записується в Telegram." className="pe-preview-card">
        <Field htmlFor="pe-preview-account" label="Акаунт для перегляду">
          <select id="pe-preview-account" className="ops-select" value={shownId ?? ''} disabled={!selected.length} onChange={event => setPreviewId(Number(event.target.value))}>
            {!selected.length && <option value="">Акаунти не вибрано</option>}
            {selected.map(id => <option key={id} value={id}>{accounts.get(id)?.name ?? `#${id}`}</option>)}
          </select>
        </Field>
        <ProfilePreviewCard plan={shown} seed={shownId ?? 0} fallbackName={shownId ? accounts.get(shownId)?.name : null} photo={form.photo_id ? (photoPreview ?? `${apiUrl}/api/account-profiles/photos/${form.photo_id}`) : null} />
        <div className="ops-row">
          {shown.changes.length ? shown.changes.map(field => <Badge key={field} tone="accent">{{ about: 'BIO', first_name: "Ім'я", last_name: 'Прізвище', photo: 'Фото' }[field]}</Badge>)
            : <Badge>Змін для цього акаунта немає</Badge>}
          {shown.premium === true && <Badge tone="ok">Premium · ліміт 140</Badge>}
          {shown.premium === false && <Badge>Ліміт 70</Badge>}
          {!shown.known && shownId && <Badge tone="warn">Профіль ще не прочитано</Badge>}
          {form.overrides?.[shownId]?.mode === 'custom' && <Badge tone="warn">Індивідуальне оформлення</Badge>}
        </div>
      </Card>
    </aside>
  </div>
}
