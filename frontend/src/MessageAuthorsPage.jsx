import { Fragment, useCallback, useEffect, useMemo, useRef, useState } from 'react'
import ActionButton from './ActionButton'
import AccountPicker from './AccountPicker'
import { failedAction } from './buttonActions'
import { useAccountDirectory, useStoredState } from './accountStatus'
import { useDraftState } from './uiHooks'
import { SaveState } from './StatusBadge'
import { dateLabel } from './mailingData'
import { Badge, Card, Empty, Field, Progress, Segmented, Spinner, Stat, Switch, Tabs } from './OpsUi'
import { commonReasons, downloadFile, eventLabels, jobStatusLabels, opsRequest, requestKey, usePolling, zonedToIso } from './operationsData'
import { dedupeText, defaultFilters, duration, parseSources, periods, sourceErrors, sourceStatusTone } from './authorSources'
import './messageAuthors.css'

const base = 'message-authors'
const zones = ['Europe/Kyiv', 'Europe/Warsaw', 'Europe/Berlin', 'Europe/London', 'UTC']
const emptyDraft = {
  name: null, account_id: null, sources_text: '', period: 'all', since: '', until: '', timezone: 'Europe/Kyiv',
  limit_mode: 'none', max_messages: '1000', filters: defaultFilters, check_id: null,
}
const permissionLabels = { none: 'Не погоджено', stats: 'Лише статистика', contacts: 'Статистика й публічні @username' }
const reasonLabels = {
  source_private: 'Група приватна або недоступна акаунту', source_not_member: 'Акаунт більше не є учасником групи',
  permission_revoked: 'Дозвіл на обробку авторів відкликано',
}
const activeStatuses = ['running', 'paused', 'stopping', 'interrupted']
const reasonText = reason => reasonLabels[reason] ?? commonReasons[reason] ?? reason

function AccountCard({ account, directory, onPick }) {
  const status = account ? directory.statuses.get(account.id) : null
  const folder = (directory.folders ?? []).find(item => item.id === status?.folder_id)?.name
  return <div className="ma-account">
    {account ? <div className="ma-account-info">
      <strong>{account.name}</strong>
      <span className="ops-help">{account.username ? `@${account.username} · ` : ''}ID {account.id}{folder ? ` · папка «${folder}»` : ''}</span>
      <div className="ops-row">
        {account.status === 'connected' ? <Badge tone="ok" dot>Підключено</Badge> : <Badge tone="danger" dot>Не підключено</Badge>}
        <Badge tone={account.availability?.state === 'available' ? 'ok' : undefined}>Доступність: {account.availability?.state === 'available' ? 'доступний' : account.availability?.state === 'unknown' || !account.availability ? 'не перевірено' : account.availability.state}</Badge>
        {account.retry_at && <Badge tone="warn">Тимчасове обмеження</Badge>}
      </div>
    </div> : <p className="ops-help">Акаунт не вибрано. Він має бути учасником груп, які аналізуються.</p>}
    <button type="button" className="ops-btn" onClick={onPick}>{account ? 'Змінити акаунт' : 'Вибрати акаунт'}</button>
  </div>
}

function CheckResults({ check, request, onChanged }) {
  const [open, setOpen] = useState(true)
  if (!check) return null
  const counts = check.counts ?? {}
  const running = check.status === 'running' || check.active
  const setPermission = async (row, level) => {
    if (level === 'contacts' && !window.confirm(`Дозволити показ і вивантаження публічних @username авторів чату «${row.title ?? row.source}»? Підтвердьте, що обробка погоджена.`)) return
    try { await request(`${base}/sources/${row.chat_id}/permission`, 'PUT', { level }); await onChanged() }
    catch (error) { window.alert(error.message) }
  }
  return <div className="ma-check" aria-label="Результати перевірки джерел">
    <div className="ops-row">
      {running && <Spinner label="Перевірка" />}
      <Badge tone="ok">Доступно: {counts.available ?? 0}</Badge>
      <Badge tone={counts.unavailable ? 'warn' : undefined}>Недоступно: {counts.unavailable ?? 0}</Badge>
      <Badge tone={counts.invalid ? 'danger' : undefined}>Некоректних: {counts.invalid ?? 0}</Badge>
      {running && <span className="ops-help">Перевірено {check.rows.filter(row => row.status).length} із {check.rows.length}…</span>}
      {check.reason === 'flood_wait' && <Badge tone="warn">FloodWait: перевірку призупинено</Badge>}
      <button type="button" className="ops-btn ops-btn-small ops-btn-ghost" aria-expanded={open} onClick={() => setOpen(!open)}>{open ? 'Згорнути список' : 'Показати список'}</button>
    </div>
    {open && <div className="ops-table-wrap ma-check-table">
      <table className="ops-table">
        <thead><tr><th>Джерело</th><th>Чат</th><th>Стан</th><th>Дозвіл на обробку авторів</th></tr></thead>
        <tbody>
          {check.rows.map(row => <tr key={row.source}>
            <td className="ops-mono">@{row.source}</td>
            <td>{row.title ?? <span className="ops-help">—</span>}</td>
            <td>{row.status ? <Badge tone={sourceStatusTone[row.status] ?? 'danger'}>{row.label ?? row.status}</Badge> : <Badge><Spinner /> Перевіряється</Badge>}</td>
            <td>{row.status === 'available' ? <select className="ops-select ma-permission" aria-label={`Дозвіл для ${row.source}`} value={row.permission}
              onChange={event => setPermission(row, event.target.value)}>
              {Object.entries(permissionLabels).map(([key, label]) => <option key={key} value={key}>{label}</option>)}
            </select> : <span className="ops-help">—</span>}</td>
          </tr>)}
          {check.invalid.map((row, index) => <tr key={`invalid-${index}`}>
            <td className="ops-mono">{row.line}</td><td>—</td><td><Badge tone="danger">{row.label}</Badge></td><td>—</td>
          </tr>)}
        </tbody>
      </table>
    </div>}
  </div>
}

