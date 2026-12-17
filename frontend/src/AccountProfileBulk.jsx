import { lazy, Suspense, useEffect, useMemo, useRef, useState } from 'react'
import ActionButton from './ActionButton'
import { failedAction } from './buttonActions'
import { matchAccount } from './accountStates'
import { useAccountDirectory, useStoredState } from './accountStatus'
import { useDraftState } from './uiHooks'
import { SaveState } from './StatusBadge'
import { Badge, Check, Empty, Progress, Spinner, Stat, Tabs } from './OpsUi'
import { AvatarCircle } from './ProfilePreviewCard'
import { commonReasons, jobStatusLabels, opsRequest, requestKey, useJob } from './operationsData'
import { fieldFlags, planAccount, specFrom, utf16 } from './profileCompose'
import { dateLabel } from './mailingData'
import './profileEditor.css'

const ProfileDesign = lazy(() => import('./ProfileDesign'))

const base = 'account-profiles'
const emptyForm = {
  mode: 'replace', about: '', clear_about: false, channel_url: '', link_append: true, old_url: '',
  first_name: '', last_name: '', clear_last_name: false, photo_id: null, overrides: {},
}
const fieldNames = { about: 'BIO', first_name: "Ім'я", last_name: 'Прізвище', photo: 'Фото' }
const byName = (a, b) => a.name.localeCompare(b.name, 'uk', { numeric: true }) || a.id - b.id
const eligible = account => account.status === 'connected' && account.enabled !== false
const pageSize = 50
const reasonLabels = {
  about_too_long: 'Опис довший за ліміт Telegram', name_too_long: 'Ім’я довше за 64 символи', old_link_missing: 'Старого посилання немає в описі',
  no_changes: 'Змін немає', invalid: 'Є помилки перевірки', profile_changed: 'Профіль змінився після перегляду',
  verify_mismatch: 'Повторне читання не підтвердило зміну', photo_rejected: 'Telegram відхилив фото', photo_missing: 'Файл фото недоступний',
  about_rejected: 'Telegram відхилив опис', first_name_invalid: 'Telegram відхилив ім’я', later_edit: 'Поле змінено пізніше — не відновлюється',
  nothing_to_restore: 'Нічого відновлювати', excluded: 'Виключено вручну', first_name_required: 'Ім’я не може бути порожнім',
}
const reasonOf = item => reasonLabels[item.reason] ?? commonReasons[item.reason] ?? item.reason_label ?? item.reason
const statusText = item => item.status === 'ready' ? 'Готово' : item.status === 'done' ? 'Успішно'
  : item.status === 'skipped' ? (item.reason === 'excluded' ? 'Виключено' : 'Без змін') : item.status === 'pending' ? 'Очікує'
    : item.status === 'running' ? 'Виконується' : 'Помилка'

function Value({ value }) {
  if (value === null || value === undefined || value === '') return <em className="pe-muted">порожньо</em>
  return <span className="ops-pre">{String(value)}</span>
}

