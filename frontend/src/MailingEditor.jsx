import { useRef, useState } from 'react'
import { button, primary, grid, input, root, route, json, useData, dateLabel, mediaNames, errors } from './mailingData'
import { CatalogPicker, Field, Check, Feedback, Hours, PanePages } from './MailingControls'
import { HoursLoader } from './NeuroControls'

const local = value => String(value ?? '').toLocaleLowerCase('uk')
const available = account => account.enabled && account.status === 'connected'
  && ['unknown', 'available', undefined].includes(account.availability?.state)
const assignable = account => account.role === 'recruiting' && available(account)
const roleNames = { recruiting: 'Рекрутинг', monitoring: 'Моніторинг' }
const mediaRights = { photo: 'can_send_photos', video: 'can_send_videos', document: 'can_send_docs', sticker: 'can_send_stickers' }
const availabilityNames = {
  unknown: 'Сесію ще не перевірено',
  available: 'Мережа й авторизація доступні',
  unauthorized: 'Сесія не авторизована',
  unavailable: 'Перевірка підключення не вдалася',
}
const groupType = chat => ['group', 'supergroup'].includes(chat.chat_type)
const size = 16
const miB = bytes => (bytes / 2 ** 20).toLocaleString('uk', { maximumFractionDigits: 2 }) + ' МіБ'