function NewParsing({ request, accounts, directory, jobs, draft, setDraft, draftMeta, onStarted }) {
  const [picker, setPicker] = useState(false)
  const file = useRef(null)
  const update = patch => setDraft(previous => ({ ...previous, ...patch }))
  const parsed = useMemo(() => parseSources(draft.sources_text), [draft.sources_text])
  const account = accounts.find(item => item.id === draft.account_id) ?? null
  const autoName = `Парсинг авторів №${jobs.length + 1}`
  const loadCheck = useCallback(() => request(`${base}/checks/${draft.check_id}`), [request, draft.check_id])
  const check = usePolling(loadCheck, draft.check_id, data => !data || data.status === 'running' || data.active)
  const checkRows = check.data?.rows ?? []
  const checked = new Map(checkRows.map(row => [row.source, row]))
  const stale = check.data && (check.data.payload?.account_id !== draft.account_id || parsed.sources.some(source => !checked.has(source)))
  const available = parsed.sources.filter(source => checked.get(source)?.status === 'available')
  const unpermitted = available.filter(source => checked.get(source)?.permission === 'none')
  const filters = { ...defaultFilters, ...draft.filters }
  const setFilter = patch => update({ filters: { ...filters, ...patch } })
  const limit = Number(draft.max_messages)
  const limitValid = draft.limit_mode === 'none' || (Number.isInteger(limit) && limit >= 1)
  const customValid = draft.period !== 'custom' || (draft.since && draft.until && draft.since < draft.until)
  const startReason = [[!account, 'Виберіть акаунт для парсингу.'], [!parsed.unique, 'Додайте хоча б одне коректне джерело.'],
    [!check.data || stale, 'Спершу перевірте доступність чатів для цього списку й акаунта.'],
    [check.data?.status === 'running', 'Дочекайтеся завершення перевірки.'], [!available.length, 'Немає доступних чатів: акаунт має бути учасником групи.'],
    [unpermitted.length > 0, `Виберіть дозвіл на обробку для ${unpermitted.length} доступних чатів.`],
    [!limitValid, 'Вкажіть ліміт повідомлень — ціле число від 1.'], [!customValid, 'Вкажіть коректний власний період.']].find(([on]) => on)?.[1]
  const periodLabel = periods.find(([key]) => key === draft.period)?.[1]
  return <div className="ops-split ops-split-65">
    <div className="ops-stack">
      <Card title="Завдання" subtitle={<SaveState state={draftMeta.state} savedAt={draftMeta.savedAt} />}>
        <Field htmlFor="ma-name" label="Назва завдання">
          <input id="ma-name" className="ops-input" value={draft.name ?? autoName} maxLength={120} onChange={event => update({ name: event.target.value })} />
        </Field>
        <Field label="Акаунт для парсингу" help="Використовується наявна сесія акаунта; окреме підключення не створюється.">
          <AccountCard account={account} directory={directory} onPick={() => setPicker(true)} />
        </Field>
      </Card>
      <Card title="Список Telegram-чатів" subtitle="Вставте посилання або імена груп — по одному на рядок. Група не мусить бути в каталозі GramGPT.">
        <div className="ops-row ma-toolbar">
          <button type="button" className="ops-btn ops-btn-small" onClick={async () => {
            try { const text = await navigator.clipboard.readText(); update({ sources_text: [draft.sources_text.trim(), text.trim()].filter(Boolean).join('\n') }) }
            catch { window.alert('Браузер не дозволив читати буфер обміну. Вставте текст у поле клавішами Ctrl+V.') }
          }}>Вставити</button>
          <input ref={file} type="file" accept=".txt,text/plain" hidden aria-label="Файл TXT зі списком чатів" onChange={async event => {
            const chosen = event.target.files?.[0]
            event.target.value = ''
            if (!chosen) return
            if (chosen.size > 1024 * 1024) { window.alert('Файл більший за 1 МБ.'); return }
            update({ sources_text: [draft.sources_text.trim(), (await chosen.text()).trim()].filter(Boolean).join('\n') })
          }} />
          <button type="button" className="ops-btn ops-btn-small" onClick={() => file.current.click()}>Імпортувати TXT</button>
          <button type="button" className="ops-btn ops-btn-small" disabled={!parsed.duplicates && !/\n\s*\n/.test(draft.sources_text)} onClick={() => update({ sources_text: dedupeText(draft.sources_text) })}>Прибрати дублікати</button>
          <button type="button" className="ops-btn ops-btn-small ops-btn-ghost" disabled={!draft.sources_text} onClick={() => update({ sources_text: '', check_id: null })}>Очистити</button>
        </div>
        <textarea id="ma-sources" aria-label="Список Telegram-чатів" className="ops-textarea ma-sources" value={draft.sources_text} spellCheck={false}
          placeholder={'@group_username\nhttps://t.me/group_username\nt.me/group_username\ngroup_username'}
          onChange={event => update({ sources_text: event.target.value })} />
        <div className="ma-counters" aria-live="polite">
          <Stat label="Всього" value={parsed.total} />
          <Stat label="Унікальних" value={parsed.unique} tone="accent" />
          <Stat label="Дублікатів" value={parsed.duplicates} />
          <Stat label="Некоректних" value={parsed.invalid} tone={parsed.invalid ? 'danger' : undefined} />
        </div>
        {parsed.invalid > 0 && <details className="ma-invalid"><summary>Некоректні рядки ({parsed.invalid})</summary>
          <ul>{parsed.items.filter(item => item.error).map((item, index) => <li key={index}><span className="ops-mono">{item.line}</span> — {sourceErrors[item.error]}</li>)}</ul></details>}
        <div className="ops-row">
          <ActionButton type="button" className="ops-btn" disabled={!account || !parsed.unique} disabledReason={!account ? 'Виберіть акаунт.' : 'Додайте коректні джерела.'} onClick={async () => {
            try {
              const created = await request(`${base}/checks`, 'POST', { account_id: account.id, sources: draft.sources_text.split(/\r?\n/), request_key: requestKey() })
              update({ check_id: created.id })
            } catch (error) { return failedAction(error) }
          }}>Перевірити доступність чатів</ActionButton>
          <span className="ops-help">Акаунт шукає кожну групу за публічним ім’ям (лише читання) і перевіряє членство. У групи не вступає.</span>
        </div>
        {stale && <div className="ops-alert" data-tone="warn">Список або акаунт змінено після перевірки — перевірте доступність ще раз.</div>}
        {check.error && <div className="ops-alert" data-tone="danger">{check.error}</div>}
        <CheckResults check={check.data} request={request} onChanged={check.refresh} />
      </Card>
      <Card title="Історія повідомлень" subtitle="Повна історія читається сторінками по 50 повідомлень без прихованих лімітів.">
        <Field htmlFor="ma-period" label="Період парсингу">
          <select id="ma-period" className="ops-select ma-period" value={draft.period} onChange={event => update({ period: event.target.value })}>
            {periods.map(([key, label]) => <option key={key} value={key}>{label}</option>)}
          </select>
        </Field>
        {draft.period === 'custom' && <div className="ma-dates">
          <Field htmlFor="ma-since" label="Від"><input id="ma-since" className="ops-input" type="datetime-local" value={draft.since} onChange={event => update({ since: event.target.value })} /></Field>
          <Field htmlFor="ma-until" label="До"><input id="ma-until" className="ops-input" type="datetime-local" value={draft.until} onChange={event => update({ until: event.target.value })} /></Field>
          <Field htmlFor="ma-zone" label="Часовий пояс"><select id="ma-zone" className="ops-select" value={draft.timezone} onChange={event => update({ timezone: event.target.value })}>
            {zones.map(zone => <option key={zone}>{zone}</option>)}</select></Field>
        </div>}
        {draft.period === 'all' && <p className="ops-help">Якщо Telegram віддає історію не з початку (наприклад, приховано для нових учасників), у результатах буде вказано дату найранішого доступного повідомлення.</p>}
        <Field label="Ліміт повідомлень на чат">
          <Segmented label="Ліміт повідомлень на чат" options={[['none', 'Без обмеження'], ['custom', 'Власне значення']]} value={draft.limit_mode} onChange={limit_mode => update({ limit_mode })} />
        </Field>
        {draft.limit_mode === 'custom' && <Field htmlFor="ma-limit" label="Максимум повідомлень на чат" error={limitValid ? '' : 'Ціле число від 1.'}>
          <input id="ma-limit" className="ops-input" type="number" min={1} value={draft.max_messages} onChange={event => update({ max_messages: event.target.value })} />
        </Field>}
      </Card>
    </div>
    <aside className="ops-stack ma-side">
      <Card title="Фільтри авторів">
        <div className="ma-switches">
          <Switch label="Виключати ботів" checked={filters.exclude_bots} onChange={value => setFilter({ exclude_bots: value })} />
          <Switch label="Виключати адміністраторів" hint="Якщо список адміністраторів недоступний, статус позначається як невідомий" checked={filters.exclude_admins} onChange={value => setFilter({ exclude_admins: value })} />
          <Switch label="Виключати анонімних авторів" hint="Завжди: анонімний адміністратор не має особи-автора" checked locked />
          <Switch label="Виключати повідомлення від імені каналів" hint="Завжди: це не особистий автор" checked locked />
          <Switch label="Враховувати лише авторів повідомлень" hint="Завжди: згадки, пересилання й цитати не враховуються" checked locked />
          <Switch label="Прибирати дублікати між чатами" hint="Один рядок на людину за Telegram ID" checked={filters.dedupe} onChange={value => setFilter({ dedupe: value })} />
          <Switch label="Показувати лише доступні username" checked={filters.only_username} onChange={value => setFilter({ only_username: value })} />
        </div>
        <Field htmlFor="ma-min" label="Мінімальна кількість повідомлень">
          <input id="ma-min" className="ops-input" type="number" min={1} value={filters.min_messages} onChange={event => setFilter({ min_messages: Math.max(1, Number(event.target.value) || 1) })} />
        </Field>
      </Card>
      <Card title="Підсумок запуску">
        <div className="ma-summary">
          <span>Джерел</span><strong>{parsed.unique}</strong>
          <span>Доступно акаунту</span><strong>{check.data && !stale ? available.length : '—'}</strong>
          <span>Без дозволу на обробку</span><strong>{check.data && !stale ? unpermitted.length : '—'}</strong>
          <span>Період</span><strong>{periodLabel}</strong>
          <span>Ліміт на чат</span><strong>{draft.limit_mode === 'none' ? 'Без обмеження' : limitValid ? limit : '—'}</strong>
          <span>Акаунт</span><strong>{account?.name ?? '—'}</strong>
        </div>
        {available.length > 0 && !stale && available.length < parsed.unique && <p className="ops-help">Недоступні джерела буде пропущено з причиною в результатах.</p>}
        <ActionButton type="button" className="ops-btn ops-btn-primary ops-btn-block" disabled={Boolean(startReason)} disabledReason={startReason} onClick={async () => {
          try {
            const created = await request(`${base}/jobs`, 'POST', {
              name: (draft.name ?? autoName).trim() || autoName, account_id: account.id, sources: draft.sources_text.split(/\r?\n/),
              period: draft.period, timezone: draft.timezone, max_messages: draft.limit_mode === 'none' ? null : limit, filters,
              ...(draft.period === 'custom' ? { since: zonedToIso(draft.since, draft.timezone), until: zonedToIso(draft.until, draft.timezone) } : {}),
              request_key: requestKey() })
            onStarted(created.id)
          } catch (error) { return failedAction(error) }
        }}>Запустити парсинг</ActionButton>
        {startReason && <p className="ops-help">{startReason}</p>}
        <p className="ops-help">Участь у чаті не є згодою на звернення. Результати не передаються в розсилки чи праймінг автоматично.</p>
      </Card>
    </aside>
    {picker && <AccountPicker single title="Акаунт для парсингу" accounts={accounts} selected={account ? [account.id] : []}
      onClose={() => setPicker(false)} onConfirm={ids => { update({ account_id: ids[0] ?? null, check_id: null }) }} />}
  </div>
}

