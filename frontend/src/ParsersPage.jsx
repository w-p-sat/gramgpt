import { why } from './uiState'
import ActionButton, { ActionForm } from './ActionButton'
import { failedAction } from './buttonActions'
import AccountPicker from './AccountPicker'
import { useEffect, useRef, useState } from 'react'

const root = 'parsers'
const input = 'w-full rounded-lg border border-white/10 bg-[#090b0a] px-3 py-2 text-sm text-white'
const button = 'rounded-lg border border-white/15 px-3 py-2 text-sm text-gray-200 hover:bg-white/10 disabled:opacity-40'
const primary = 'rounded-lg bg-[#a3ff12] px-3 py-2 text-sm font-semibold text-black disabled:opacity-40'
const danger = 'rounded-lg border border-red-400/40 px-3 py-2 text-sm text-red-200 disabled:opacity-40'
const kinds = {
  text: 'Текст', photo: 'Фото', document: 'Документ', poll: 'Опитування', service: 'Службове', other: 'Інше',
}
const statuses = {
  running: 'Виконується', pending: 'Очікує', paused: 'На паузі',
  stopped: 'Зупинено', completed: 'Завершено', failed: 'Помилка',
}
const errorLabels = {
  authorization: 'Помилка авторизації', unauthorized: 'Втрачено авторизацію Telegram',
  rate_limit: 'Telegram обмежив запити', unavailable: 'Тимчасово недоступно',
  storage_limit: 'Досягнуто ліміту сховища', source_unavailable: 'Джерело або доступний акаунт відсутні',
  timeout: 'Вичерпано час очікування', permanent: 'Помилка читання',
  parser_paused: 'Закрито через паузу', parser_stopped: 'Закрито через зупинку',
}
const stopLabels = { date_boundary: 'Досягнуто початку періоду', message_limit: 'Досягнуто ліміту повідомлень', history_end: 'Кінець історії' }
const aiReasons = { telegram_content_not_authorized: 'Передавання історії Telegram до Gemini вимкнено. Для цього потрібен окремий дозвіл на використання контенту.' }
const activeStatuses = new Set(['running', 'paused'])
const tabs = { profiles: 'Профілі', runs: 'Запуски', results: 'Результати' }
const pageSize = 50
const pickerSize = 25
const selectionLimit = 100
const deletionLimit = 500
const ukrainianNumber = new Intl.NumberFormat('uk')
const formatNumber = value => value == null ? '—' : ukrainianNumber.format(value)
const json = (method, value) => ({ method, headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(value) })
const route = (path, query = {}) => {
  const params = new URLSearchParams(Object.entries(query).filter(([, value]) => value !== '' && value != null))
  return path + (params.size ? '?' + params : '')
}
const toLocalInput = value => {
  if (!value) return ''
  const time = new Date(value)
  return new Date(time.getTime() - time.getTimezoneOffset() * 60000).toISOString().slice(0, 16)
}

function useParsersData(request, path, revision, interval = 0) {
  const [snapshot, setSnapshot] = useState(null)
  const manual = useRef(null)
  useEffect(() => {
    if (!path) return
    const controller = new AbortController()
    const polling = { timer: undefined }
    async function load(refreshing = false) {
      try {
        const data = await request(path, { signal: controller.signal })
        if (!controller.signal.aborted) setSnapshot({ path, data, error: null })
      } catch (error) {
        if (!controller.signal.aborted) setSnapshot(previous => ({
          path, data: previous?.path === path ? previous.data : null, error: error.message,
        }))
        if (refreshing) throw error
      } finally {
        if (!refreshing && interval && !controller.signal.aborted) polling.timer = setTimeout(load, interval)
      }
    }
    manual.current = () => load(true)
    load()
    return () => {
      controller.abort()
      clearTimeout(polling.timer)
      manual.current = null
    }
  }, [request, path, revision, interval])
  return { ...(path && snapshot?.path === path ? snapshot : { data: null, error: null }),
    refresh: () => manual.current?.() }
}

function LoadState({ data, error }) {
  if (error) return <p role="alert" className="text-sm text-red-300">{error}</p>
  if (data == null) return <p role="status" className="text-sm text-gray-400">Завантаження…</p>
  return null
}

function PageButtons({ index, hasNext, onChange, label }) {
  return <nav aria-label={label} className="flex flex-wrap items-center gap-3 text-sm">
    <ActionButton type="button" className={button} disabled={index === 0} onClick={() => onChange(index - 1)}>Попередня</ActionButton>
    <span>Сторінка {index + 1}</span>
    <ActionButton type="button" className={button} disabled={!hasNext} onClick={() => onChange(index + 1)}>Наступна</ActionButton>
  </nav>
}