export function Recruiters({ accounts, selected, setSelected, request, perform, onHoursSaved, revision }) {
  const [search, setSearch] = useState('')
  const [filter, setFilter] = useState('')
  const [role, setRole] = useState('recruiting')
  const [connection, setConnection] = useState('')
  const [country, setCountry] = useState('')
  const [countryDraft, setCountryDraft] = useState('')
  const [page, setPage] = useState(0)
  const [syncId, setSyncId] = useState('')
  const [hoursId, setHoursId] = useState('')
  const [hideBusy, setHideBusy] = useState(false)
  const tasks = useData(request, 'coordinator/tasks?status=running&limit=200', revision, 5000)
  const assigned = new Set(tasks.data?.map(task => task.account_id))
  const countries = [...new Map(accounts.filter(account => account.mailing_country)
    .map(account => [local(account.mailing_country), account.mailing_country])).entries()]
    .sort((a, b) => a[1].localeCompare(b[1], 'uk'))
  const matches = accounts.filter(a => (!hideBusy || !assigned.has(a.id))
    && (!role || (a.role ?? 'none') === role)
    && (!connection || (a.status === 'connected') === (connection === 'connected'))
    && (!country || (country === 'unset' ? !a.mailing_country : `country:${local(a.mailing_country)}` === country))
    && local([a.name, a.id, a.phone, a.username].join(' ')).includes(local(search)) && (!filter
    || (filter === 'selected' ? selected.includes(a.id) : available(a) === (filter === 'available'))))
  const shown = matches.slice(page * size, (page + 1) * size)
  const diagnostics = useData(request, shown.length ? route(root + '/accounts/diagnostics', {
    account_ids: shown.map(account => account.id),
  }) : null, revision, 5000)
  const diagnosis = new Map((diagnostics.data ?? []).map(item => [item.account_id, item]))
  const additions = matches.filter(account => assignable(account) && !selected.includes(account.id))
  function toggle(id, checked) { setSelected(checked ? [...selected, id].slice(0, 100) : selected.filter(item => item !== id)) }
  return <div className="space-y-3">
    <div className="grid items-start gap-4 md:grid-cols-2">
      <div className="min-w-0 space-y-3 rounded-xl border border-white/10 p-3">
      <h3 className="font-semibold">Доступні рекрутери</h3>
      <p className="text-xs text-gray-400">Знайдено {matches.length} із {accounts.length}</p>
      <div className="space-y-2">
      <Field label="Пошук за назвою, телефоном, ID або іменем користувача"><input className={input} value={search} onChange={e => { setSearch(e.target.value); setPage(0) }} /></Field>
      <Field label="Доступність акаунтів"><select className={input} value={filter} onChange={e => { setFilter(e.target.value); setPage(0) }}>
        <option value="">Усі</option><option value="available">Доступні</option><option value="unavailable">Недоступні</option><option value="selected">Вибрані</option>
      </select></Field>
      <div className={grid}>
        <Field label="Країна акаунта"><select className={input} value={country} onChange={e => { setCountry(e.target.value); setPage(0) }}>
          <option value="">Усі країни</option><option value="unset">Країну не вказано</option>
          {countries.map(([key, name]) => <option key={key} value={`country:${key}`}>{name}</option>)}
        </select></Field>
        <Field label="Роль акаунта"><select className={input} value={role} onChange={e => { setRole(e.target.value); setPage(0) }}>
          <option value="">Усі ролі</option><option value="recruiting">Рекрутинг</option>
          <option value="monitoring">Моніторинг</option><option value="none">Без ролі</option>
        </select></Field>
        <Field label="Стан підключення"><select className={input} value={connection} onChange={e => { setConnection(e.target.value); setPage(0) }}>
          <option value="">Усі стани</option><option value="connected">Підключені</option>
          <option value="disconnected">Не підключені</option>
        </select></Field>
      </div>
      </div>
      <Check label="Приховати зайняті акаунти" checked={hideBusy} disabled={!tasks.data} onChange={checked => { setHideBusy(checked); setPage(0) }} />
      <Feedback result={tasks} />
      <Feedback result={diagnostics} />
    <div className="flex flex-wrap items-center gap-2 text-sm">
      <button className={button} type="button" disabled={!additions.length || selected.length >= 100}
        onClick={() => setSelected([...selected, ...additions.map(account => account.id)].slice(0, 100))}>
        Додати доступних рекрутерів
      </button>
      <button className={button} type="button" onClick={onHoursSaved}>Оновити стан</button>
    </div>
    <div className="grid max-h-72 gap-2 overflow-y-auto">
      {shown.map(a => <div className="rounded-lg border border-white/10 px-3 py-2" key={a.id}>
        <Check label={a.name || `Акаунт #${a.id}`} checked={selected.includes(a.id)}
          disabled={!selected.includes(a.id) && (selected.length >= 100 || !assignable(a))}
          onChange={checked => toggle(a.id, checked)} />
        <small className="block text-gray-400">{!a.enabled ? 'Вимкнений' : a.status === 'connected' ? 'Підключений' : 'Не підключений'}
          {' · '}{availabilityNames[a.availability?.state] ?? availabilityNames.unknown}
          {' · '}{roleNames[a.role] ?? 'Без ролі'}{a.mailing_country && ` · ${a.mailing_country}`}
          {assigned.has(a.id) && ' · Зайнятий завданням'}</small>
        {a.availability?.checked_at && <small className="block text-gray-400">
          Перевірено {dateLabel(a.availability.checked_at)} · Остання успішна {dateLabel(a.availability.last_success_at)}
        </small>}
        {diagnosis.get(a.id)?.blocked_until && <small className="block text-amber-200">
          Обмеження Telegram до {dateLabel(diagnosis.get(a.id).blocked_until)}
        </small>}
        {diagnosis.get(a.id)?.last_error && <small className="block text-amber-200">
          Остання помилка: {errors[diagnosis.get(a.id).last_error] ?? 'Помилка завдання'}
        </small>}
      </div>)}
    </div>
    {!shown.length && <p className="text-sm text-gray-400">Акаунтів на цій сторінці немає.</p>}
    <PanePages page={page} size={size} length={shown.length} onPage={setPage} />
      </div>
      <div className="min-w-0 space-y-3 rounded-xl border border-[#a3ff12]/25 p-3">
        <h3 className="font-semibold">Вибрано для розсилки</h3>
        <strong className="text-sm">{selected.length} / 100 вибрано</strong>
        <button className={button + ' ml-3'} type="button" disabled={!selected.length}
          onClick={() => { setSelected([]); setPage(0) }}>Зняти весь вибір</button>
        <ul className="max-h-80 space-y-2 overflow-y-auto">
          {selected.map(id => <li key={id} className="flex items-center justify-between gap-2 rounded-lg bg-white/5 p-2 text-sm">
            <span>{accounts.find(account => account.id === id)?.name ?? `Акаунт #${id}`}</span>
            <button type="button" className={button} onClick={() => toggle(id, false)}>Прибрати</button>
          </li>)}
        </ul>
        {!selected.length && <p className="text-sm text-gray-400">Акаунтів не вибрано.</p>}
      </div>
    </div>
    <div className="flex flex-wrap items-end gap-2">
      <Field label="Акаунт для синхронізації членства"><select className={input} value={syncId} onChange={e => {
        setSyncId(e.target.value)
        setCountryDraft(accounts.find(account => String(account.id) === e.target.value)?.mailing_country ?? '')
      }}>
        <option value="">Вибрати акаунт</option>{accounts.filter(assignable).map(a => <option key={a.id} value={a.id}>{a.name}</option>)}
      </select></Field>
      <button className={button} type="button" disabled={!syncId} onClick={() => perform(async () => {
        if (!window.confirm('Оновити членство та права цього акаунта через Telegram?')) return
        await request(`accounts/${syncId}/chats/sync`, { method: 'POST' })
        return 'Членство та права оновлено.'
      })}>Синхронізувати членство</button>
      <button className={button} type="button" disabled={!syncId} onClick={() => perform(async () => {
        if (!window.confirm('Перевірити підключення вибраного акаунта через Telegram?')) return
        await request(`accounts/${syncId}/check`, { method: 'POST' })
        return 'Результат перевірки оновлено.'
      })}>Перевірити підключення</button>
    </div>
    {syncId && <form className="flex flex-wrap items-end gap-2" onSubmit={event => {
      event.preventDefault()
      perform(async () => {
        await request(`${root}/accounts/${syncId}/country`, json('PATCH', { country: countryDraft.trim() || null }))
        return 'Країну акаунта збережено.'
      })
    }}>
      <Field label="Країна вибраного акаунта"><input className={input} maxLength={100} value={countryDraft}
        onChange={e => setCountryDraft(e.target.value)} /></Field>
      <button type="submit" className={button}>Зберегти країну</button>
    </form>}
    {syncId && <p className="text-xs text-gray-400">Остання перевірка {dateLabel(accounts.find(account => String(account.id) === syncId)?.availability?.checked_at)}</p>}
    <Field label="Графік рекрутерів"><select className={input} value={hoursId} onChange={e => setHoursId(e.target.value)}>
      <option value="">Вибрати графік</option><option value="role">Спільні години ролі рекрутингу</option>
      {accounts.map(a => <option key={a.id} value={a.id}>{a.name}</option>)}
    </select></Field>
    {hoursId && <HoursLoader key={hoursId} path={hoursId === 'role' ? 'coordinator/role-work-hours/recruiting' : `accounts/${hoursId}/work-hours`}
      request={request} onSave={onHoursSaved} />}
  </div>
}

