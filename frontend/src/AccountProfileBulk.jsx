import ActionButton from './ActionButton'
import { actionFetch, failedAction } from './buttonActions'
import { useEffect, useMemo, useState } from 'react'
import { matchAccount } from './accountStates'
import { inFolder, useAccountDirectory, useStoredState } from './accountStatus'
import { FolderSelect } from './AccountStatusBadge'
import { useDraftState } from './uiHooks'
import { SaveState } from './StatusBadge'
import { JobControls, JobLog } from './AccountOperations'
import { commonReasons, itemStatusLabels, opsRequest, requestKey, useJob } from './operationsData'

const base = 'account-profiles'
const fieldLabels = { about: 'Про себе (BIO)', first_name: 'Ім\'я', last_name: 'Прізвище', photo: 'Аватар' }
const modes = [['replace', 'Замінити опис'], ['append', 'Додати до наявного'], ['link_only', 'Змінити лише посилання']]
const emptyForm = {
  mode: 'replace', change_about: false, about: '', clear_about: false, channel_url: '', old_url: '',
  change_first_name: false, first_name: '', change_last_name: false, last_name: '', clear_last_name: false,
  change_photo: false, photo_id: null, exceptions: {},
}
const byName = (a, b) => a.name.localeCompare(b.name, 'uk', { numeric: true }) || a.id - b.id
const utf16 = text => [...text].reduce((sum, char) => sum + (char.codePointAt(0) > 0xffff ? 2 : 1), 0)
const urlPattern = /^https:\/\/t\.me\/([A-Za-z][A-Za-z0-9_]{3,31}|\+[A-Za-z0-9_-]{8,64})\/?$/

function Value({ value }) {
  if (value === null || value === undefined || value === '') return <em className="account-muted">порожньо</em>
  return <span style={{ whiteSpace: 'pre-wrap' }}>{String(value)}</span>
}