function JobStats({ summary, job }) {
  if (!summary) return <div className="ops-row"><Spinner /><span>Завантаження статистики…</span></div>
  return <div className="ops-stack">
    <div className="ops-stats">
      <Stat label="Завантажено чатів" value={summary.chats_total} />
      <Stat label="Оброблено чатів" value={summary.chats_done} tone="accent" />
      <Stat label="Прочитано повідомлень" value={summary.messages_read.toLocaleString('uk-UA')} />
      <Stat label="Унікальних авторів" value={summary.authors} tone="accent" />
      <Stat label="Авторів із username" value={summary.with_username} />
      <Stat label="Авторів без username" value={summary.without_username} />
      <Stat label="Прибрано дублікатів" value={summary.duplicates_removed + summary.duplicate_messages} />
      <Stat label="Виключено ботів" value={summary.bots_excluded} />
      <Stat label="Чатів з помилками" value={summary.chats_failed} tone={summary.chats_failed ? 'danger' : undefined} />
      <Stat label="Доступно для експорту" value={summary.exportable} />
      <Stat label="Час роботи" value={duration(summary.runtime_seconds)} />
      <Stat label="Поточний чат" value={summary.current_chat ?? (job.status === 'running' ? 'очікування' : '—')} />
    </div>
    <div className="ma-progress">
      <Progress value={summary.chats_done + summary.chats_failed} total={summary.chats_total} label="Оброблено чатів" />
      <span className="ops-help">Оброблено чатів: {summary.chats_done + summary.chats_failed} із {summary.chats_total}. Прогрес рахується за фактично завершеними чатами.</span>
    </div>
  </div>
}

