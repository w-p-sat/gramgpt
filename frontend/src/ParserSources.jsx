import { why } from './uiState'
import ActionButton, { ActionForm } from './ActionButton'
import { failedAction } from './buttonActions'
import { FieldError, SaveState } from './StatusBadge'
import { useUnsavedWarning } from './uiHooks'
import { fieldProps, isPositiveInteger } from './validation'
import { useState } from 'react'
import { dateLabel, json, route, useData } from './mailingData'
import { StatusPill } from './parserUi'

const root = 'group-search/sources'
const labels = {
  running: 'Працює', paused: 'На паузі', stopped: 'Зупинено', review: 'На погодженні', approved: 'Підключено',
  rejected: 'Відхилено', unavailable: 'Недоступно для автоматичної інтеграції', rate_limited: 'Ліміт запитів',
  error: 'Помилка', ok: 'Доступно', pending: 'Очікує сканування', configured: 'Налаштування збережено',
  found: 'Джерело знайдено', approve: 'Джерело погоджено', reject: 'Джерело відхилено',
  imported: 'Імпорт виконано', license_changed: 'Ліцензія змінилася', verification_queued: 'Перевірку груп поставлено в чергу',
  screened: 'Відсіяно посилання без файлу каталогу',
}
const titles = { github: 'GitHub', huggingface: 'Hugging Face', zenodo: 'Zenodo', kaggle: 'Kaggle',
  wikimedia: 'Wikimedia', tgsonar: 'TGSonar' }
const classes = { telegram_reference: 'Посилання на Telegram без каталогу',
  unconfirmed_license: 'Непідтверджені права використання', repository_file: 'Файл репозиторію',
  dataset: 'Набір даних', unclassified: 'Недостатньо метаданих' }