function FilteredPicker({ title, idOf, items, selected, onChange, searchLabel, filterLabel, searchText,
  filters, render, allow, bulk = false, Section }) {
  const [query, setQuery] = useState('')
  const [filter, setFilter] = useState('')
  const [page, setPage] = useState(0)
  const selectedSet = new Set(selected)
  const knownIds = new Set(items.map(idOf))
  const missing = selected.filter(id => !knownIds.has(id))
  const phrase = query.trim().toLocaleLowerCase('uk')
  const matching = items.filter(item => (!phrase || searchText(item).toLocaleLowerCase('uk').includes(phrase)) &&
    (!filter || filters[filter][1](item, selectedSet)))
  const index = Math.min(page, Math.max(0, Math.ceil(matching.length / pickerSize) - 1))
  const candidates = bulk ? matching.filter(item => allow(item) && !selectedSet.has(idOf(item))) : []
  return <Section title={title} badge={<span aria-live="polite" className="text-sm text-gray-300">Вибрано {selected.length} із {selectionLimit}</span>}>
    <div className="grid gap-2 sm:grid-cols-2">
      <label className="space-y-1 text-sm">{searchLabel}
        <input className={input} type="search" value={query} onChange={event => { setQuery(event.target.value); setPage(0) }} />
      </label>
      <label className="space-y-1 text-sm">{filterLabel}
        <select className={input} value={filter} onChange={event => { setFilter(event.target.value); setPage(0) }}>
          <option value="">Усі</option>
          {Object.entries(filters).map(([value, [label]]) => <option key={value} value={value}>{label}</option>)}
        </select>
      </label>
    </div>
    {bulk && <div className="flex flex-wrap gap-2">
      <ActionButton type="button" className={button} disabled={!candidates.length || selected.length >= selectionLimit}
        onClick={() => onChange([...selected, ...candidates.slice(0, selectionLimit - selected.length).map(idOf)])}>
        Вибрати всі доступні за фільтром
      </ActionButton>
      <ActionButton type="button" className={button} disabled={!selected.length} onClick={() => onChange([])}>Зняти вибір акаунтів</ActionButton>
    </div>}
    {missing.length > 0 && <ul className="space-y-2 text-sm text-amber-200">
      {missing.map(id => <li key={id} className="flex flex-wrap items-center gap-2">
        <span>Запис {id} більше недоступний.</span>
        <ActionButton type="button" className={button} onClick={() => onChange(selected.filter(value => value !== id))}>Прибрати з профілю</ActionButton>
      </li>)}
    </ul>}
    {!matching.length && <p className="text-sm text-gray-400">За цим фільтром нічого не знайдено.</p>}
    {matching.length > 0 && <ul className="divide-y divide-white/10">
      {matching.slice(index * pickerSize, (index + 1) * pickerSize).map(item => {
        const id = idOf(item)
        const checked = selectedSet.has(id)
        const toggle = () => onChange(checked ? selected.filter(value => value !== id) : [...selected, id])
        return <li key={id} className="py-2">{render(item, {
          checked, toggle, disabled: !checked && (!allow(item) || selected.length >= selectionLimit),
        })}</li>
      })}
    </ul>}
    {matching.length > pickerSize && <PageButtons index={index} hasNext={(index + 1) * pickerSize < matching.length}
      onChange={setPage} label={title + ' · сторінки'} />}
  </Section>
}

function SourceMembership({ accounts }) {
  const [open, setOpen] = useState(false)
  return <details className="text-xs text-gray-400" onToggle={event => setOpen(event.currentTarget.open)}>
    <summary>Членство й права</summary>
    {open && <ul className="max-h-48 overflow-y-auto">{accounts.map(account => <li key={account.account_id}>
      {account.name} · {account.active ? 'Членство активне' : 'Членство втрачено'} ·{' '}
      {account.rights?.can_read ? 'Є право читання' : 'Без права читання'} · {account.available ? 'Доступний' : 'Недоступний'}
    </li>)}</ul>}
  </details>
}