function ApprovalForm({ chat, approval, policy, request, perform }) {
  const [rules, setRules] = useState(policy?.rules ?? '')
  const [timezone, setTimezone] = useState(policy?.timezone ?? 'Europe/Kyiv')
  const [daily, setDaily] = useState(policy?.max_posts_per_day ?? 1)
  const [allowed, setAllowed] = useState(policy?.enabled ?? false)
  const [confirmed, setConfirmed] = useState(approval.current)
  const [photo, setPhoto] = useState(approval.allow_photo)
  const [video, setVideo] = useState(approval.allow_video)
  const [pdf, setPdf] = useState(approval.allow_document ?? false)
  const [stickers, setStickers] = useState(approval.allow_sticker ?? false)
  const [interval, setInterval] = useState(approval.min_interval_minutes)
  const [hours, setHours] = useState(approval.hours)
  function save(event) {
    event.preventDefault()
    perform(async () => {
      if (confirmed && !window.confirm('Підтвердіть, що адміністрація групи погодила ці рекламні публікації за вказаними правилами.')) return
      const result = await request(`publication-sources/${chat.telegram_chat_id}`, json('PUT', {
        rules, timezone, max_posts_per_day: Number(daily), enabled: allowed,
      }))
      await request(`${root}/sources/${chat.telegram_chat_id}/approval`, json('PUT', {
        enabled: confirmed && allowed, rules_reviewed_at: result.updated_at,
        allow_photo: photo, allow_video: video, allow_document: pdf, allow_sticker: stickers,
        min_interval_minutes: Number(interval), hours,
      }))
      return 'Правила та погодження джерела збережено.'
    })
  }
  return <form onSubmit={save} className="space-y-3">
    <p className={approval.current ? 'text-sm text-[#a3ff12]' : 'text-sm text-amber-300'}>
      {approval.current ? 'Рекламні публікації погоджено' : approval.enabled ? 'Потрібно повторно погодити актуальні правила' : 'Рекламні публікації не погоджено'}
    </p>
    <Field label="Правила конкретної групи"><textarea className={input} required maxLength={4000} value={rules} onChange={e => { setRules(e.target.value); setConfirmed(false) }} /></Field>
    <div className={grid}>
      <Field label="Часовий пояс денної квоти"><input className={input} required value={timezone} onChange={e => { setTimezone(e.target.value); setConfirmed(false) }} /></Field>
      <Field label="Максимум публікацій за добу"><input className={input} required type="number" min="1" max="2" value={daily} onChange={e => { setDaily(e.target.value); setConfirmed(false) }} /></Field>
      <Field label="Мінімальний інтервал у хвилинах"><input className={input} required type="number" min="1" max="10080" value={interval} onChange={e => setInterval(e.target.value)} /></Field>
    </div>
    <Check label="Дозволити рекрутингові публікації у спільному каталозі" checked={allowed} onChange={checked => { setAllowed(checked); if (!checked) setConfirmed(false) }} />
    <Check label="Підтверджую окреме погодження рекламних публікацій" disabled={!allowed} checked={confirmed} onChange={setConfirmed} />
    <Check label="Правила дозволяють фото" checked={photo} onChange={setPhoto} />
    <Check label="Правила дозволяють відео" checked={video} onChange={setVideo} />
    <Check label="Правила дозволяють документи PDF" checked={pdf} onChange={setPdf} />
    <Check label="Правила дозволяють стікери WebP" checked={stickers} onChange={setStickers} />
    <Hours title="Робочі години групи" value={hours} onChange={setHours} />
    <button className={primary}>Зберегти правила й погодження</button>
  </form>
}