function ChatTable({ summary }) {
  if (!summary?.chats?.length) return null
  return <div className="ops-table-wrap">
    <table className="ops-table" aria-label="Чати завдання">
      <thead><tr><th>Чат</th><th>Стан</th><th className="ops-num">Прочитано</th><th>Історія</th><th>Дозвіл</th></tr></thead>
      <tbody>{summary.chats.map(chat => <tr key={chat.chat_id}>
        <td><strong>{chat.title}</strong>{chat.source && <div className="ops-help ops-mono">@{chat.source}</div>}</td>
        <td><Badge tone={chat.status === 'done' ? 'ok' : chat.status === 'failed' ? 'danger' : 'warn'}>{chat.status === 'done' ? 'Опрацьовано' : chat.status === 'failed' ? 'Помилка' : chat.status === 'running' ? 'Читається' : 'Очікує'}</Badge>
          {chat.reason && <div className="ops-help">{reasonText(chat.reason)}</div>}</td>
        <td className="ops-num">{chat.read.toLocaleString('uk-UA')}</td>
        <td>{chat.history_label ? <span className={chat.history === 'partial' ? 'ma-warn' : ''}>{chat.history_label}</span> : '—'}
          {chat.history === 'partial' && chat.oldest_at && <div className="ops-help">Найраніше доступне повідомлення: {dateLabel(chat.oldest_at)}</div>}
          {chat.admin_status === 'unknown' && <div className="ops-help">Статус адміністраторів невідомий</div>}</td>
        <td>{permissionLabels[chat.permission]}</td>
      </tr>)}</tbody>
    </table>
  </div>
}