function ProfileEditor({ initial, catalog, accounts, capabilities, Section, SourceImportPanel, onSave, onPermission,
  busy, chatTypeLabels }) {
  const [form, setForm] = useState(() => ({
    ...initial, keywords: (initial.keywords ?? []).join('\n'),
    date_from: toLocalInput(initial.date_from), date_to: toLocalInput(initial.date_to),
    period: initial.date_from || initial.date_to ? 'fixed' : 'rolling',
    scheduled: initial.interval_minutes != null, interval_minutes: initial.interval_minutes ?? 60,
  }))
  const change = (key, value) => setForm(previous => ({ ...previous, [key]: value }))
  const [accountPicker, setAccountPicker] = useState(false)
  const accountIds = new Set(form.account_ids)
  const phrases = [...new Set(form.keywords.split('\n').map(value => value.trim()).filter(Boolean))]
  const validPhrases = phrases.length <= 30 && phrases.every(value => value.length <= 100)
  const options = Object.keys(kinds)
  const number = (title, key, min, max) => <label className="space-y-1 text-sm" key={key}>{title}
    <input type="number" required step="1" min={min} max={max} className={input} value={form[key]}
      onChange={event => change(key, event.target.value)} />
  </label>

  function submit(event) {
    event.preventDefault()
    if (!validPhrases || !form.account_ids.length || !form.chat_ids.length || !form.name.trim()) return
    const absolute = !form.scheduled && form.period === 'fixed'
    return onSave({
      name: form.name.trim(), account_ids: form.account_ids, chat_ids: form.chat_ids, keywords: phrases, kinds: form.kinds,
      date_from: absolute && form.date_from ? new Date(form.date_from).toISOString() : null,
      date_to: absolute && form.date_to ? new Date(form.date_to).toISOString() : null,
      lookback_days: Number(form.lookback_days), max_messages_per_source: Number(form.max_messages_per_source),
      retention_days: Number(form.retention_days), interval_minutes: form.scheduled ? Number(form.interval_minutes) : null,
    })
  }

  return <>
    <ActionForm className="space-y-4" onSubmit={submit}>
      <fieldset disabled={busy} className="space-y-4 disabled:opacity-70">
        <Section title="Налаштування профілю">
          <label className="space-y-1 text-sm">Назва профілю
            <input required maxLength={100} className={input} value={form.name} onChange={event => change('name', event.target.value)} />
          </label>
          <label className="space-y-1 text-sm">Ключові слова та фрази
            <textarea className={input} rows="3" maxLength={3030} value={form.keywords} onChange={event => change('keywords', event.target.value)} />
          </label>
          <p className={'text-xs ' + (validPhrases ? 'text-gray-400' : 'text-red-300')}>
            Одна фраза на рядок. До 30 фраз по 100 символів. {phrases.length} із 30.
          </p>
          <fieldset className="flex flex-wrap gap-3 text-sm">
            <legend className="mb-2">Типи повідомлень</legend>
            {options.map(kind => <label key={kind} className="flex gap-1">
              <input type="checkbox" checked={form.kinds.includes(kind)} onChange={event => change('kinds', event.target.checked
                ? [...form.kinds, kind] : form.kinds.filter(value => value !== kind))} />{kinds[kind]}
            </label>)}
          </fieldset>
          <p className="text-xs text-gray-400">Якщо типи не вибрано, враховуються всі.</p>
          <div className="grid gap-2 sm:grid-cols-2">
            <label className="space-y-1 text-sm">Режим запуску
              <select className={input} value={String(form.scheduled)} onChange={event => change('scheduled', event.target.value === 'true')}>
                <option value="false">Ручний</option><option value="true">За розкладом</option>
              </select>
            </label>
            {!form.scheduled && <label className="space-y-1 text-sm">Період збору
              <select className={input} value={form.period} onChange={event => change('period', event.target.value)}>
                <option value="rolling">Останні дні</option><option value="fixed">Задані дати</option>
              </select>
            </label>}
            {form.scheduled && number('Інтервал розкладу, хв', 'interval_minutes', 1, 10080)}
            {(form.scheduled || form.period === 'rolling') && number('Глибина збору, дні', 'lookback_days', 1, 7)}
            {!form.scheduled && form.period === 'fixed' && ['date_from', 'date_to'].map((key, index) =>
              <label key={key} className="space-y-1 text-sm">{index ? 'Кінець періоду' : 'Початок періоду'}
                <input type="datetime-local" required className={input} value={form[key]} onChange={event => change(key, event.target.value)} />
              </label>)}
            {number('Ліміт повідомлень на джерело', 'max_messages_per_source', 1, 1000)}
            {number('Зберігати результати, дні', 'retention_days', 1, 365)}
          </div>
          <p className="text-xs text-gray-400">Ліміт охоплює прочитані повідомлення. Після фільтрації результатів може бути менше.</p>
          {form.scheduled && <p className="text-xs text-gray-400">Розклад використовує останні дні й працює, коли координатор запущено.</p>}
          <p className="text-sm text-gray-300">AI-класифікація{' '}
            {capabilities?.ai_status === 'blocked'
              ? <span className="text-amber-200">заблокована. {aiReasons[capabilities.ai_reason] ?? 'Сервер заборонив AI-обробку.'}</span>
              : <span>{capabilities?.ai_status === 'available' ? 'доступна' : 'стан невідомий'}</span>}
          </p>
        </Section>
        <Section title="Telegram-акаунти">
          <ActionButton type="button" className={button} onClick={() => setAccountPicker(true)}>Вибрати акаунти</ActionButton>
          <span> · Вибрано {form.account_ids.length}</span>
          {accountPicker && <AccountPicker accounts={accounts} selected={form.account_ids}
            onConfirm={ids => change('account_ids', ids)} onClose={() => setAccountPicker(false)} />}
        </Section>
        <FilteredPicker Section={Section} title="Джерела з каталогу" items={catalog} idOf={chat => chat.telegram_chat_id}
          selected={form.chat_ids} onChange={value => change('chat_ids', value)}
          searchLabel="Пошук джерел" filterLabel="Фільтр джерел"
          searchText={chat => [chat.title, chat.username && '@' + chat.username, chat.telegram_chat_id].join(' ')} allow={() => true}
          filters={{
            allowed: ['З дозволом парсера', chat => chat.permissions.parser_read],
            denied: ['Без дозволу парсера', chat => !chat.permissions.parser_read],
            groups: ['Групи', chat => chat.chat_type !== 'channel'],
            channels: ['Канали', chat => chat.chat_type === 'channel'],
            selected: ['Вибрані', (chat, ids) => ids.has(chat.telegram_chat_id)],
          }} render={(chat, selection) => {
            const members = chat.accounts.filter(account => account.active)
            const readers = members.filter(account => account.rights?.can_read)
            const picked = readers.filter(account => accountIds.has(account.account_id) && account.available && account.role === 'monitoring')
            return <div className="space-y-1">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <label className="flex items-center gap-2 text-sm">
                  <input type="checkbox" checked={selection.checked} disabled={selection.disabled} onChange={selection.toggle} />{chat.title}
                </label>
                <label className="flex items-center gap-2 text-sm">
                  <input type="checkbox" checked={chat.permissions.parser_read}
                    aria-label={'Дозвіл парсера для ' + chat.title}
                    onChange={event => onPermission(chat.telegram_chat_id, event.target.checked)} />
                  {chat.permissions.parser_read ? 'Збір дозволено' : 'Збір вимкнено'}
                </label>
              </div>
              <p className="text-xs text-gray-400">{chatTypeLabels[chat.chat_type]} · {chat.username ? '@' + chat.username + ' · ' : ''}{chat.telegram_chat_id}
                {' · '}Членство {members.length} · Читання {readers.length} · Вибрані з доступом {picked.length}</p>
              {chat.accounts.length > 0 && <SourceMembership accounts={chat.accounts} />}
            </div>
          }} />
        <ActionButton type="submit" className={primary} disabled={!form.account_ids.length || !form.chat_ids.length || !validPhrases}>
          Зберегти профіль
        </ActionButton>
      </fieldset>
    </ActionForm>
    <SourceImportPanel chats={catalog} importPath="/api/parsers/sources/import" />
  </>
}