function SourceDetails({ chat, request, revision, perform, accountIds, mediaKind }) {
  const result = useData(request, groupType(chat) ? `${root}/sources/${chat.telegram_chat_id}/approval` : null, revision)
  const policyResult = useData(request, groupType(chat) ? route('publication-sources', { chat_id: chat.telegram_chat_id }) : null, revision)
  const policy = policyResult.data?.[0]
  const members = chat.accounts.filter(a => a.role === 'recruiting' && accountIds.includes(a.account_id))
  return <div className="space-y-3 rounded-xl border border-white/10 p-3">
    {!groupType(chat) ? <p className="text-sm text-amber-300">Канали видно в каталозі. Кампанії підтримують тільки групи та супергрупи.</p> : <>
      <p className="text-sm text-gray-300">Членство та права вибраного пулу</p>
      <ul className="max-h-48 space-y-1 overflow-auto text-sm text-gray-400">
        {!members.length && <li>Членство рекрутерів із пулу ще не підтверджено.</li>}
        {members.map(a => {
          const rights = a.rights ?? {}
          const hasMedia = !mediaKind || rights[mediaRights[mediaKind]] === true
          const reason = !a.active ? 'не є учасником' : !a.enabled || !a.available ? 'акаунт недоступний'
            : !rights.can_read || !rights.can_send_text ? 'немає права читання або публікації'
              : !hasMedia ? 'немає права надсилати вибране медіа' : 'є право публікації'
          return <li key={a.account_id}>{a.name} — {reason}</li>
        })}
      </ul>
      <Feedback result={result} />
      <Feedback result={policyResult} />
      {result.data && policyResult.data && <ApprovalForm key={JSON.stringify([result.data, policy])} chat={chat} approval={result.data}
        policy={policy} request={request} perform={perform} />}
    </>}
  </div>
}