function JobControls({ request, job, onDuplicate, reload }) {
  const act = action => async () => {
    try { await request(`${base}/jobs/${job.id}/${action}`, 'POST'); await reload() }
    catch (error) { return failedAction(error) }
  }
  const failed = job.counts?.failed ?? 0
  return <div className="ops-row">
    <ActionButton type="button" className="ops-btn" disabled={job.status !== 'running'} disabledReason="Призупинити можна лише виконуване завдання." onClick={act('pause')}>Пауза</ActionButton>
    <ActionButton type="button" className="ops-btn" disabled={!['paused', 'interrupted'].includes(job.status) || job.active} disabledReason="Продовжити можна лише призупинене або перерване завдання." onClick={act('resume')}>Продовжити</ActionButton>
    <ActionButton type="button" className="ops-btn ops-btn-danger" disabled={['completed', 'stopped', 'failed'].includes(job.status)} disabledReason="Завдання вже завершено." onClick={act('stop')}>Зупинити</ActionButton>
    <ActionButton type="button" className="ops-btn" disabled={!failed || ['running', 'stopping'].includes(job.status)} disabledReason={failed ? 'Дочекайтеся завершення.' : 'Невдалих чатів немає.'} onClick={act('retry-failed')}>Повторити невдалі{failed ? ` (${failed})` : ''}</ActionButton>
    <button type="button" className="ops-btn" onClick={() => onDuplicate(job)}>Дублювати</button>
  </div>
}

function JobPanel({ request, jobId, onDuplicate, children }) {
  const loadJob = useCallback(() => Promise.all([request(`${base}/jobs/${jobId}`), request(`${base}/jobs/${jobId}/summary`)]), [request, jobId])
  const state = usePolling(loadJob, jobId, data => !data || data[0].active || ['running', 'stopping'].includes(data[0].status))
  if (!jobId) return null
  if (!state.data) return state.error ? <div className="ops-alert" data-tone="danger">{state.error}</div> : <div className="ops-row"><Spinner /><span>Завантаження…</span></div>
  const [job, summary] = state.data
  return <div className="ops-stack">
    <div className="ops-row ops-row-between">
      <div className="ops-row"><h3>{job.title}</h3><Badge tone={job.status === 'completed' ? 'ok' : activeStatuses.includes(job.status) ? 'warn' : undefined}>№{job.id} · {jobStatusLabels[job.status] ?? job.status}</Badge>
        {job.reason && <Badge tone="warn">{commonReasons[job.reason] ?? job.reason}</Badge>}</div>
      <JobControls request={request} job={job} onDuplicate={onDuplicate} reload={state.refresh} />
    </div>
    {job.reason === 'flood_wait' && <div className="ops-alert" data-tone="warn">Telegram попросив зачекати (FloodWait). Завдання призупинено; акаунт не підміняється іншим. Продовжте пізніше.</div>}
    {job.status === 'interrupted' && <div className="ops-alert" data-tone="warn">Завдання перервано перезапуском. Прочитане збережено; натисніть «Продовжити» — повторні сторінки не подвоюють результати.</div>}
    {children?.(job, summary, state.refresh) ?? <><JobStats summary={summary} job={job} /><ChatTable summary={summary} /></>}
  </div>
}

const sortLabels = [['username', 'Username'], ['messages', 'Повідомлень'], ['chats', 'Кількість чатів'], ['first', 'Перша активність'], ['last', 'Остання активність']]