function AccountsTab({ accounts, directory, cache, selected, setSelected, request, readJob, setReadJob }) {
  const [query, setQuery] = useState('')
  const [folder, setFolder] = useStoredState('profileEditor.folder', 'all')
  const [status, setStatus] = useState('all')
  const [count, setCount] = useState('20')
  const [bulkFolder, setBulkFolder] = useState('')
  const [page, setPage] = useState(0)
  const folders = directory.folders ?? []
  const statuses = directory.statuses
  const visible = useMemo(() => {
    const folderOf = id => statuses.get(id)?.folder_id ?? null
    return accounts.filter(account => matchAccount(account, query)
      && (folder === 'all' || (folder === 'none' ? folderOf(account.id) === null : folderOf(account.id) === Number(folder)))
      && (status === 'all' || (status === 'connected' ? eligible(account) : status === 'disconnected' ? !eligible(account)
        : status === 'premium' ? cache[account.id]?.premium === true : cache[account.id]?.premium === false)))
  }, [accounts, query, folder, status, cache, statuses])
  const folderOf = id => statuses.get(id)?.folder_id ?? null
  const folderName = id => folders.find(item => item.id === folderOf(id))?.name ?? '—'
  const picked = new Set(selected)
  const available = visible.filter(eligible)
  const number = Number(count)
  const countValid = Number.isInteger(number) && number >= 1 && number <= available.length
  const last = Math.max(0, Math.ceil(visible.length / pageSize) - 1)
  const current = Math.min(page, last)
  const rows = visible.slice(current * pageSize, (current + 1) * pageSize)
  const toggle = id => setSelected(picked.has(id) ? selected.filter(value => value !== id) : [...selected, id])
  const pageIds = rows.filter(eligible).map(account => account.id)
  const pageChecked = pageIds.length > 0 && pageIds.every(id => picked.has(id))
  const read = useJob(request, base, readJob)
  const reading = Boolean(read.job && ['running', 'stopping'].includes(read.job.status))
  return <div className="ops-stack">
    <div className="pe-toolbar">
      <div className="ops-field pe-grow"><label className="ops-label" htmlFor="pe-search">Пошук акаунтів</label>
        <input id="pe-search" className="ops-input" value={query} placeholder="Назва, username, номер або ID" onChange={event => { setQuery(event.target.value); setPage(0) }} /></div>
      <div className="ops-field"><label className="ops-label" htmlFor="pe-folder">Папка</label>
        <select id="pe-folder" className="ops-select" value={folder} onChange={event => { setFolder(event.target.value); setPage(0) }}>
          <option value="all">Усі акаунти</option><option value="none">Без папки</option>
          {folders.map(item => <option key={item.id} value={String(item.id)}>{item.name} ({item.count})</option>)}
        </select></div>
      <div className="ops-field"><label className="ops-label" htmlFor="pe-status">Статус</label>
        <select id="pe-status" className="ops-select" value={status} onChange={event => { setStatus(event.target.value); setPage(0) }}>
          <option value="all">Усі</option><option value="connected">Підключені</option><option value="disconnected">Не підключені</option>
          <option value="premium">Premium</option><option value="regular">Без Premium</option>
        </select></div>
    </div>
    <div className="pe-toolbar pe-toolbar-actions">
      <button type="button" className="ops-btn" disabled={!available.length} onClick={() => setSelected([...new Set([...selected, ...available.map(account => account.id)])])}>Вибрати всі ({available.length})</button>
      <button type="button" className="ops-btn" disabled={!selected.length} onClick={() => setSelected([])}>Зняти вибір</button>
      <div className="pe-inline">
        <select className="ops-select" aria-label="Папка для вибору" value={bulkFolder} onChange={event => setBulkFolder(event.target.value)}>
          <option value="">Папка…</option>{folders.map(item => <option key={item.id} value={String(item.id)}>{item.name}</option>)}
        </select>
        <button type="button" className="ops-btn" disabled={!bulkFolder} onClick={() => setSelected([...new Set([...selected,
          ...accounts.filter(account => eligible(account) && folderOf(account.id) === Number(bulkFolder)).map(account => account.id)])])}>Вибрати за папкою</button>
      </div>
      <div className="pe-inline">
        <input className="ops-input pe-n" type="number" min={1} max={available.length} value={count} aria-label="Кількість акаунтів"
          aria-invalid={!countValid} onChange={event => setCount(event.target.value)} />
        <button type="button" className="ops-btn" disabled={!countValid} title={countValid ? '' : `Від 1 до ${available.length}`}
          onClick={() => setSelected(available.slice(0, number).map(account => account.id))}>Вибрати {countValid ? number : 'N'} акаунтів</button>
      </div>
      <strong className="pe-selected" role="status">Вибрано {selected.length} із {accounts.length}</strong>
    </div>
    {!countValid && <p className="ops-error-text">Кількість має бути від 1 до {available.length} (доступні підключені акаунти за фільтром).</p>}
    <div className="pe-toolbar pe-toolbar-actions">
      <ActionButton type="button" className="ops-btn" disabled={!selected.length || reading} disabledReason={reading ? 'Читання вже виконується.' : 'Виберіть акаунти.'}
        onClick={async () => {
          try { const job = await request(`${base}/read`, 'POST', { account_ids: selected, request_key: requestKey() }); setReadJob(job.id) }
          catch (error) { return failedAction(error) }
        }}>Оновити дані з Telegram ({selected.length})</ActionButton>
      <span className="ops-help">Читає поточні BIO, ім'я та Premium вибраних акаунтів (лише читання, по черзі).</span>
      {read.job && <Badge tone={reading ? 'warn' : 'ok'}>{reading ? <><Spinner /> Прочитано {read.job.counts?.done ?? 0} із {read.items.length}</> : `Прочитано ${read.job.counts?.done ?? 0}`}</Badge>}
    </div>
    <div className="ops-table-wrap pe-accounts">
      <table className="ops-table" aria-label="Акаунти для оформлення">
        <thead><tr>
          <th><Check aria-label="Вибрати сторінку" checked={pageChecked} onChange={value => setSelected(value
            ? [...new Set([...selected, ...pageIds])] : selected.filter(id => !pageIds.includes(id)))} /></th>
          <th>Фото</th><th>Акаунт</th><th>Username</th><th>Папка</th><th>Premium</th><th>Поточний BIO</th><th>Підключення</th>
        </tr></thead>
        <tbody>{rows.map(account => {
          const profile = cache[account.id]
          return <tr key={account.id} data-selected={picked.has(account.id) || undefined}>
            <td><Check aria-label={`Вибрати ${account.name}`} checked={picked.has(account.id)} disabled={!eligible(account) && !picked.has(account.id)} onChange={() => toggle(account.id)} /></td>
            <td><AvatarCircle name={account.name} seed={account.id} size={32} /></td>
            <td><strong>{account.name}</strong><div className="pe-muted">#{account.id}</div></td>
            <td>{account.username ? `@${account.username}` : <span className="pe-muted">—</span>}</td>
            <td>{folderName(account.id)}</td>
            <td>{profile ? (profile.premium ? <Badge tone="ok">Premium</Badge> : 'Ні') : <span className="pe-muted">невідомо</span>}</td>
            <td className="pe-bio-cell">{profile ? (profile.about ? <span className="ops-pre">{profile.about}</span> : <span className="pe-muted">порожньо</span>) : <span className="pe-muted">не прочитано</span>}</td>
            <td>{eligible(account) ? <Badge tone="ok" dot>Підключено</Badge> : <Badge tone="danger" dot>{account.enabled === false ? 'Вимкнено' : 'Не підключено'}</Badge>}</td>
          </tr>
        })}</tbody>
      </table>
      {!rows.length && <Empty title="Акаунтів не знайдено">Змініть пошук або фільтри.</Empty>}
    </div>
    <div className="ops-row ops-row-between">
      <button type="button" className="ops-btn ops-btn-small" disabled={!current} onClick={() => setPage(current - 1)}>Попередня</button>
      <span className="ops-help">{visible.length ? `${current * pageSize + 1}–${Math.min(visible.length, (current + 1) * pageSize)} із ${visible.length}` : '0'}</span>
      <button type="button" className="ops-btn ops-btn-small" disabled={current >= last} onClick={() => setPage(current + 1)}>Наступна</button>
    </div>
  </div>
}