export function Sources({ chats, accountIds, selected, setSelected, request, perform, revision, SourceImportPanel, mediaKind, vacancyId }) {
  const groupPicker = useRef(null)
  const [query, setQuery] = useState('')
  const [scope, setScope] = useState('')
  const [page, setPage] = useState(0)
  const [focus, setFocus] = useState(null)
  const historical = scope === 'delivered' || scope === 'failed'
  const history = useData(request, historical ? route(root + '/sources/history', {
    state: scope, q: query, limit: size, offset: page * size,
  }) : null, revision)
  const unpublishedParams = new URLSearchParams([['vacancy_id', vacancyId], ...selected.map(id => ['chat_ids', id])])
  const unpublished = useData(request, vacancyId && selected.length ? root + '/sources/unpublished?' + unpublishedParams : null, revision)
  const catalog = useData(request, historical || (scope === 'selected' && !selected.length) ? null : route(root + '/sources/page', {
    scope: !scope || scope === 'selected' ? 'all' : scope,
    q: query, limit: size, offset: page * size,
    chat_ids: scope === 'selected' ? selected : undefined, account_ids: scope === 'memberships' ? accountIds : undefined,
  }), revision)
  const current = (historical ? history.data : catalog.data) ?? []
  const detail = useData(request, focus ? route(root + '/sources/page', { chat_ids: [focus] }) : null, revision)
  const details = detail.data?.[0]
  function changeScope(value) {
    setScope(value)
    setPage(0)
    groupPicker.current.open = true
  }
  return <div className="space-y-3">
    <div className="mailing-options mailing-group-options">
      <Check label="За чатами вибраних акаунтів" checked={scope === 'memberships'} disabled={!accountIds.length}
        onChange={checked => changeScope(checked ? 'memberships' : '')} />
    </div>
    <div className="flex flex-wrap items-center gap-1.5" role="group" aria-label="Джерело списку груп">
      {[['delivered', 'Доставлені чати'], ['failed', 'Помилки й звірка'], ['', 'З каталогу']].map(([value, label]) =>
        <button key={label} className={button} type="button" aria-pressed={scope === value}
          onClick={() => changeScope(value)}>{label}</button>)}
    </div>
    <SourceImportPanel chats={[...chats, ...current]} paginated compact importPath="/api/chat-mailings/sources/import" />
    <details className="mailing-subpanel" ref={groupPicker}>
    <summary>Вибір груп, пошук і правила</summary>
    <div className={grid}>
      <Field label="Пошук джерел"><input className={input} maxLength={120} value={query} onChange={e => { setQuery(e.target.value); setPage(0) }} /></Field>
      <Field label="Тип джерела"><select className={input} value={scope} onChange={e => changeScope(e.target.value)}>
        <option value="">Усі групи й канали</option><option value="groups">Групи</option><option value="selected">Вибрані</option>
        <option value="memberships">Спільні чати вибраних акаунтів</option>
        <option value="delivered">Історія доставлених</option><option value="failed">Історія помилок і звірки</option>
      </select></Field>
    </div>
    <p className="text-sm text-gray-300">{selected.length} / 100 джерел вибрано</p>
    {unpublished.data && <p className="text-sm text-gray-300">Вакансію ще не опубліковано в погоджених групах: {unpublished.data.count}</p>}
    <Feedback result={unpublished} />
    {historical && <Feedback result={history} />}
    {!historical && <Feedback result={catalog} />}
    <Feedback result={detail} />
    <div className="grid gap-2 sm:grid-cols-2">
      {current.map(chat => {
        const id = chat.telegram_chat_id
        const checked = selected.includes(id)
        return <div key={id} className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-white/10 p-2">
          <Check label={chat.title} disabled={!groupType(chat) || (!checked && selected.length >= 100)} checked={checked}
            onChange={yes => setSelected(yes ? [...selected, id] : selected.filter(item => item !== id))} />
          <button className={button} type="button" aria-label={`Права та правила ${chat.title}`} onClick={() => setFocus(id)}>Права й правила</button>
        </div>
      })}
    </div>
    {!current.length && (!historical || history.data) && <p className="text-sm text-gray-400">Джерел на цій сторінці немає.</p>}
    <PanePages page={page} size={size} length={current.length} onPage={setPage} />
    {details && <SourceDetails key={focus} chat={details} request={request} revision={revision} perform={perform}
      accountIds={accountIds} mediaKind={mediaKind} />}
    </details>
  </div>
}