function RunProgress({ run, errors, Section, nameOf, formatDate }) {
  const counts = run.totals
  const ended = run.sources.filter(source => source.status !== 'pending').length
  const metrics = [
    ['Оброблені джерела', ended + ' із ' + run.sources.length],
    ['Прочитані повідомлення', formatNumber(counts.scanned)],
    ['Знайдено', formatNumber(counts.saved)],
    ['Дублікати', formatNumber(counts.duplicates)],
    ['Відфільтровано', formatNumber(counts.filtered)],
    ['Пропущено', formatNumber(counts.skipped)],
  ]
  return <>
    <Section title={'Запуск №' + run.id} badge={<span role="status">{statuses[run.status] ?? 'Невідомий стан'}</span>}>
      <dl className="grid grid-cols-2 gap-2 sm:grid-cols-3 xl:grid-cols-6">
        {metrics.map(([label, value]) => <div key={label} className="rounded-lg bg-white/5 p-2">
          <dt className="text-xs text-gray-400">{label}</dt><dd className="text-lg font-semibold">{value}</dd>
        </div>)}
      </dl>
      {counts.duplicates == null && <p className="text-xs text-gray-400">Для цього історичного запуску кількість дублікатів невідома.</p>}
      <progress aria-label="Оброблені джерела" className="w-full accent-lime-400" value={ended} max={run.sources.length || 1} />
      <div className="overflow-x-auto"><table className="w-full min-w-[620px] text-left text-sm">
        <thead className="text-xs text-gray-400"><tr>{['Джерело', 'Стан завдання', 'Прочитано', 'Знайдено', 'Дублікати', 'Підсумок']
          .map(title => <th scope="col" className="p-2" key={title}>{title}</th>)}</tr></thead>
        <tbody className="divide-y divide-white/10">
          {run.sources.map(source => <tr key={source.chat_id}>
            <td className="p-2">{nameOf(source.chat_id)}</td>
            <td className="p-2">{statuses[source.status === 'pending' ? source.task_status ?? source.status : source.status]}</td>
            <td className="p-2">{formatNumber(source.scanned)}</td>
            <td className="p-2">{formatNumber(source.saved)}</td>
            <td className="p-2">{formatNumber(source.duplicates)}</td>
            <td className="p-2 text-xs text-gray-400">{errorLabels[source.last_error] ?? stopLabels[source.stop_reason] ?? '—'}</td>
          </tr>)}
        </tbody>
      </table></div>
    </Section>
      <Section title="Журнал помилок парсера">
      <LoadState {...errors} />
      {errors.data?.length === 0 && <p className="text-sm text-gray-400">Помилок немає.</p>}
      {errors.data?.length > 0 && <ul className="space-y-2 text-sm">
        {errors.data.map((error, index) => <li key={index} className="rounded-lg border border-white/10 p-2">
          {nameOf(error.chat_id)} · {errorLabels[error.category] ?? 'Помилка виконання'}
          {error.attempt != null && ' · спроба ' + error.attempt} · {formatDate(error.occurred_at)}
        </li>)}
      </ul>}
    </Section>
  </>
}

function ClassificationCell({ row }) {
  if (!row.classification) return <span className="text-gray-400">{row.ai_status === 'blocked' ? 'AI заблоковано' : 'Результат очікується'}</span>
  const result = row.classification
  return <div className="space-y-1">
    <p>{result.is_job_seeker ? 'Шукає роботу' : 'Пошук роботи не виявлено'}</p>
    <p className="text-gray-400">{result.occupation ?? '—'} · {result.country ?? '—'}</p>
    {result.confidence != null && <p>Упевненість {Math.round(result.confidence * 100)}%</p>}
    {result.reason && <p className="text-gray-400">{result.reason}</p>}
  </div>
}