function ReviewTab({ job, request, stale, onPreview, previewReason, selectedCount }) {
  const current = job.job
  const items = job.items
  if (!current || current.module === 'profile_read') {
    return <Empty title="Попередній перегляд ще не створено">
      <span>Перегляд читає поточні профілі вибраних акаунтів у Telegram і показує «Було → Стане» для кожного.</span>
      <ActionButton type="button" className="ops-btn ops-btn-primary" disabled={Boolean(previewReason)} disabledReason={previewReason} onClick={onPreview}>Перевірити профілі ({selectedCount})</ActionButton>
    </Empty>
  }
  const isRestore = current.module === 'profile_restore'
  const counts = current.counts ?? {}
  const ready = counts.ready ?? 0
  const unchanged = items.filter(item => item.status === 'skipped' && item.reason !== 'excluded').length
  const errors = items.filter(item => ['failed', 'conflict', 'needs_preview'].includes(item.status)).length
  const applying = Boolean(current.payload?.applied)
  const done = counts.done ?? 0
  const total = current.payload?.apply_count ?? ready
  return <div className="ops-stack">
    <div className="ops-row ops-row-between">
      <div className="ops-row">
        <h3>{isRestore ? 'Відновлення попереднього оформлення' : 'Перевірка перед оновленням'}</h3>
        <Badge tone={current.status === 'completed' ? 'ok' : current.status === 'failed' ? 'danger' : 'warn'}>№{current.id} · {jobStatusLabels[current.status] ?? current.status}</Badge>
        {current.reason && <Badge tone="warn">{commonReasons[current.reason] ?? current.reason}</Badge>}
      </div>
      {!isRestore && !applying && <ActionButton type="button" className="ops-btn" disabled={Boolean(previewReason)} disabledReason={previewReason} onClick={onPreview}>Перевірити ще раз</ActionButton>}
    </div>
    {stale && !applying && <div className="ops-alert" data-tone="warn">Оформлення або вибір акаунтів змінено після перевірки. Натисніть «Перевірити ще раз», щоб застосувати актуальні зміни.</div>}
    {current.status === 'previewing' && <div className="ops-row"><Spinner /><span>Читаємо профілі з Telegram: {items.filter(item => !['pending', 'running'].includes(item.status)).length} із {items.length}…</span></div>}
    {!applying ? <div className="ops-stats">
      <Stat label="Готово до оновлення" value={ready} tone="accent" />
      <Stat label="Без змін" value={unchanged} />
      <Stat label="Помилки" value={errors} tone={errors ? 'danger' : undefined} />
      <Stat label="Виключено вручну" value={items.filter(item => item.reason === 'excluded').length} />
    </div> : <div className="ops-stack">
      <div className="ops-stats">
        <Stat label="Очікують" value={counts.pending ?? 0} />
        <Stat label="Оновлюються" value={counts.running ?? 0} />
        <Stat label="Успішно" value={done} tone="accent" />
        <Stat label="Без змін" value={unchanged} />
        <Stat label="Помилки" value={errors} tone={errors ? 'danger' : undefined} />
      </div>
      <Progress value={done + errors} total={total} label="Прогрес оновлення" />
    </div>}
    {['paused', 'interrupted'].includes(current.status) && <div className="ops-alert" data-tone="warn">
      Завдання {current.status === 'paused' ? 'призупинено' : 'перервано перезапуском'}.{current.reason === 'flood_wait' ? ' Telegram попросив зачекати (FloodWait); акаунт не підміняється іншим.' : ''}
    </div>}
    <div className="ops-table-wrap">
      <table className="ops-table" aria-label="Попередній перегляд профілів">
        <thead><tr><th>Акаунт</th><th>Поточний профіль</th><th>Новий профіль</th><th>Змінені поля</th><th className="ops-num">Символів</th><th>Перевірка</th><th>Дія</th></tr></thead>
        <tbody>{items.map(item => {
          const data = item.data ?? {}
          const changes = data.changes ?? {}
          const profile = data.profile
          const after = { ...profile, ...Object.fromEntries(Object.entries(changes).filter(([field]) => field !== 'photo').map(([field, change]) => [field, change.after])) }
          const limit = profile?.premium ? 140 : 70
          const length = utf16(after?.about ?? '')
          const problems = data.problems ?? []
          const tone = item.status === 'done' ? 'ok' : ['failed', 'conflict', 'needs_preview'].includes(item.status) ? 'danger' : item.status === 'ready' ? 'accent' : undefined
          return <tr key={item.id}>
            <td><strong>{data.name ?? `#${item.account_id}`}</strong>{profile?.username && <div className="pe-muted">@{profile.username}</div>}{profile?.premium && <Badge tone="ok">Premium</Badge>}</td>
            <td className="pe-diff-cell">{profile ? <>
              <div className="pe-diff-name">{[profile.first_name, profile.last_name].filter(Boolean).join(' ') || '—'}</div>
              <div className={changes.about ? 'pe-diff-old' : ''}><Value value={profile.about} /></div></> : <span className="pe-muted">ще не прочитано</span>}</td>
            <td className="pe-diff-cell">{profile ? <>
              <div className={changes.first_name || changes.last_name ? 'pe-diff-new' : 'pe-diff-name'}>{[after.first_name, after.last_name].filter(Boolean).join(' ') || '—'}</div>
              <div className={changes.about ? 'pe-diff-new' : ''}><Value value={after.about} /></div>
              {changes.photo && <div className="pe-diff-new">{changes.photo.after ? '+ нове фото (старі зберігаються)' : '− видалити додане фото'}</div>}</> : '—'}</td>
            <td>{Object.keys(changes).length ? <div className="ops-row">{Object.keys(changes).map(field => <Badge key={field} tone="accent">{fieldNames[field]}</Badge>)}</div> : <span className="pe-muted">—</span>}</td>
            <td className="ops-num"><span className="pe-counter" data-over={length > limit || undefined}>{length} / {limit}</span></td>
            <td><Badge tone={tone}>{statusText(item)}</Badge>
              {item.reason && item.reason !== 'no_changes' && <div className="pe-muted">{reasonOf(item)}</div>}
              {problems.map((problem, index) => <div key={index} className="ops-error-text">{fieldNames[problem.field] ?? problem.field}: {reasonLabels[problem.code] ?? problem.code}{problem.length ? ` (${problem.length} із ${problem.limit})` : ''}</div>)}
              {(data.notes ?? []).map((note, index) => <div key={`n${index}`} className="pe-muted">{note}</div>)}
              {data.partial && <div className="ops-error-text">Частково застосовано: {(data.result?.text_applied ?? []).map(key => fieldNames[key]).join(', ')}</div>}</td>
            <td>{current.status === 'ready' && (item.status === 'ready' || item.reason === 'excluded')
              ? <Check label={item.status === 'ready' ? 'Оновити' : 'Виключено'} checked={item.status === 'ready'} onChange={async value => {
                try { await request(`${base}/jobs/${current.id}/items/${item.id}/exclude`, 'POST', { excluded: !value }); await job.reload() }
                catch (error) { window.alert(error.message) }
              }} /> : <span className="pe-muted">{item.status === 'ready' ? 'Оновити' : item.status === 'done' ? 'Оновлено' : 'Не змінюється'}</span>}</td>
          </tr>
        })}</tbody>
      </table>
    </div>
    {items.some(item => item.status === 'needs_preview') && <div className="ops-alert" data-tone="warn">Деякі профілі змінилися після перегляду — вони не оновлювалися. Натисніть «Перевірити ще раз».</div>}
  </div>
}