function Results({ request, apiUrl, job, summary }) {
  const [query, setQuery] = useState('')
  const [sort, setSort] = useState({ key: 'messages', descending: true })
  const [page, setPage] = useState(0)
  const [overrides, setOverrides] = useState({})
  const [expanded, setExpanded] = useState(null)
  const filters = { ...defaultFilters, ...job.payload?.filters, ...overrides }
  const params = new URLSearchParams({ q: query, sort: sort.key, descending: String(sort.descending), offset: String(page * 50), limit: '50',
    exclude_bots: String(filters.exclude_bots), exclude_admins: String(filters.exclude_admins), only_username: String(filters.only_username),
    dedupe: String(filters.dedupe), min_messages: String(filters.min_messages) })
  const key = `${job.id}?${params}:${summary?.authors}`
  const load = useCallback(() => request(`${base}/jobs/${job.id}/authors?${params}`), [request, job.id, key]) // eslint-disable-line react-hooks/exhaustive-deps
  const data = usePolling(load, key).data
  const contacts = summary?.mode === 'contacts'
  const setFilter = patch => { setOverrides(previous => ({ ...previous, ...patch })); setPage(0) }
  const total = data?.total ?? 0
  const header = (field, label) => <th key={field} aria-sort={sort.key === field ? (sort.descending ? 'descending' : 'ascending') : 'none'}>
    <button type="button" onClick={() => { setSort(previous => ({ key: field, descending: previous.key === field ? !previous.descending : field !== 'username' })); setPage(0) }}>
      {label}{sort.key === field ? (sort.descending ? ' ↓' : ' ↑') : ''}</button></th>
  return <div className="ops-stack">
    <div className="ma-results-head">
      <div className="ops-stats">
        <Stat label="Унікальних авторів" value={summary?.authors ?? 0} tone="accent" />
        <Stat label="Повідомлень авторів" value={summary?.messages ?? 0} />
        <Stat label="З username" value={summary?.with_username ?? 0} />
        <Stat label="Доступно для експорту" value={summary?.exportable ?? 0} />
      </div>
      <div className="ops-row">
        <ActionButton type="button" className="ops-btn" disabled={!contacts || !summary?.exportable} disabledReason={contacts ? 'Немає публічних username для експорту.' : 'Для цих чатів дозволено лише статистику.'} onClick={async () => {
          try {
            const text = await (await fetch(`${apiUrl}/api/${base}/jobs/${job.id}/authors.txt`)).text()
            await navigator.clipboard.writeText(text)
          } catch (error) { return failedAction(error) }
        }}>Копіювати</ActionButton>
        <ActionButton type="button" className="ops-btn" disabled={!contacts || !summary?.exportable} disabledReason={contacts ? 'Немає публічних username для експорту.' : 'Для цих чатів дозволено лише статистику.'}
          onClick={async () => { try { await downloadFile(`${apiUrl}/api/${base}/jobs/${job.id}/authors.txt`, `message-authors-${job.id}.txt`) } catch (error) { return failedAction(error) } }}>Завантажити TXT</ActionButton>
        <ActionButton type="button" className="ops-btn" disabled={!contacts || !summary?.exportable} disabledReason={contacts ? 'Немає публічних username для експорту.' : 'Для цих чатів дозволено лише статистику.'}
          onClick={async () => { try { await downloadFile(`${apiUrl}/api/${base}/jobs/${job.id}/authors.csv`, `message-authors-${job.id}.csv`) } catch (error) { return failedAction(error) } }}>Завантажити CSV</ActionButton>
      </div>
    </div>
    <p className="ops-help">TXT: лише публічні @username з чатів із дозволом на контакти — по одному в рядку, без нумерації й повторів. CSV відкривається в Excel (UTF-8, роздільник «;»). Агрегована статистика показується окремо й не вивантажується як контакти.</p>
    {summary && !contacts ? <div className="ops-alert">Для вибраних чатів дозволено лише статистику: показано агреговані лічильники без імен користувачів.</div> : <>
      <div className="ma-filters">
        <Field htmlFor="ma-q" label="Пошук @username"><input id="ma-q" className="ops-input" value={query} maxLength={64} placeholder="@username" onChange={event => { setQuery(event.target.value); setPage(0) }} /></Field>
        <Field htmlFor="ma-rmin" label="Мінімум повідомлень"><input id="ma-rmin" className="ops-input" type="number" min={1} value={filters.min_messages} onChange={event => setFilter({ min_messages: Math.max(1, Number(event.target.value) || 1) })} /></Field>
        <div className="ma-filter-switches">
          <Switch label="Без ботів" checked={filters.exclude_bots} onChange={value => setFilter({ exclude_bots: value })} />
          <Switch label="Без адміністраторів" checked={filters.exclude_admins} onChange={value => setFilter({ exclude_admins: value })} />
          <Switch label="Лише з username" checked={filters.only_username} onChange={value => setFilter({ only_username: value })} />
          <Switch label="Один рядок на автора" checked={filters.dedupe} onChange={value => setFilter({ dedupe: value })} />
        </div>
      </div>
      {!data ? <div className="ops-row"><Spinner /><span>Завантаження результатів…</span></div> : !data.rows.length ? <Empty title="Авторів за цими умовами немає">Змініть фільтри або дочекайтеся завершення завдання.</Empty> :
        <div className="ops-table-wrap">
          <table className="ops-table" aria-label="Автори повідомлень">
            <thead><tr><th className="ops-num">№</th>{sortLabels.map(([field, label]) => header(field, label))}</tr></thead>
            <tbody>{data.rows.map((row, index) => <Fragment key={row.key}>
              <tr>
                <td className="ops-num">{page * 50 + index + 1}</td>
                <td>{row.username ? <strong>@{row.username}</strong> : <em className="ops-help">без публічного username</em>}
                  {row.chat && <div className="ops-help">{row.chat}</div>}
                  <div className="ops-row">{row.bot && <Badge>бот</Badge>}{row.admin === true && <Badge>адміністратор</Badge>}{row.admin === null && <Badge>статус адміністратора невідомий</Badge>}</div></td>
                <td className="ops-num">{row.messages}</td>
                <td className="ops-num"><button type="button" className="ma-link" aria-expanded={expanded === row.key} onClick={() => setExpanded(expanded === row.key ? null : row.key)}>{row.chats}</button></td>
                <td>{dateLabel(row.first_at)}</td>
                <td>{dateLabel(row.last_at)}</td>
              </tr>
              {expanded === row.key && <tr><td /><td colSpan={5}><ul className="ma-per-chat">{row.per_chat.map(item => <li key={item.chat_id}>{item.title}: {item.messages} повідомл. · {dateLabel(item.first_at)} — {dateLabel(item.last_at)}</li>)}</ul></td></tr>}
            </Fragment>)}</tbody>
          </table>
        </div>}
      <div className="ops-row ops-row-between">
        <button type="button" className="ops-btn ops-btn-small" disabled={!page} onClick={() => setPage(page - 1)}>Попередня</button>
        <span className="ops-help">{total ? `${page * 50 + 1}–${Math.min(total, (page + 1) * 50)} із ${total}` : '0'}</span>
        <button type="button" className="ops-btn ops-btn-small" disabled={(page + 1) * 50 >= total} onClick={() => setPage(page + 1)}>Наступна</button>
      </div>
    </>}
    {summary?.skipped && Object.keys(summary.skipped).length > 0 && <p className="ops-help">Пропущено: {Object.entries(summary.skipped).map(([key, value]) => `${{ service: 'службові події', anonymous: 'анонімні адміністратори', channel: 'від імені каналів', deleted: 'видалені акаунти', no_username: 'без публічного username (у статистиці)' }[key] ?? key} — ${value}`).join(' · ')}</p>}
  </div>
}