function ResultTable({ run, request, apiUrl, Section, nameOf, formatDate, openNeuro, action, busy }) {
  const [searchField, setSearchField] = useState('')
  const [filters, setFilters] = useState({ q: '', chat_id: '', kind: '', date_from: '', date_to: '', sort: 'newest' })
  const [page, setPage] = useState(0)
  const [selected, setSelected] = useState([])
  const [revision, refresh] = useState(0)
  function filter(key, value) {
    setFilters(previous => ({ ...previous, [key]: value }))
    setPage(0)
    setSelected([])
  }
  const query = {
    ...filters,
    date_from: filters.date_from && new Date(filters.date_from).toISOString(),
    date_to: filters.date_to && new Date(filters.date_to).toISOString(),
  }
  const invalidDates = query.date_from && query.date_to && query.date_from >= query.date_to
  const base = root + '/runs/' + run.id
  const result = useParsersData(request, invalidDates ? null : route(base + '/results', {
    ...query, limit: pageSize, offset: page * pageSize,
  }), revision, run.status === 'running' ? 5000 : 0)
  const rows = result.data?.items ?? []
  const total = result.data?.total ?? 0
  const selectedSet = new Set(selected)
  const candidates = rows.filter(row => !selectedSet.has(row.record_id))
  const canDelete = !activeStatuses.has(run.status)

  function remove() {
    if (!window.confirm('Видалити вибрані результати із запуску №' + run.id + '?')) return
    return action(() => request(base + '/results/delete', json('POST', { record_ids: selected })), response => {
      setPage(0)
      setSelected([])
      refresh(value => value + 1)
      return 'Видалено результатів: ' + response.deleted
    })
  }

  return <Section title={'Результати запуску №' + run.id}>
    <ActionForm className="flex flex-wrap items-end gap-2" onSubmit={event => { event.preventDefault(); filter('q', searchField.trim()) }}>
      <label className="min-w-60 flex-1 text-sm">Пошук у результатах
        <input type="search" className={input} maxLength={100} value={searchField} onChange={event => setSearchField(event.target.value)} />
      </label>
      <ActionButton type="submit" className={button}>Шукати</ActionButton>
      {filters.q && <ActionButton type="button" className={button} onClick={() => { setSearchField(''); filter('q', '') }}>Скинути пошук</ActionButton>}
    </ActionForm>
    <div className="grid gap-2 sm:grid-cols-2 xl:grid-cols-5">
      <label className="text-sm">Джерело результатів
        <select className={input} value={filters.chat_id} onChange={event => filter('chat_id', event.target.value)}>
          <option value="">Усі джерела</option>
          {run.sources.map(source => <option key={source.chat_id} value={source.chat_id}>{nameOf(source.chat_id)}</option>)}
        </select>
      </label>
      <label className="text-sm">Тип результатів
        <select className={input} value={filters.kind} onChange={event => filter('kind', event.target.value)}>
          <option value="">Усі типи</option>{Object.entries(kinds).map(([kind, text]) => <option key={kind} value={kind}>{text}</option>)}
        </select>
      </label>
      <label className="text-sm">Сортування
        <select className={input} value={filters.sort} onChange={event => filter('sort', event.target.value)}>
          <option value="newest">Спочатку новіші</option><option value="oldest">Спочатку старіші</option>
        </select>
      </label>
      <label className="text-sm">Результати від
        <input className={input} type="datetime-local" value={filters.date_from} onChange={event => filter('date_from', event.target.value)} />
      </label>
      <label className="text-sm">Результати до
        <input className={input} type="datetime-local" value={filters.date_to} onChange={event => filter('date_to', event.target.value)} />
      </label>
    </div>
    {invalidDates ? <p role="alert" className="text-sm text-red-300">Початок інтервалу має передувати кінцю.</p> : <LoadState {...result} />}
    <div className="flex flex-wrap items-center gap-2 text-sm">
      <span aria-live="polite">У вибірці {result.data ? formatNumber(total) : '—'} · Вибрано {selected.length}</span>
      <ActionButton type="button" className={button} disabled={!candidates.length || selected.length >= deletionLimit}
        onClick={() => setSelected([...selected, ...candidates.slice(0, deletionLimit - selected.length).map(row => row.record_id)])}>
        Вибрати сторінку
      </ActionButton>
      <ActionButton type="button" className={button} disabled={!selected.length} onClick={() => setSelected([])}>Зняти вибір результатів</ActionButton>
      <ActionButton type="button" className={danger} disabled={!selected.length || !canDelete || busy} onClick={remove}>Видалити вибрані</ActionButton>
    </div>
    {!canDelete && <p className="text-xs text-gray-400">Видалення доступне після завершення або зупинки запуску.</p>}
    {!invalidDates && result.data && total > 0 && <div className="flex flex-wrap items-center gap-2 text-sm">
      <span>Експорт відфільтрованих результатів</span>
      {['csv', 'xlsx', 'json'].map(format => <a key={format} className={button}
        href={apiUrl + '/api/' + route(base + '/export', { ...query, format })}>{format.toUpperCase()}</a>)}
    </div>}
    {result.data && total === 0 && <p className="text-sm text-gray-400">За цими фільтрами результатів немає.</p>}
    {!!rows.length && <div className="overflow-x-auto"><table className="w-full min-w-[760px] text-left text-sm">
      <thead className="text-xs text-gray-400"><tr>{['Вибір', 'Дата', 'Джерело', 'Повідомлення', 'Класифікація']
        .map(title => <th key={title} scope="col" className="p-2">{title}</th>)}</tr></thead>
      <tbody className="divide-y divide-white/10">{rows.map(row => <tr key={row.record_id} className="align-top">
        <td className="p-2"><input type="checkbox" aria-label={'Вибрати повідомлення ' + row.message_id}
          checked={selectedSet.has(row.record_id)} disabled={!selectedSet.has(row.record_id) && selected.length >= deletionLimit}
          onChange={event => setSelected(event.target.checked
            ? [...selected, row.record_id] : selected.filter(id => id !== row.record_id))} /></td>
        <td className="whitespace-nowrap p-2">{formatDate(row.published_at)}</td>
        <td className="p-2"><p>{nameOf(row.chat_id)}</p>
          <ActionButton type="button" className="text-xs text-[#a3ff12] underline disabled:opacity-40" disabled={busy}
            onClick={() => action(() => request(root + '/sources/' + row.chat_id + '/neuro'), source => { openNeuro(source) })}>
              Відкрити в AI-коментуванні
          </ActionButton>
        </td>
        <td className="max-w-lg whitespace-pre-wrap break-words p-2">
          <span className="text-xs text-gray-400">{kinds[row.kind] ?? 'Інший тип'} · #{row.message_id}</span>
          <p>{row.content || 'Без тексту'}</p>
        </td>
        <td className="p-2"><ClassificationCell row={row} /></td>
      </tr>)}</tbody>
    </table></div>}
    {(page > 0 || total > pageSize) && <PageButtons index={page} hasNext={(page + 1) * pageSize < total}
      onChange={setPage} label="Сторінки результатів" />}
  </Section>
}