function HistoryTab({ request, onRestore, revision }) {
  const [history, setHistory] = useState(null)
  const [error, setError] = useState('')
  useEffect(() => {
    let live = true
    request(`${base}/history?limit=20`).then(rows => { if (live) setHistory(rows) }).catch(failure => { if (live) setError(failure.message) })
    return () => { live = false }
  }, [request, revision])
  if (error) return <div className="ops-alert" data-tone="danger">{error}</div>
  if (!history) return <div className="ops-row"><Spinner /><span>Завантаження історії…</span></div>
  if (!history.length) return <Empty title="Історії змін ще немає">Тут з’являться застосовані оформлення та відновлення.</Empty>
  return <div className="ops-stack">{history.map(job => {
    const restorable = job.rows.filter(row => row.restorable)
    return <section key={job.id} className="pe-history">
      <div className="ops-row ops-row-between">
        <div className="ops-row"><strong>{job.module === 'profile_restore' ? 'Відновлення' : 'Оформлення'} №{job.id}</strong>
          <span className="pe-muted">{dateLabel(job.created_at)}</span><Badge>{jobStatusLabels[job.status] ?? job.status}</Badge></div>
        {restorable.length > 0 && <ActionButton type="button" className="ops-btn" onClick={() => onRestore(job.id, null)}>Відновити попереднє оформлення ({restorable.length})</ActionButton>}
      </div>
      <div className="ops-table-wrap">
        <table className="ops-table" aria-label={`Історія змін №${job.id}`}>
          <thead><tr><th>Акаунт</th><th>Дата операції</th><th>Попередній BIO</th><th>Новий BIO</th><th>Змінені поля</th><th>Стан</th><th>Дія</th></tr></thead>
          <tbody>{job.rows.map(row => <tr key={row.item_id}>
            <td>{row.name ?? `#${row.account_id}`}</td>
            <td className="pe-muted">{dateLabel(job.finished_at ?? job.updated_at)}</td>
            <td className="pe-diff-cell">{row.changes.about ? <Value value={row.changes.about.before} /> : <span className="pe-muted">—</span>}</td>
            <td className="pe-diff-cell">{row.changes.about ? <Value value={row.changes.about.after} /> : <span className="pe-muted">—</span>}</td>
            <td><div className="ops-row">{Object.keys(row.changes).map(field => <Badge key={field}>{fieldNames[field]}</Badge>)}</div></td>
            <td><Badge tone={row.status === 'done' ? 'ok' : row.status === 'failed' ? 'danger' : undefined}>{statusText(row)}</Badge>
              {row.reason && row.reason !== 'no_changes' && <div className="pe-muted">{reasonLabels[row.reason] ?? commonReasons[row.reason] ?? row.reason}</div>}</td>
            <td>{row.restorable ? <ActionButton type="button" className="ops-btn ops-btn-small" onClick={() => onRestore(job.id, [row.account_id])}>Відновити</ActionButton> : <span className="pe-muted">—</span>}</td>
          </tr>)}</tbody>
        </table>
      </div>
      {job.rows.some(row => row.changes.photo) && <p className="ops-help">Відновлення фото видаляє лише фото, додане цим оформленням (якщо воно ще є); попередні фото не видалялися.</p>}
    </section>
  })}</div>
}