function JobPicker({ jobs, value, onChange, label = 'Завдання' }) {
  return <Field htmlFor="ma-job" label={label}>
    <select id="ma-job" className="ops-select ma-job-select" value={value ?? ''} onChange={event => onChange(Number(event.target.value) || null)}>
      <option value="">Виберіть завдання…</option>
      {jobs.map(job => <option key={job.id} value={job.id}>№{job.id} · {job.title} · {jobStatusLabels[job.status] ?? job.status}</option>)}
    </select>
  </Field>
}

function Journal({ request, jobId }) {
  const load = useCallback(() => request(`${base}/jobs/${jobId}/events?limit=200`), [request, jobId])
  const events = usePolling(load, jobId, () => true).data
  if (!jobId) return <Empty title="Виберіть завдання">Журнал показує дії й події вибраного завдання.</Empty>
  if (!events) return <div className="ops-row"><Spinner /><span>Завантаження журналу…</span></div>
  if (!events.length) return <Empty title="Записів журналу ще немає" />
  return <ol className="ma-journal">{events.map(event => <li key={event.id}>
    <span className="ops-help">{dateLabel(event.at)}</span>
    <strong>{{ retry_failed: 'Повтор невдалих чатів', chat_done: 'Чат опрацьовано' }[event.kind] ?? eventLabels[event.kind] ?? event.kind}</strong>
    <span className="ops-help">{event.detail?.reason ? reasonText(event.detail.reason) : ''}{event.detail?.read !== undefined ? `прочитано ${event.detail.read}` : ''}{event.detail?.items !== undefined ? `елементів: ${event.detail.items}` : ''}{event.detail?.seconds ? `очікування ${event.detail.seconds} с` : ''}</span>
  </li>)}</ol>
}