const freshProfile = {
  name: '', keywords: [], kinds: [], account_ids: [], chat_ids: [],
  lookback_days: 7, max_messages_per_source: 1000, retention_days: 30, interval_minutes: null,
}
const profilePageSize = 20
const historyPageSize = 20

export default function ParsersPage({ Section, SourceImportPanel, request, apiUrl, formatDate,
  chatTypeLabels, openCoordinator, openNeuro }) {
  const [tab, setTab] = useState('profiles')
  const [profileId, setProfileId] = useState(() => Number(localStorage.getItem('gramgpt_parser_profile')) || null)
  const [editor, setEditor] = useState(null)
  const [editorKey, setEditorKey] = useState(0)
  const [profilePage, setProfilePage] = useState(0)
  const [historyPage, setHistoryPage] = useState(0)
  const [chosenRun, setChosenRun] = useState(null)
  const [revision, refresh] = useState(0)
  const [catalogRevision, refreshCatalog] = useState(0)
  const [busy, setBusy] = useState(false)
  const [notice, setNotice] = useState(null)
  const catalog = useParsersData(request, root + '/sources', catalogRevision)
  const accounts = useParsersData(request, 'accounts', catalogRevision)
  const capabilities = useParsersData(request, root + '/capabilities', 0)
  const profiles = useParsersData(request, tab === 'profiles' ? route(root + '/profiles', {
    limit: profilePageSize + 1, offset: profilePage * profilePageSize,
  }) : null, revision)
  const viewingRuns = tab !== 'profiles'
  const profile = useParsersData(request, profileId ? root + '/profiles/' + profileId : null, revision, viewingRuns ? 5000 : 0)
  const coordinator = useParsersData(request, viewingRuns ? 'coordinator/status' : null, revision, 4000)
  const latest = useParsersData(request, profileId && viewingRuns ? route(root + '/runs', {
    profile_id: profileId, limit: historyPageSize + 1,
  }) : null, revision, 3000)
  const olderRuns = useParsersData(request, profileId && tab === 'runs' && historyPage > 0 ? route(root + '/runs', {
    profile_id: profileId, limit: historyPageSize + 1, offset: historyPage * historyPageSize,
  }) : null, revision)
  const history = historyPage === 0 ? latest : olderRuns
  const latestRun = latest.data?.[0]
  const selectedRun = (chosenRun?.profileId === profileId ? chosenRun.id : null) ?? latestRun?.id
  const run = useParsersData(request, viewingRuns && selectedRun ? root + '/runs/' + selectedRun : null, revision, 2500)
  const errors = useParsersData(request, tab === 'runs' && selectedRun ? root + '/runs/' + selectedRun + '/errors' : null, revision, 5000)
  const titles = new Map((catalog.data ?? []).map(chat => [chat.telegram_chat_id, chat.title]))
  const nameOf = id => titles.get(id) ?? 'Джерело ' + id
  const inUse = latestRun && activeStatuses.has(latestRun.status)
  const canRun = coordinator.data?.running && !coordinator.data?.paused && coordinator.data?.automation.enabled &&
    !coordinator.data?.automation.emergency_stopped

  function selectProfile(id) {
    if (id == null) localStorage.removeItem('gramgpt_parser_profile')
    else localStorage.setItem('gramgpt_parser_profile', String(id))
    setProfileId(id)
    setEditor(null)
    setHistoryPage(0)
    setChosenRun(null)
    setEditorKey(value => value + 1)
  }

  function newEditor(initial) {
    setEditor(initial)
    setEditorKey(value => value + 1)
  }

  async function action(operation, complete) {
    setBusy(true)
    setNotice(null)
    try {
      const value = await operation()
      const message = complete?.(value)
      if (message) setNotice({ message })
      refresh(existing => existing + 1)
    } catch (error) {
      setNotice({ message: error.message, error: true })
      return failedAction(error)
    } finally {
      setBusy(false)
    }
  }

  function save(options) {
    const create = editor != null || !profileId
    const path = root + '/profiles' + (create ? '' : '/' + profileId)
    return action(() => request(path, json(create ? 'POST' : 'PUT', options)), saved => {
      selectProfile(saved.id)
      if (create) setProfilePage(0)
      return create ? 'Профіль створено.' : 'Зміни профілю збережено.'
    })
  }

  function removeProfile() {
    if (!window.confirm('Видалити профіль «' + profile.data.name + '» та його історію й результати?')) return
    return action(() => request(root + '/profiles/' + profileId, { method: 'DELETE' }), () => {
      selectProfile(null)
      setProfilePage(0)
      return 'Профіль видалено.'
    })
  }

  function permission(chatId, allowed) {
    return action(() => request('chats/' + chatId + '/permissions/parser_read', json('PUT', { allowed })), () => {
      refreshCatalog(value => value + 1)
      return allowed ? 'Дозвіл на збір увімкнено.' : 'Дозвіл на збір відкликано.'
    })
  }

  function chooseRun(id, view = 'runs') {
    setChosenRun({ id, profileId })
    setTab(view)
  }

  function start() {
    return action(() => request(root + '/profiles/' + profileId + '/start', { method: 'POST' }), started => {
      chooseRun(started.id)
      setHistoryPage(0)
      return 'Запуск №' + started.id + ' додано до черги.'
    })
  }

  function control(operation) {
    return action(() => request(root + '/runs/' + selectedRun + '/control/' + operation, { method: 'POST' }),
      updated => 'Запуск №' + updated.id + ' · ' + statuses[updated.status])
  }

  function emergency() {
      if (!window.confirm('Аварійно зупинити автоматизацію GramGPT, включно з AI-коментуванням?')) return
    return action(() => request('coordinator/emergency-stop', { method: 'POST' }), () => 'Автоматизацію аварійно зупинено.')
  }

  const profileOptions = editor ?? profile.data ?? (profileId ? null : freshProfile)
  const editorVersion = editor ? 'draft' : JSON.stringify({ ...profileOptions, next_run_at: undefined })
  return <div className="space-y-4 pb-10">
    <header className="flex flex-wrap items-center justify-between gap-3">
      <div><h2 className="text-xl font-bold">Парсинг Telegram</h2>
        <p className="text-sm text-gray-400">{profile.data ? 'Активний профіль · ' + profile.data.name : 'Активний профіль не вибрано'}</p></div>
      <ActionButton type="button" className={button} onClick={openCoordinator}>Глобальний координатор</ActionButton>
    </header>
    <nav aria-label="Розділи парсера" className="flex flex-wrap gap-2">
      {Object.entries(tabs).map(([id, label]) => <ActionButton type="button" key={id} aria-pressed={tab === id}
        disabled={busy} className={tab === id ? primary : button}
        onClick={() => { setTab(id); setNotice(null) }}>{label}</ActionButton>)}
    </nav>
    {notice && <p role={notice.error ? 'alert' : 'status'} className={notice.error ? 'text-red-300' : 'text-[#a3ff12]'}>{notice.message}</p>}

    {tab === 'profiles' && <>
      <Section title="Профілі парсингу">
        <div className="flex flex-wrap gap-2">
          <ActionButton type="button" className={primary} disabled={busy} onClick={() => newEditor(freshProfile)}>Новий профіль</ActionButton>
          <ActionButton type="button" className={button} disabled={busy || !profile.data} onClick={() => newEditor({
            ...profile.data, name: profile.data.name.slice(0, 91) + ' (копія)',
          })}>Копіювати профіль</ActionButton>
          <ActionButton type="button" className={danger} disabled={busy || !profile.data} onClick={removeProfile}>Видалити профіль</ActionButton>
          {editor && profile.data && <ActionButton type="button" className={button} disabled={busy}
            onClick={() => selectProfile(profileId)}>Повернутися до активного профілю</ActionButton>}
          <ActionButton type="button" className={button} disabled={busy}
            onClick={() => Promise.all([catalog.refresh(), accounts.refresh()])}>Оновити акаунти й каталог</ActionButton>
        </div>
        <LoadState {...profiles} />
        {profiles.data?.length === 0 && <p className="text-sm text-gray-400">На цій сторінці профілів немає.</p>}
        {profiles.data?.length > 0 && <ul className="divide-y divide-white/10">
          {profiles.data.slice(0, profilePageSize).map(item => <li key={item.id} className="flex flex-wrap items-center gap-2 py-2 text-sm">
            <ActionButton type="button" aria-pressed={profileId === item.id} disabled={busy}
              className={profileId === item.id ? primary : button} onClick={() => selectProfile(item.id)}>{item.name}</ActionButton>
            <span className="text-gray-400">{item.account_ids.length} акаунтів · {item.chat_ids.length} джерел
              {item.next_run_at && ' · наступний за розкладом ' + formatDate(item.next_run_at)}</span>
          </li>)}
        </ul>}
        {(profilePage > 0 || profiles.data?.length > profilePageSize) && <PageButtons
          index={profilePage} hasNext={profiles.data?.length > profilePageSize} onChange={setProfilePage} label="Сторінки профілів" />}
        {profileId && <LoadState {...profile} />}
        {editor && <p className="text-sm text-gray-300">Новий профіль. Збережіть його, щоб зробити активним.</p>}
      </Section>
      <LoadState {...accounts} />
      <LoadState {...catalog} />
      {capabilities.error && <LoadState {...capabilities} />}
      {profileOptions && accounts.data && catalog.data && <ProfileEditor key={editorKey + ':' + editorVersion}
        initial={profileOptions} catalog={catalog.data} accounts={accounts.data} capabilities={capabilities.data}
        Section={Section} SourceImportPanel={SourceImportPanel} onSave={save} onPermission={permission}
        chatTypeLabels={chatTypeLabels} busy={busy} />}
    </>}

    {viewingRuns && !profileId && <p className="text-sm text-gray-400">Спочатку виберіть профіль у розділі «Профілі».</p>}
    {tab === 'runs' && profileId && <>
      <Section title="Керування запуском">
        <LoadState {...coordinator} />
        {coordinator.data && <p role="status" className="text-sm text-gray-300">
          {coordinator.data.automation.emergency_stopped ? 'Автоматизацію аварійно зупинено.' :
          !coordinator.data.automation.enabled ? 'Загальну автоматизацію вимкнено. Її можна ввімкнути в менеджері завдань.' :
              coordinator.data.paused ? 'Координатор на паузі.' :
                coordinator.data.running ? 'Координатор працює.' : 'Координатор зупинено.'}
        </p>}
        <div className="flex flex-wrap gap-2">
          {coordinator.data?.automation.enabled && !coordinator.data.running && !coordinator.data.automation.emergency_stopped &&
            <ActionButton type="button" className={button} disabled={busy || coordinator.data.paused}
              onClick={() => action(() => request('coordinator/start', { method: 'POST' }), () => 'Координатор запущено.')}>
              Запустити координатор
            </ActionButton>}
          <ActionButton type="button" className={primary} disabled={busy || !profile.data || !latest.data || !canRun || inUse} onClick={start}>Запустити парсинг</ActionButton>
          <ActionButton type="button" className={button} disabled={busy || run.data?.status !== 'running'} onClick={() => control('pause')}>Призупинити запуск</ActionButton>
          <ActionButton type="button" className={button} disabled={busy || !canRun || run.data?.status !== 'paused'} onClick={() => control('resume')}>Відновити запуск</ActionButton>
          <ActionButton type="button" className={button} disabled={busy || !activeStatuses.has(run.data?.status)} onClick={() => control('stop')}>Зупинити запуск</ActionButton>
          <ActionButton type="button" className={danger} disabled={busy || !coordinator.data || coordinator.data.automation.emergency_stopped} disabledReason={why([[busy, 'Недоступно: виконується інша операція, зачекайте.'], [!coordinator.data, 'Недоступно: стан координатора ще завантажується.'], [coordinator.data?.automation.emergency_stopped, 'Недоступно: аварійну зупинку вже виконано.']])}
            onClick={emergency}>Аварійна зупинка</ActionButton>
          {inUse && latestRun.id !== selectedRun && <ActionButton type="button" className={button} onClick={() => chooseRun(latestRun.id)}>Поточний запуск</ActionButton>}
          {run.data && <ActionButton type="button" className={button} onClick={() => chooseRun(run.data.id, 'results')}>Переглянути результати</ActionButton>}
        </div>
        {profile.data?.next_run_at && <p className="text-sm text-gray-400">Наступний за розкладом {formatDate(profile.data.next_run_at)}</p>}
      </Section>
      <Section title="Історія запусків">
        <LoadState {...history} />
        {history.data?.length === 0 && <p className="text-sm text-gray-400">Запусків на цій сторінці немає.</p>}
        {history.data?.length > 0 && <ul className="divide-y divide-white/10">
          {history.data.slice(0, historyPageSize).map(item => <li key={item.id} className="flex flex-wrap items-center gap-2 py-2 text-sm">
            <ActionButton type="button" aria-pressed={selectedRun === item.id}
              className={selectedRun === item.id ? primary : button} onClick={() => chooseRun(item.id)}>Запуск №{item.id}</ActionButton>
            <span>{statuses[item.status]} · {item.trigger === 'schedule' ? 'За розкладом' : 'Вручну'} · {formatDate(item.created_at)}</span>
          </li>)}
        </ul>}
        {(historyPage > 0 || history.data?.length > historyPageSize) && <PageButtons index={historyPage}
          hasNext={history.data?.length > historyPageSize} onChange={setHistoryPage} label="Сторінки запусків" />}
      </Section>
      {selectedRun && <LoadState {...run} />}
      {run.data && <RunProgress run={run.data} errors={errors} Section={Section} nameOf={nameOf} formatDate={formatDate} />}
    </>}
    {tab === 'results' && profileId && <>
      <LoadState {...latest} />
      {latest.data?.length === 0 && <p className="text-sm text-gray-400">Для профілю ще немає запусків.</p>}
      {selectedRun && <LoadState {...run} />}
      {run.data && <ResultTable key={run.data.id} run={run.data} request={request} apiUrl={apiUrl}
        Section={Section} nameOf={nameOf} formatDate={formatDate} openNeuro={openNeuro} action={action} busy={busy} />}
    </>}
  </div>
}