export default function ParserSources({ request, accounts, onVerify, canVerify, active: open, state }) {
  const [revision, setRevision] = useState(0)
  const [edit, setEdit] = useState(null)
  const [busy, setBusy] = useState(false)
  const [message, setMessage] = useState(null)
  const [status, setStatus] = useState('review')
  const [offset, setOffset] = useState(0)
  const [logOffset, setLogOffset] = useState(0)
  const [approval, setApproval] = useState(null)
  const [manual, setManual] = useState({ file: null, url: '', license: '', attribution: '' })
  const settings = useData(request, open ? root + '/settings' : null, revision, 5000)
  const registry = useData(request, open ? route(root + '/registry', { status, offset }) : null, revision, 5000)
  const stats = useData(request, open ? root + '/stats' : null, revision, 5000)
  const events = useData(request, open ? route(root + '/events', { offset: logOffset }) : null, revision, 5000)
  const config = settings.data
  const form = edit ?? config

  async function send(path, method, data, after) {
    setBusy(true)
    setMessage(null)
    try {
      await request(root + path, json(method, data))
      setRevision(value => value + 1)
      after?.()
    } catch (error) {
      setMessage(error.message)
      return failedAction(error)
    } finally {
      setBusy(false)
    }
  }
  const update = (key, value) => setEdit(current => ({ ...(current ?? config), [key]: value }))
  useUnsavedWarning(Boolean(edit))
  const sourceErrors = form ? {
    ...((form.query ?? '').trim().length < 2 && { query: 'Запит має містити щонайменше 2 символи.' }),
    ...(!isPositiveInteger(form.minutes, { min: 60, max: 43200 }) && { minutes: 'Інтервал — ціле число від 60 до 43200 хвилин.' }),
  } : {}
  const field = (label, child) => <label className="group-search-field">{label}{child}</label>
  function pager(page, change, total) {
    return <div className="group-search-row">
      <ActionButton type="button" disabled={!page} onClick={() => change(page - 25)}>Назад</ActionButton>
      <ActionButton type="button" disabled={page + 25 >= (total ?? 0)} onClick={() => change(page + 25)}>Далі</ActionButton>
    </div>
  }

  return <section>
    <div className="group-search-row"><h2>Каталоги груп</h2><StatusPill {...state} /></div>
    <p>Імпорт доступних готових баз Telegram-груп та пошук нових каталогів.</p>
    {config && <div className="group-search-row">
      {Object.entries({ start: 'Запустити', pause: 'Пауза', stop: 'Зупинити' }).map(([action, label]) =>
        <ActionButton type="button" key={action} disabled={busy || (action === 'pause' ? config.state !== 'running'
          : config.state === { start: 'running', stop: 'stopped' }[action])}
          disabledReason={why([[busy, 'Недоступно: виконується інша операція, зачекайте.'], [true, { start: 'Сканування каталогів уже виконується.',
            pause: 'Сканування каталогів зараз не виконується.', stop: 'Сканування каталогів уже зупинено.' }[action]]])}
          onClick={() => send('/control/' + action, 'POST', {})}>{label}</ActionButton>)}
      {config.platforms.filter(platform => config.providers.includes(platform.id)).map(platform => <span key={platform.id}>
        <a href={config.terms[platform.id]} target="_blank" rel="noreferrer">{titles[platform.id]}</a>
        {' · '}{labels[platform.status]}{platform.blocked_until && ' до ' + dateLabel(platform.blocked_until)}
      </span>)}
    </div>}
    {config && <p>Наступний цикл: {config.next_at && config.state === 'running' ? dateLabel(config.next_at) : 'після запуску'}</p>}
    <details><summary>Імпортувати каталог із файлу</summary>
    <p>TGStat і Telemetr · пошук каталогу за безкоштовним доступом не підтверджено.
      TeraGram · повний набір очікує перевірки доступності. Pixel Parser · відкритий API не підтверджено.</p>
    <ActionForm onSubmit={async event => {
      event.preventDefault()
      if (!manual.file) return
      setBusy(true)
      try {
        const { file, ...details } = manual
        const result = await request(route(root + '/import-file', { ...details, extension: file.name.split('.').at(-1).toLowerCase() }), {
          method: 'POST', headers: { 'Content-Type': 'application/octet-stream' }, body: file,
        })
        setMessage(`Нових записів · ${result.new}. Повторів · ${result.duplicates ?? 0}.`)
        setRevision(value => value + 1)
      } catch (error) { setMessage(error.message); return failedAction(error) }
      finally { setBusy(false) }
    }}>
      {field('Файл каталогу', <input type="file" required accept=".txt,.csv,.json,.xlsx"
        onChange={event => setManual({ ...manual, file: event.target.files[0] })} />)}
      {field('HTTPS-адреса джерела', <input type="url" required value={manual.url}
        onChange={event => setManual({ ...manual, url: event.target.value })} />)}
      {field('Ліцензія', <input required placeholder="CC-BY-4.0" value={manual.license}
        onChange={event => setManual({ ...manual, license: event.target.value })} />)}
      {field('Атрибуція', <input required value={manual.attribution}
        onChange={event => setManual({ ...manual, attribution: event.target.value })} />)}
      <ActionButton disabled={busy || !manual.file} disabledReason={why([[busy, 'Недоступно: виконується інша операція, зачекайте.'], [!manual.file, 'Недоступно: спочатку виберіть файл.']])}>Імпортувати каталог</ActionButton>
    </ActionForm></details>
    {(message || settings.error || registry.error || events.error || stats.error) && <p role="alert">
      {message || settings.error || registry.error || events.error || stats.error}</p>}
    <details><summary>Налаштування сканування</summary>
    {form && config && <ActionForm noValidate onSubmit={event => {
      event.preventDefault()
      if (Object.keys(sourceErrors).length) return failedAction(Object.values(sourceErrors).join(' '))
      const { query, providers, minutes, verification_account, auto_licensed } = form
      return send('/settings', 'PUT', { query, providers, minutes: Number(minutes),
        verification_account: Number(verification_account) || null, auto_licensed: Boolean(auto_licensed) }, () => setEdit(null))
    }}>
      <div className="group-search-filters">
        {field('Запит пошуку наборів', <><input minLength={2} maxLength={160} required value={form.query}
          {...fieldProps(sourceErrors, 'query', 'sources')} onChange={event => update('query', event.target.value)} />
          <FieldError errors={sourceErrors} field="query" prefix="sources" /></>)}
        {field('Інтервал сканування у хвилинах', <><input type="number" min={60} max={43200} required value={form.minutes}
          {...fieldProps(sourceErrors, 'minutes', 'sources')} onChange={event => update('minutes', event.target.value)} />
          <FieldError errors={sourceErrors} field="minutes" prefix="sources" /></>)}
        {field('Акаунт для планової перевірки прав', <select value={form.verification_account ?? ''}
          onChange={event => update('verification_account', event.target.value)}>
          <option value="">Перевірка вимкнена</option>
          {accounts.filter(account => account.enabled).map(account => <option key={account.id} value={account.id}>
            {account.name || '#' + account.id}</option>)}
        </select>)}
      </div>
      <div className="group-search-row">{config.available_providers.map(name => <label key={name}>
        <input type="checkbox" checked={form.providers.includes(name)} onChange={event => update('providers',
          event.target.checked ? [...form.providers, name] : form.providers.filter(value => value !== name))} /> {titles[name]}
      </label>)}<label><input type="checkbox" checked={Boolean(form.auto_licensed)}
        onChange={event => update('auto_licensed', event.target.checked)} /> Автоматично підключати каталоги Zenodo з підтвердженою ліцензією</label>
      <ActionButton disabled={busy || !edit} disabledReason={why([[busy, 'Недоступно: виконується інша операція, зачекайте.'], [!edit, 'Змін немає: налаштування вже збережено.']])}>Зберегти налаштування</ActionButton></div>
      <SaveState state={edit ? 'manual' : null} error="налаштування каталогів впливають на автоматичне сканування, тому зберігаються кнопкою." />
    </ActionForm>}</details>
    {stats.data && <p>Знайдено джерел {stats.data.sources_found} · Джерела з файлами {stats.data.file_candidates}
      {' · '}Погоджено каталогів {stats.data.approved_catalogs}</p>}
    {stats.data && <p>Приріст імпортованого каталогу за день: {stats.data.growth.day} · за 7 днів: {stats.data.growth.week}
      {' · '}за 30 днів: {stats.data.growth.month}</p>}
    <details><summary>Знайдені каталоги та погодження</summary>
    {field('Стан джерела', <select value={status} onChange={event => {
      setStatus(event.target.value); setOffset(0); setApproval(null)
    }}>
      <option value="">Усі джерела</option>
      {['review', 'approved', 'unavailable', 'rejected'].map(value =>
        <option value={value} key={value}>{labels[value]} ({stats.data?.registry[value] ?? 0})</option>)}
    </select>)}
    <div className="group-search-table"><table>
      <thead><tr><th>Джерело</th><th>Ліцензія і стан</th><th>Результат оновлень</th><th>Дії</th></tr></thead>
      <tbody>{registry.data?.items.map(item => <tr key={item.id}>
        <td><a href={item.page} target="_blank" rel="noreferrer">{item.title}</a> · {titles[item.provider]}
          <div>{item.username ? '@' + item.username :
            <a href={item.file} target="_blank" rel="noreferrer">{item.format.toUpperCase().slice(1)}</a>}</div></td>
        <td>{labels[item.state]} · {item.license || item.declared_license || 'Ліцензія невідома'}
          {classes[item.classification] && <div>{classes[item.classification]}</div>}
          {item.evidence && <div><a href={item.evidence} target="_blank" rel="noreferrer">Підстава дозволу</a></div>}</td>
        <td>Унікальні для джерела: {stats.data?.catalog.sources.find(source =>
          source.source === (item.provider === 'tgsonar' ? 'tgsonar' : 'source-' + item.id))?.groups ?? 0}
          {' · '}Приріст: {item.new_groups} · Записи: {item.scanned_rows} · Сканування: {item.scans}
          {item.scanned_at && <div>{dateLabel(item.scanned_at)}</div>}</td>
        <td>{item.file && item.state !== 'approved' && <ActionButton type="button" disabled={busy}
          onClick={() => setApproval({ id: item.id, license: item.license || '', attribution: item.attribution || '',
            evidence: item.evidence || '' })}>Погодити</ActionButton>}
        {item.username && item.state !== 'rejected' && <ActionButton type="button" disabled={!canVerify}
          onClick={() => onVerify(item.username)}>Перевірити права</ActionButton>}
        {item.state !== 'rejected' && <ActionButton type="button" disabled={busy}
          onClick={() => send('/registry/' + item.id + '/reject', 'POST', {})}>Відхилити</ActionButton>}
        {item.state !== 'review' && <ActionButton type="button" disabled={busy}
          onClick={() => send('/registry/' + item.id + '/review', 'POST', {})}>На погодження</ActionButton>}</td>
      </tr>)}</tbody>
    </table></div>
    {approval && <ActionForm className="group-search-filters" onSubmit={event => {
      event.preventDefault()
      const { id, ...data } = approval
      return send('/registry/' + id + '/approve', 'POST', data, () => setApproval(null))
    }}>
      <p>Підтвердьте дозвіл на автоматичне завантаження й комерційне використання метаданих джерела #{approval.id}.</p>
      {field('Ліцензія метаданих файлу', <select required value={approval.license}
        onChange={event => setApproval({ ...approval, license: event.target.value })}>
        <option value="">Оберіть ліцензію</option>
        {['CC0-1.0', 'CC-BY-4.0', 'ODC-BY-1.0'].map(value => <option key={value}>{value}</option>)}
      </select>)}
      {field('Атрибуція', <input required maxLength={250} value={approval.attribution}
        onChange={event => setApproval({ ...approval, attribution: event.target.value })} />)}
      {field('Посилання на дозвіл та умови файлу', <input type="url" required maxLength={800} value={approval.evidence}
        onChange={event => setApproval({ ...approval, evidence: event.target.value })} />)}
      <ActionButton disabled={busy}>Погодити та підключити</ActionButton>
      <ActionButton type="button" onClick={() => setApproval(null)}>Скасувати</ActionButton>
    </ActionForm>}
    {pager(offset, setOffset, registry.data?.total)}</details>
    <details><summary>Журнал каталогів</summary>
    <ul>{events.data?.items.map(event => <li key={event.id}>{dateLabel(event.at)} · {labels[event.action] || event.action}
      {event.provider && ' · ' + titles[event.provider]}{event.source_id && ' · #' + event.source_id}</li>)}</ul>
    {pager(logOffset, setLogOffset, events.data?.total)}</details>
  </section>
}