export default function AccountProfileBulk({ apiUrl, onClose }) {
  const request = useMemo(() => opsRequest(apiUrl), [apiUrl])
  const dialog = useRef(null)
  const directory = useAccountDirectory()
  const [accounts, setAccounts] = useState([])
  const [cache, setCache] = useState({})
  const [error, setError] = useState('')
  const [selected, setSelected] = useDraftState('profileEditor.selection', [])
  const [form, setForm, draft] = useDraftState('profileEditor.form', emptyForm)
  const [tab, setTab] = useStoredState('profileEditor.tab', 'accounts')
  const [jobId, setJobId] = useStoredState('profileEditor.job', null)
  const [jobSpec, setJobSpec] = useStoredState('profileEditor.jobSpec', null)
  const [readJob, setReadJob] = useStoredState('profileEditor.readJob', null)
  const [photoPreview, setPhotoPreview] = useState(null)
  const [historyRevision, setHistoryRevision] = useState(0)
  const job = useJob(request, base, jobId)
  const read = useJob(request, base, readJob)
  useEffect(() => { dialog.current?.showModal() }, [])
  useEffect(() => {
    request('accounts').then(rows => setAccounts([...rows].sort(byName))).catch(failure => setError(failure.message))
  }, [request])
  const cacheRevision = `${read.job?.counts?.done ?? 0}:${job.job?.status}:${job.job?.counts?.done ?? 0}`
  useEffect(() => { request(`${base}/cache`).then(setCache).catch(() => {}) }, [request, cacheRevision])
  const names = useMemo(() => new Map(accounts.map(account => [account.id, account])), [accounts])
  const cachedById = useMemo(() => Object.fromEntries(Object.entries(cache).map(([key, value]) => [Number(key), value])), [cache])
  const spec = specFrom(form, selected)
  const specKey = JSON.stringify({ spec, selected: [...selected].sort((a, b) => a - b) })
  const flags = fieldFlags(form)
  const plans = selected.map(id => planAccount(form, id, cachedById[id]))
  const anyChange = spec.change_about || spec.change_first_name || spec.change_last_name || spec.change_photo
  const invalidUrl = Boolean((form.channel_url.trim() && spec.channel_url === null) || (form.mode === 'link_only' && form.old_url.trim() && !spec.old_url))
  const previewReason = [[!selected.length, 'Виберіть акаунти.'], [invalidUrl, 'Виправте посилання.'],
    [!anyChange, form.mode === 'link_only' ? 'Вкажіть старе й нове посилання.' : 'Введіть BIO, посилання, ім’я, прізвище або фото.']].find(([on]) => on)?.[1]
  const current = job.job
  const stale = Boolean(current && current.module === 'profile' && jobSpec !== specKey)
  const ready = current?.counts?.ready ?? 0
  const isRestore = current?.module === 'profile_restore'
  const applyReason = !current || current.status !== 'ready' ? (current?.status === 'previewing' ? 'Перевірка ще виконується.' : 'Спершу виконайте перевірку профілів.')
    : !ready ? 'Немає акаунтів зі змінами без помилок.' : stale ? 'Оформлення змінено після перевірки — перевірте ще раз.' : null
  const problems = plans.filter(plan => plan.problems.length).length

  async function createPreview() {
    try {
      const created = await request(`${base}/preview`, 'POST', { account_ids: selected, spec, request_key: requestKey() })
      setJobId(created.id); setJobSpec(specKey); setTab('review')
    } catch (failure) { return failedAction(failure) }
  }
  async function restore(sourceId, accountIds) {
    try {
      const created = await request(`${base}/jobs/${sourceId}/restore`, 'POST', { confirm: true, request_key: requestKey(), ...(accountIds ? { account_ids: accountIds } : {}) })
      setJobId(created.id); setJobSpec(null); setTab('review')
    } catch (failure) { return failedAction(failure) }
  }
  async function control(action) {
    try { await request(`${base}/jobs/${current.id}/${action}`, 'POST'); await job.reload() }
    catch (failure) { return failedAction(failure) }
  }
  const tabs = [['accounts', '1. Акаунти', selected.length, 'accent'], ['design', '2. Оформлення'],
    ['review', '3. Попередній перегляд', current?.status === 'ready' ? ready : null], ['history', '4. Історія змін']]
  return <dialog ref={dialog} className="ops pe-dialog" aria-label="Оформлення профілів" onClose={onClose}>
    <header className="pe-header">
      <div className="pe-title">
        <h2>Оформлення профілів · Вибрано {selected.length} акаунт{selected.length === 1 ? '' : 'ів'}</h2>
        <SaveState state={draft.state} savedAt={draft.savedAt} />
      </div>
      <button type="button" className="ops-btn pe-close" onClick={() => dialog.current.close()}>✕ Закрити</button>
      <div className="pe-tabs"><Tabs label="Розділи оформлення" tabs={tabs} value={tab} onChange={setTab} /></div>
    </header>
    <div className="pe-body">
      {error && <div className="ops-alert" data-tone="danger">{error}</div>}
      {tab === 'accounts' && <AccountsTab accounts={accounts} directory={directory} cache={cachedById} selected={selected} setSelected={setSelected}
        request={request} readJob={readJob} setReadJob={setReadJob} />}
      {tab === 'design' && <Suspense fallback={<div className="ops-row"><Spinner /><span>Завантаження редактора…</span></div>}>
        <ProfileDesign apiUrl={apiUrl} request={request} form={form} setForm={setForm} selected={selected} accounts={names}
          cache={cachedById} photoPreview={photoPreview} setPhotoPreview={setPhotoPreview} /></Suspense>}
      {tab === 'review' && <ReviewTab job={job} request={request} stale={stale} onPreview={createPreview} previewReason={previewReason} selectedCount={selected.length} />}
      {tab === 'history' && <HistoryTab request={request} onRestore={restore} revision={`${historyRevision}:${current?.id}:${current?.status}`} />}
    </div>
    <footer className="pe-footer">
      <div className="pe-footer-info">
        {tab === 'accounts' && <span className="ops-help">Змінюються лише вибрані акаунти. Вибір не змінюється під час оновлення списку.</span>}
        {tab === 'design' && (problems ? <span className="ops-error-text">Помилки перевірки: {problems} акаунт{problems === 1 ? '' : 'ів'}</span>
          : <span className="ops-help">Зміни: {Object.entries(flags).filter(([, on]) => on).map(([field]) => fieldNames[field]).join(', ') || 'ще немає'}</span>)}
        {tab === 'history' && <span className="ops-help">Відновлення повертає попередні значення лише там, де профіль не змінювали після оформлення. Інші фото не видаляються.</span>}
        {tab === 'review' && current && <span className="ops-help">{isRestore ? 'Відновлення не перезаписує пізніших змін.' : 'Оновлюються лише вибрані поля вибраних акаунтів.'}</span>}
      </div>
      <div className="ops-row">
        {tab === 'accounts' && <button type="button" className="ops-btn ops-btn-primary" disabled={!selected.length} onClick={() => setTab('design')}>Далі: оформлення →</button>}
        {tab === 'design' && <ActionButton type="button" className="ops-btn ops-btn-primary" disabled={Boolean(previewReason)} disabledReason={previewReason} onClick={createPreview}>Перевірити й переглянути ({selected.length})</ActionButton>}
        {tab === 'review' && current && ['running', 'previewing'].includes(current.status) && <ActionButton type="button" className="ops-btn" onClick={() => control('pause')}>Пауза</ActionButton>}
        {tab === 'review' && current && ['paused', 'interrupted'].includes(current.status) && !current.active && <ActionButton type="button" className="ops-btn" onClick={() => control('resume')}>Продовжити</ActionButton>}
        {tab === 'review' && current && !['completed', 'stopped', 'failed', 'ready'].includes(current.status) && <ActionButton type="button" className="ops-btn ops-btn-danger" onClick={() => control('stop')}>Зупинити</ActionButton>}
        {tab === 'review' && current?.status !== 'completed' && <ActionButton type="button" className="ops-btn ops-btn-primary" disabled={Boolean(applyReason)} disabledReason={applyReason} onClick={async () => {
          if (!window.confirm(`${isRestore ? 'Відновити' : 'Застосувати зміни до'} ${ready} акаунтів? Перед зміною кожен профіль буде перечитано; змінений після перегляду профіль пропускається.`)) return
          try { await request(`${base}/jobs/${current.id}/apply`, 'POST', { confirm: true, request_key: requestKey() }); await job.reload() }
          catch (failure) { return failedAction(failure) }
        }}>{isRestore ? `Відновити ${ready} акаунтів` : `Застосувати до ${ready} акаунтів`}</ActionButton>}
        {tab === 'review' && current?.status === 'completed' && <button type="button" className="ops-btn" onClick={() => { setHistoryRevision(value => value + 1); setTab('history') }}>Відкрити історію змін</button>}
      </div>
    </footer>
  </dialog>
}