function Selection({ accounts, directory, selected, setSelected }) {
  const [query, setQuery] = useState('')
  const [folder, setFolder] = useStoredState('profileBulk.folder', 'all')
  const [order, setOrder] = useState('name')
  const [count, setCount] = useState('5')
  const visible = useMemo(() => accounts.filter(account => matchAccount(account, query)
    && inFolder(directory.statuses.get(account.id), folder))
    .sort(order === 'name' ? byName : (a, b) => a.id - b.id), [accounts, query, folder, order, directory.statuses])
  const names = new Map(accounts.map(account => [account.id, account.name]))
  const picked = new Set(selected)
  const number = Number(count)
  const countValid = Number.isInteger(number) && number >= 1 && number <= visible.length
  const toggle = id => setSelected(picked.has(id) ? selected.filter(value => value !== id) : [...selected, id])
  return <fieldset className="account-dashboard"><legend>1. Акаунти</legend>
    <div className="account-bar">
      <label>Пошук<input value={query} maxLength={100} onChange={event => setQuery(event.target.value)} /></label>
      <FolderSelect value={folder} directory={directory} onChange={setFolder} />
      <label>Порядок<select value={order} onChange={event => setOrder(event.target.value)}>
        <option value="name">За назвою</option><option value="id">За ID</option></select></label>
    </div>
    <div className="account-bar">
      <ActionButton type="button" disabled={!visible.length} disabledReason="За фільтром акаунтів немає."
        onClick={() => setSelected([...new Set([...selected, ...visible.map(account => account.id)])])}>Вибрати всі за фільтром ({visible.length})</ActionButton>
      <label>N<input type="number" min={1} max={visible.length} value={count} aria-invalid={!countValid}
        onChange={event => setCount(event.target.value)} style={{ width: '5em' }} /></label>
      <ActionButton type="button" disabled={!countValid}
        disabledReason={`Вкажіть ціле число від 1 до ${visible.length}.`}
        onClick={() => setSelected(visible.slice(0, number).map(account => account.id))}>Вибрати перші N</ActionButton>
      <ActionButton type="button" disabled={!selected.length} disabledReason="Нічого не вибрано." onClick={() => setSelected([])}>Зняти вибір</ActionButton>
      <strong>Вибрано {selected.length}</strong>
    </div>
    <div className="account-options" style={{ maxHeight: '16rem', overflow: 'auto' }}>
      {visible.map(account => <label key={account.id} className="account-option">
        <input type="checkbox" checked={picked.has(account.id)} onChange={() => toggle(account.id)} />
        <span>{account.name} · #{account.id}{account.username ? ` · @${account.username}` : ''}</span>
      </label>)}
      {!visible.length && <p>Акаунтів не знайдено.</p>}
    </div>
    <p className="account-muted" aria-label="Вибрані акаунти">{selected.length
      ? `Вибрано: ${[...selected].map(id => names.get(id) ?? `#${id}`).join(', ')}` : 'Акаунти не вибрано.'}</p>
  </fieldset>
}

function Avatar({ apiUrl, form, update }) {
  const [message, setMessage] = useState('')
  const [preview, setPreview] = useState(null)
  return <div>
    <label><input type="checkbox" checked={form.change_photo} onChange={event => update({ change_photo: event.target.checked })} /> Додати аватар (попередні фото не видаляються)</label>
    {form.change_photo && <div className="account-bar">
      <label>Файл JPEG або PNG, до 5 МБ, щонайменше 160×160<input type="file" accept="image/jpeg,image/png" onChange={async event => {
        const file = event.target.files?.[0]
        setMessage('')
        if (!file) return
        if (!['image/jpeg', 'image/png'].includes(file.type)) { setMessage('Підтримуються лише JPEG і PNG.'); return }
        if (file.size > 5 * 1024 * 1024) { setMessage('Фото більше за 5 МБ.'); return }
        const response = await actionFetch(`${apiUrl}/api/${base}/photos`, { method: 'POST', headers: { 'Content-Type': file.type }, body: file })
        const data = await response.json().catch(() => null)
        if (!response.ok) { setMessage(data?.detail ?? 'Не вдалося завантажити фото.'); return }
        setPreview(URL.createObjectURL(file))
        update({ photo_id: data.id })
        setMessage(`Фото перевірено: ${data.width}×${data.height}, ${Math.round(data.bytes / 1024)} КБ.`)
      }} /></label>
      {(preview || form.photo_id) && <img alt="Ескіз нового аватара" width={64} height={64} style={{ objectFit: 'cover', borderRadius: '50%' }}
        src={preview ?? `${apiUrl}/api/${base}/photos/${form.photo_id}`} />}
      {message && <span role="status">{message}</span>}
    </div>}
  </div>
}

function Templates({ request, form, update }) {
  const [templates, setTemplates] = useState([])
  const [revision, setRevision] = useState(0)
  useEffect(() => { request(`${base}/templates`).then(setTemplates).catch(() => {}) }, [request, revision])
  return <div className="account-bar">
    <label>Шаблон<select value="" onChange={event => {
      const template = templates.find(item => String(item.id) === event.target.value)
      if (template) update({ about: template.about, ...(template.channel_url ? { channel_url: template.channel_url } : {}) })
    }}><option value="">Вибрати шаблон…</option>{templates.map(item => <option key={item.id} value={item.id}>{item.name}</option>)}</select></label>
    <ActionButton type="button" disabled={!form.about.trim()} disabledReason="Спершу введіть опис." onClick={async () => {
      const name = window.prompt('Назва шаблону')
      if (!name?.trim()) return
      try { await request(`${base}/templates`, 'POST', { name: name.trim(), about: form.about, channel_url: form.channel_url.trim() || null }); setRevision(value => value + 1) }
      catch (error) { return failedAction(error) }
    }}>Зберегти як шаблон</ActionButton>
  </div>
}

function Form({ apiUrl, request, form, setForm, selected, names, limits }) {
  const update = patch => setForm(previous => ({ ...previous, ...patch }))
  const url = form.channel_url.trim()
  const urlError = url && !urlPattern.test(url) ? 'Формат: https://t.me/назва_каналу' : ''
  const draftLength = utf16([form.about.trim(), url].filter(Boolean).join('\n'))
  const exceptions = form.exceptions ?? {}
  const setException = (id, patch) => update({ exceptions: { ...exceptions, [id]: { ...(exceptions[id] ?? {}), ...patch } } })
  return <fieldset className="account-dashboard"><legend>2. Що змінити</legend>
    <p className="account-muted">Кожне поле змінюється лише з увімкненим прапорцем. Порожнє значення нічого не стирає; очищення вмикається окремо. Username, номер, приватність і наявні фото не змінюються.</p>
    <label><input type="checkbox" checked={form.change_about} onChange={event => update({ change_about: event.target.checked })} /> Змінити «Про себе»</label>
    {form.change_about && <>
      <div className="account-bar" role="radiogroup" aria-label="Режим опису">{modes.map(([key, label]) => <label key={key}>
        <input type="radio" name="profile-mode" checked={form.mode === key} onChange={() => update({ mode: key })} /> {label}</label>)}</div>
      {form.mode !== 'link_only' && <><Templates request={request} form={form} update={update} />
        <label>Про себе<textarea rows={3} maxLength={400} value={form.about} onChange={event => update({ about: event.target.value })} /></label>
        <span className="account-muted">Разом із посиланням: {draftLength} симв. · обмеження Telegram {limits?.about ?? 70} (Premium — {limits?.about_premium ?? 140}); перевіряється для кожного акаунта, текст не обрізається.</span>
        {form.mode === 'replace' && <label><input type="checkbox" checked={form.clear_about} onChange={event => update({ clear_about: event.target.checked })} /> Дозволити очищення опису, якщо поле порожнє</label>}
      </>}
      <label>Посилання на канал<input value={form.channel_url} placeholder={limits?.channel_url_example ?? 'https://t.me/vocation_euu'}
        aria-invalid={Boolean(urlError)} onChange={event => update({ channel_url: event.target.value })} /></label>
      {urlError && <span role="alert">{urlError}</span>}
      <p className="account-muted">Посилання додається в BIO окремим рядком як URL і не повторюється. Прикріплення особистого каналу в профілі Telegram — окрема функція з окремими правами; цей запис її не виконує.</p>
      {form.mode === 'link_only' && <label>Стара адреса, яку замінити<input value={form.old_url} onChange={event => update({ old_url: event.target.value })} /></label>}
    </>}
    <div className="account-bar">
      <label><input type="checkbox" checked={form.change_first_name} onChange={event => update({ change_first_name: event.target.checked })} /> Змінити ім'я</label>
      {form.change_first_name && <input aria-label="Ім'я" maxLength={64} value={form.first_name} onChange={event => update({ first_name: event.target.value })} />}
      <label><input type="checkbox" checked={form.change_last_name} onChange={event => update({ change_last_name: event.target.checked })} /> Змінити прізвище</label>
      {form.change_last_name && <><input aria-label="Прізвище" maxLength={64} value={form.last_name} onChange={event => update({ last_name: event.target.value })} />
        <label><input type="checkbox" checked={form.clear_last_name} onChange={event => update({ clear_last_name: event.target.checked })} /> Очистити, якщо порожнє</label></>}
    </div>
    <Avatar apiUrl={apiUrl} form={form} update={update} />
    {selected.length > 0 && (form.change_about || form.change_first_name || form.change_last_name) && <details>
      <summary>Індивідуальні винятки ({Object.values(exceptions).filter(item => item && (item.skip || item.about || item.first_name || item.last_name)).length})</summary>
      <div className="account-table"><table><thead><tr><th>Акаунт</th><th>Пропустити</th>
        {form.change_about && form.mode !== 'link_only' && <th>Власний опис</th>}{form.change_first_name && <th>Ім'я</th>}{form.change_last_name && <th>Прізвище</th>}</tr></thead>
        <tbody>{selected.map(id => <tr key={id}><td>{names.get(id) ?? `#${id}`}</td>
          <td><input type="checkbox" aria-label={`Пропустити ${names.get(id)}`} checked={Boolean(exceptions[id]?.skip)} onChange={event => setException(id, { skip: event.target.checked })} /></td>
          {form.change_about && form.mode !== 'link_only' && <td><input value={exceptions[id]?.about ?? ''} placeholder="як у формі" onChange={event => setException(id, { about: event.target.value })} /></td>}
          {form.change_first_name && <td><input value={exceptions[id]?.first_name ?? ''} placeholder="як у формі" onChange={event => setException(id, { first_name: event.target.value })} /></td>}
          {form.change_last_name && <td><input value={exceptions[id]?.last_name ?? ''} placeholder="як у формі" onChange={event => setException(id, { last_name: event.target.value })} /></td>}
        </tr>)}</tbody></table></div>
    </details>}
  </fieldset>
}

function specFrom(form, selected) {
  const exceptions = {}
  for (const id of selected) {
    const item = form.exceptions?.[id]
    if (!item) continue
    const clean = Object.fromEntries(Object.entries(item).filter(([key, value]) => key === 'skip' ? value : value?.trim()))
    if (Object.keys(clean).length) exceptions[id] = clean
  }
  return {
    mode: form.mode, change_about: form.change_about, about: form.about, clear_about: form.clear_about,
    channel_url: form.channel_url.trim() || null, old_url: form.old_url.trim() || null,
    change_first_name: form.change_first_name, first_name: form.first_name, change_last_name: form.change_last_name,
    last_name: form.last_name, clear_last_name: form.clear_last_name, change_photo: form.change_photo,
    photo_id: form.change_photo ? form.photo_id : null, exceptions,
  }
}

function PreviewTable({ items, labels }) {
  if (!items.length) return null
  return <div className="account-table"><table aria-label="Попередній перегляд профілів">
    <thead><tr><th>Акаунт (назва в GramGPT)</th><th>Профіль Telegram</th><th>Поле</th><th>Було</th><th>Стане</th><th>Стан</th></tr></thead>
    <tbody>{items.flatMap(item => {
      const data = item.data ?? {}
      const profile = data.profile
      const changes = Object.entries(data.changes ?? {})
      const state = <>{itemStatusLabels[item.status] ?? item.status}{item.reason ? ` · ${labels[item.reason] ?? commonReasons[item.reason] ?? item.reason}` : ''}
        {(data.problems ?? []).map((problem, index) => <div key={index} role="alert">{fieldLabels[problem.field]}: {labels[problem.code] ?? problem.code}{problem.length ? ` (${problem.length} із ${problem.limit})` : ''}</div>)}
        {(data.notes ?? []).map((note, index) => <div key={`n${index}`} className="account-muted">{note}</div>)}
        {data.partial && <div role="alert">Частково застосовано: {(data.result?.text_applied ?? []).map(key => fieldLabels[key]).join(', ')}</div>}</>
      const who = <td>{profile ? <>{[profile.first_name, profile.last_name].filter(Boolean).join(' ') || '—'}{profile.username ? ` · @${profile.username}` : ''}{profile.premium ? ' · Premium' : ''}</> : 'Ще не прочитано'}</td>
      if (!changes.length) return [<tr key={item.id}><td>{data.name ?? `#${item.account_id}`}</td>{who}<td>—</td><td colSpan={2}>Змін немає</td><td>{state}</td></tr>]
      return changes.map(([field, change], index) => <tr key={`${item.id}:${field}`}>
        <td>{index ? '' : data.name ?? `#${item.account_id}`}</td>{index ? <td /> : who}<td>{fieldLabels[field]}</td>
        <td>{field === 'photo' ? (change.before ? `фото ID ${change.before}` : 'немає') : <Value value={change.before} />}</td>
        <td>{field === 'photo' ? (change.after ? 'нове фото' : 'видалити додане фото') : <Value value={change.after} />}</td>
        <td>{index ? '' : state}</td></tr>)
    })}</tbody></table></div>
}

export default function AccountProfileBulk({ apiUrl, onClose }) {
  const request = useMemo(() => opsRequest(apiUrl), [apiUrl])
  const directory = useAccountDirectory()
  const [accounts, setAccounts] = useState([])
  const [limits, setLimits] = useState(null)
  const [error, setError] = useState('')
  const [selected, setSelected] = useDraftState('profileBulk.selection', [])
  const [form, setForm, draft] = useDraftState('profileBulk.form', emptyForm)
  const [jobId, setJobId] = useStoredState('profileBulk.job', null)
  const job = useJob(request, base, jobId)
  useEffect(() => {
    request('accounts').then(rows => setAccounts([...rows].sort(byName))).catch(failure => setError(failure.message))
    request(`${base}/limits`).then(setLimits).catch(() => {})
  }, [request])
  const names = useMemo(() => new Map(accounts.map(account => [account.id, account.name])), [accounts])
  const spec = specFrom(form, selected)
  const anyField = spec.change_about || spec.change_first_name || spec.change_last_name || spec.change_photo
  const urlInvalid = Boolean(spec.channel_url && !urlPattern.test(spec.channel_url))
  const ready = job.items.filter(item => item.status === 'ready').length
  const current = job.job
  const isRestore = current?.module === 'profile_restore'
  const restorable = current?.module === 'profile' && job.items.some(item => item.data?.snapshot && item.data?.result && Object.keys(item.data.result).length)
  const labels = limits?.labels ?? {}
  const previewReason = [[!selected.length, 'Виберіть акаунти.'], [!anyField, 'Увімкніть зміну хоча б одного поля.'],
    [urlInvalid, 'Виправте посилання на канал.'], [spec.change_photo && !spec.photo_id, 'Завантажте фото.'],
    [spec.change_about && spec.mode === 'link_only' && !(spec.old_url && spec.channel_url), 'Вкажіть стару й нову адресу.']].find(([on]) => on)?.[1]
  return <section className="account-dashboard" aria-label="Масове оформлення профілів">
    <div className="account-bar"><h3>Оформити профілі</h3><SaveState state={draft.state} savedAt={draft.savedAt} />
      <ActionButton type="button" onClick={onClose}>Закрити оформлення</ActionButton></div>
    {error && <p role="alert">{error}</p>}
    <Selection accounts={accounts} directory={directory} selected={selected} setSelected={setSelected} />
    <Form apiUrl={apiUrl} request={request} form={form} setForm={setForm} selected={selected} names={names} limits={limits} />
    <fieldset className="account-dashboard"><legend>3. Перегляд і застосування</legend>
      <p className="account-muted">Перегляд читає актуальний профіль кожного акаунта з Telegram через його сесію (лише читання, по черзі). Зміни виконуються тільки кнопкою «Застосувати».</p>
      <div className="account-bar">
        <ActionButton type="button" disabled={Boolean(previewReason)} disabledReason={previewReason} onClick={async () => {
          try {
            const created = await request(`${base}/preview`, 'POST', { account_ids: selected, spec, request_key: requestKey() })
            setJobId(created.id)
          } catch (failure) { return failedAction(failure) }
        }}>Переглянути зміни ({selected.length})</ActionButton>
        <ActionButton type="button" className="account-accent" disabled={current?.status !== 'ready' || !ready}
          disabledReason={current?.status === 'previewing' ? 'Перегляд ще виконується.' : 'Немає акаунтів зі змінами без помилок.'} onClick={async () => {
            if (!window.confirm(`${isRestore ? 'Відновити' : 'Застосувати зміни до'} ${ready} акаунтів? Перед зміною кожен профіль буде перечитано; змінений після перегляду профіль пропускається.`)) return
            try { await request(`${base}/jobs/${current.id}/apply`, 'POST', { confirm: true, request_key: requestKey() }); await job.reload() }
            catch (failure) { return failedAction(failure) }
          }}>{isRestore ? `Відновити ${ready} акаунтів` : `Застосувати до ${ready} акаунтів`}</ActionButton>
        {restorable && <ActionButton type="button" disabled={!['completed', 'stopped'].includes(current.status)}
          disabledReason="Дочекайтеся завершення застосування." onClick={async () => {
            try { const created = await request(`${base}/jobs/${current.id}/restore`, 'POST', { confirm: true, request_key: requestKey() }); setJobId(created.id) }
            catch (failure) { return failedAction(failure) }
          }}>Відновити попередні значення</ActionButton>}
        {isRestore && current.source_job_id && <ActionButton type="button" onClick={() => setJobId(current.source_job_id)}>До завдання №{current.source_job_id}</ActionButton>}
      </div>
      {isRestore && <p className="account-muted">Відновлення повертає лише поля, які досі мають значення з оформлення; пізніші правки не перезаписуються. Додане фото видаляється лише, якщо воно ще є.</p>}
      <JobControls request={request} base={base} job={current} reload={job.reload} />
      {job.error && <p role="alert">{job.error}</p>}
      {job.items.some(item => item.status === 'needs_preview') && <p role="alert">Деякі профілі змінилися після перегляду — створіть повторний перегляд для них.</p>}
      <PreviewTable items={job.items} labels={labels} />
      <details><summary>Журнал завдання</summary><JobLog events={job.events} /></details>
    </fieldset>
  </section>
}