export function Media({ apiUrl, request, perform, revision, value, onChange }) {
  const metadata = useData(request, value ? `${root}/media/${value}/metadata` : null, revision)
  const storage = useData(request, root + '/storage', revision)
  const selected = metadata.data
  const [file, setFile] = useState(null)
  async function upload() {
    await perform(async () => {
      const saved = await request(root + '/media', { method: 'POST', body: file })
      setFile(null)
      onChange(saved.id)
      return 'Вкладення завантажено.'
    })
  }
  return <div className="space-y-2">
    <Feedback result={metadata} /><Feedback result={storage} />
    <CatalogPicker request={request} revision={revision} path={root + '/media'} label="Збережене вкладення"
      placeholder="Без вкладення" value={value} selected={selected} onChange={id => onChange(id || null)}
      describe={media => `${mediaNames[media.kind]} · ${miB(media.size)} · ${media.id.slice(0, 8)}`} />
    {selected && <div className="space-y-2">
      <p className="text-sm text-gray-400">Розмір вкладення {selected.size.toLocaleString('uk')} байт</p>
      {['photo', 'sticker'].includes(selected.kind) ? <img className="max-h-56 rounded-lg" alt={mediaNames[selected.kind]} src={`${apiUrl}/api/${root}/media/${value}`} />
        : selected.kind === 'document' ? <a className={button} download href={`${apiUrl}/api/${root}/media/${value}`}>Завантажити PDF</a>
          : <video className="max-h-56 rounded-lg" aria-label="Відео кампанії" controls preload="metadata" src={`${apiUrl}/api/${root}/media/${value}`} />}
    </div>}
    <div className="flex flex-wrap items-end gap-2">
      <Field label="Фото PNG/JPEG, відео MP4, PDF або стікер WebP">
        <span className={button + ' cursor-pointer focus-within:ring-2 focus-within:ring-[#a3ff12]'}>
          Вибрати файл
          <input className="sr-only" type="file" accept="image/png,image/jpeg,video/mp4,application/pdf,image/webp"
            onChange={e => setFile(e.target.files[0] ?? null)} />
        </span>
      </Field>
      <button type="button" className={button} disabled={!file} onClick={upload}>Завантажити вкладення</button>
    </div>
    {file && <p className="text-sm text-gray-400">{file.name} · {file.size.toLocaleString('uk')} байт</p>}
    {storage.data && <p className="text-sm text-gray-400">Сховище {miB(storage.data.used_bytes)} із {miB(storage.data.max_bytes)}</p>}
  </div>
}