export default function MessageAuthorsPage({ apiUrl }) {
  const request = useMemo(() => opsRequest(apiUrl), [apiUrl])
  const directory = useAccountDirectory()
  const [tab, setTab] = useStoredState('messageAuthors.tab', 'new')
  const [jobId, setJobId] = useStoredState('messageAuthors.job', null)
  const [draft, setDraft, draftMeta] = useDraftState('messageAuthors.draft', emptyDraft)
  const [accounts, setAccounts] = useState([])
  const [error, setError] = useState('')
  useEffect(() => { request('accounts').then(setAccounts).catch(failure => setError(failure.message)) }, [request])
  const loadJobs = useCallback(() => request(`${base}/jobs?limit=100`), [request])
  const jobsState = usePolling(loadJobs, 'jobs', rows => rows?.some(job => ['running', 'stopping'].includes(job.status)))
  const jobs = jobsState.data ?? []
  const active = jobs.filter(job => activeStatuses.includes(job.status))
  const selectedJob = jobs.find(job => job.id === jobId) ?? null
  const duplicate = job => {
    const payload = job.payload ?? {}
    setDraft({ ...emptyDraft, name: `${job.title} (копія)`, account_id: payload.account_id ?? null, sources_text: (payload.sources ?? []).map(source => `@${source}`).join('\n'),
      period: payload.period ?? 'all', limit_mode: payload.max_messages ? 'custom' : 'none', max_messages: String(payload.max_messages ?? 1000),
      filters: { ...defaultFilters, ...payload.filters }, timezone: payload.timezone ?? 'Europe/Kyiv' })
    setTab('new')
  }
  const tabs = [['new', 'Новий парсинг'], ['active', 'Активні завдання', active.length, 'accent'], ['results', 'Результати'], ['history', 'Історія', jobs.length], ['journal', 'Журнал']]
  const resultJobs = jobs.filter(job => job.status !== 'previewing')
  return <div className="ops ma-page">
    <Tabs label="Автори повідомлень" tabs={tabs} value={tab} onChange={setTab} />
    {error && <div className="ops-alert" data-tone="danger">{error}</div>}
    {tab === 'new' && <NewParsing request={request} accounts={accounts} directory={directory} jobs={jobs} draft={draft} setDraft={setDraft} draftMeta={draftMeta}
      onStarted={id => { setJobId(id); setTab('active'); jobsState.refresh() }} />}
    {tab === 'active' && (active.length ? <div className="ops-stack">
      {active.length > 1 && <Card><JobPicker jobs={active} value={active.some(job => job.id === jobId) ? jobId : active[0].id} onChange={setJobId} label="Активне завдання" /></Card>}
      <Card><JobPanel request={request} jobId={active.some(job => job.id === jobId) ? jobId : active[0].id} onDuplicate={duplicate} /></Card>
    </div> : <Card>
      <Empty title="Активних завдань немає">Запустіть парсинг на вкладці «Новий парсинг». Завершені завдання — у «Результатах» та «Історії».</Empty>
      {selectedJob && !activeStatuses.includes(selectedJob.status) && <JobPanel request={request} jobId={selectedJob.id} onDuplicate={duplicate} />}
    </Card>)}
    {tab === 'results' && <Card>
      <JobPicker jobs={resultJobs} value={jobId} onChange={setJobId} />
      {jobId ? <JobPanel request={request} jobId={jobId} onDuplicate={duplicate}>
        {(job, summary) => <Results request={request} apiUrl={apiUrl} job={job} summary={summary} />}
      </JobPanel> : <Empty title="Виберіть завдання">Результати зберігаються в SQLite і доступні після перезапуску.</Empty>}
    </Card>}
    {tab === 'history' && <Card title="Історія завдань">
      {!jobs.length ? <Empty title="Завдань ще немає" /> : <div className="ops-table-wrap">
        <table className="ops-table" aria-label="Історія парсингу авторів">
          <thead><tr><th>№</th><th>Назва</th><th>Створено</th><th>Стан</th><th className="ops-num">Чатів</th><th>Період</th><th>Дії</th></tr></thead>
          <tbody>{jobs.map(job => <tr key={job.id}>
            <td>{job.id}</td><td><strong>{job.title}</strong></td><td>{dateLabel(job.created_at)}</td>
            <td><Badge tone={job.status === 'completed' ? 'ok' : activeStatuses.includes(job.status) ? 'warn' : undefined}>{jobStatusLabels[job.status] ?? job.status}</Badge></td>
            <td className="ops-num">{job.payload?.chat_ids?.length ?? 0}</td>
            <td>{periods.find(([key]) => key === job.payload?.period)?.[1] ?? 'Власний період'}</td>
            <td><div className="ops-row">
              <button type="button" className="ops-btn ops-btn-small" onClick={() => { setJobId(job.id); setTab('results') }}>Відкрити результати</button>
              <button type="button" className="ops-btn ops-btn-small ops-btn-ghost" onClick={() => duplicate(job)}>Дублювати</button>
            </div></td>
          </tr>)}</tbody>
        </table>
      </div>}
    </Card>}
    {tab === 'journal' && <Card title="Журнал">
      <JobPicker jobs={jobs} value={jobId} onChange={setJobId} />
      <Journal request={request} jobId={jobId} />
    </Card>}
  </div>
}
