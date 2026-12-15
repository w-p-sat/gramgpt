import { why } from './uiState'
import ActionButton, { ActionForm } from './ActionButton'
import { actionFetch as fetch, cancelledAction, failedAction } from './buttonActions'
import AccountPicker from './AccountPicker'
import { useCallback, useEffect, useRef, useState } from 'react'
import { BarChart3, Ban, CalendarClock, Hash, MessageSquare, Play, ShieldCheck, SlidersHorizontal, Users, X } from 'lucide-react'
import { uiError } from './uk'
import { button, primary, grid, input, root, route, json, useData, statuses, errors, languageReasons, dateLabel, mediaNames,
  groupLanguages, materialLanguages, materialCurrent, profileValidationError, today } from './mailingData'
import { CatalogPicker, Field, Check, Feedback, Hours, PanePages } from './MailingControls'
import { BulkApproval, Media, Sources } from './MailingEditor'
import { AccountJournal, Counts, History, RunJournal } from './MailingHistory'
import MailingExclusions from './MailingExclusions'
import { undoableDelete } from './undo'
import MailingStatistics from './MailingStatistics'
import MailingLibrary from './MailingLibrary'
import MailingPreparation from './MailingPreparation'
import { SaveState } from './StatusBadge'
import { useUnsavedWarning } from './uiHooks'
import MailingPace, { Duration } from './MailingPace'
import { intervalSeconds, paceForPayload } from './mailingPaceUtils'
import './chatMailings.css'

const size = 20
const active = ['running', 'paused']
const defaultProfile = {
  name: '', account_ids: [], account_group_sources: {}, chat_ids: [], vacancy_id: '', template_id: '', chat_templates: [], media_id: null,
  extra_materials: [], text_format: 'plain',
  scheduled_at: '', group_schedule: {}, hours: null, grace_minutes: 30, enabled: false, dry_run: true,
  // Нова кампанія за замовчуванням працює з готовими матеріалами бібліотеки.
  library_materials: [], material_selection: 'ordered', selected_material_id: null,
  auto_publication_language: false, mixed_group_language: 'uk', unknown_group_language: 'reserve',
  min_interval_minutes: 1, account_min_interval_minutes: 0, max_publications: 100, task_concurrency: 8,
  min_interval_seconds: null, account_min_interval_seconds: null, account_pace: {},
  max_groups_per_account: '', daily_posts_per_account: '',
  skip_noncritical_errors: false,
  dialogue: { mode: 'off', text: '', preset: 'recruiter', custom_preset_id: null, instruction: '' },
}
const empty = []
const newDraftKey = () => Array.from(crypto.getRandomValues(new Uint8Array(16)),
  byte => byte.toString(16).padStart(2, '0')).join('')
function Section({ title, Icon, children }) {
  return <section className="mailing-card">
    <header className="mailing-card-header"><h2 className="mailing-heading">{Icon && <Icon aria-hidden="true" />}{title}</h2></header>
    {children && <div className="mailing-card-body">{children}</div>}
  </section>
}

function Fold({ id, title, Icon, children, defaultOpen = false, action }) {
  const [opened, setOpened] = useState(defaultOpen)
  const panel = <details id={id} className="mailing-card mailing-fold" open={defaultOpen || undefined}
    onToggle={event => {
      if (!event.currentTarget.open) return
      setOpened(true)
      // Відкритий вкладений блок (зокрема в «Розширених налаштуваннях») завжди видно.
      const parent = event.currentTarget.parentElement?.closest('details')
      if (parent && !parent.open) parent.open = true
    }}>
    <summary className="mailing-card-header"><span className="mailing-heading">{Icon && <Icon aria-hidden="true" />}{title}</span></summary>
    {opened && <div className="mailing-card-body">{children}</div>}
  </details>
  return action ? <div className="mailing-fold-with-action">{panel}{action}</div> : panel
}
const localTime = value => {
  if (!value) return ''
  const date = new Date(value)
  // datetime-local displays wall time in the browser's current timezone.
  return new Date(date.getTime() - date.getTimezoneOffset() * 60_000).toISOString().slice(0, 16)
}

const pastDate = value => Date.parse(value) <= Date.now()
const optionalNumber = value => value === '' || value == null ? null : Number(value)

function profilePayload(form) {
  if (!form.name.trim()) return null
  if (form.extra_materials.some(item => !item.chat_id || !item.template_id || !item.vacancy_id || !item.scheduled_at)) return null
  if (form.library_materials.some(item => !item.name.trim() || (!item.text.trim() && !item.media_id))) return null
  if ([...(form.scheduled_at ? [form.scheduled_at] : []), ...Object.values(form.group_schedule), ...form.extra_materials.map(item => item.scheduled_at)]
    .some(value => !Number.isFinite(Date.parse(value)))) return null
  return {
    ...form, scheduled_at: form.scheduled_at ? new Date(form.scheduled_at).toISOString() : null,
    vacancy_id: form.vacancy_id || null, template_id: form.template_id || null,
    library_materials: form.library_materials.map(item => ({ ...item, language: item.language ?? 'auto' })),
    grace_minutes: Number(form.grace_minutes),
    // Backend зберігає секунди; хвилини дублюються для сумісності з попередніми версіями API.
    min_interval_minutes: Math.ceil(intervalSeconds(form, 'min_interval') / 60), max_publications: Number(form.max_publications),
    account_min_interval_minutes: Math.ceil(intervalSeconds(form, 'account_min_interval') / 60),
    min_interval_seconds: intervalSeconds(form, 'min_interval'),
    account_min_interval_seconds: intervalSeconds(form, 'account_min_interval'),
    account_pace: paceForPayload(form.account_pace, form.account_ids),
    group_schedule: Object.fromEntries(Object.entries(form.group_schedule)
      .map(([id, value]) => [id, new Date(value).toISOString()])),
    task_concurrency: Number(form.task_concurrency),
    max_groups_per_account: optionalNumber(form.max_groups_per_account),
    daily_posts_per_account: optionalNumber(form.daily_posts_per_account),
    extra_materials: form.extra_materials.map(item => ({ ...item, scheduled_at: new Date(item.scheduled_at).toISOString() })),
  }
}

// Порівняння збережених і локальних даних: час підтвердження актуальності ставить сервер.
const payloadKey = form => {
  const payload = profilePayload(form)
  return JSON.stringify(payload && { ...payload, library_materials: payload.library_materials
    .map(item => ({ ...item, verified_at: Boolean(item.verified_at) })) })
}
const libraryMode = form => form.material_selection !== 'legacy'

function profileForm(row) {
  if (!row) return defaultProfile
  return {
    ...Object.fromEntries(Object.keys(defaultProfile).map(key => [key, row[key] ?? defaultProfile[key]])),
    scheduled_at: localTime(row.scheduled_at),
    group_schedule: Object.fromEntries(Object.entries(row.group_schedule ?? {}).map(([id, value]) => [id, localTime(value)])),
    extra_materials: (row.extra_materials ?? []).map(item => ({ ...item, scheduled_at: localTime(item.scheduled_at) })),
  }
}

const groupSourceModes = {
  existing: 'Наявні групи акаунта',
  imported: 'Імпорт списку груп',
  combined: 'Комбінований режим',
}

function AccountGroupSources({ ids, accounts, modes, onChange }) {
  const [checked, setChecked] = useState([])
  const [mode, setMode] = useState('existing')
  const [page, setPage] = useState(0)
  const marked = new Set(checked)
  const names = new Map(accounts.map(account => [account.id, account.name]))
  const selected = ids.filter(id => marked.has(id))
  const pageSize = 25
  const pageIndex = Math.min(page, Math.max(0, Math.ceil(ids.length / pageSize) - 1))
  const visible = ids.slice(pageIndex * pageSize, (pageIndex + 1) * pageSize)
  return <div className="space-y-2">
    <p className="text-sm text-gray-400">Виберіть групи кампанії нижче. Синхронізація в «Підготовці груп» оновлює членство. Дозвіл на публікації погоджується окремо.</p>
    <div className="flex flex-wrap items-end gap-2">
      <Field label="Режим для позначених акаунтів"><select className={input} value={mode} onChange={event => setMode(event.target.value)}>
        {Object.entries(groupSourceModes).map(([key, label]) => <option key={key} value={key}>{label}</option>)}
      </select></Field>
      <ActionButton type="button" className={button} disabled={!selected.length} disabledReason="Позначте акаунти в таблиці нижче."
        onClick={() => onChange({ ...modes, ...Object.fromEntries(selected.map(id => [id, mode])) })}>Застосувати до позначених</ActionButton>
      <ActionButton type="button" className={button} disabled={!ids.length}
        onClick={() => setChecked(selected.length === ids.length ? [] : ids)}>
        {selected.length === ids.length ? 'Зняти всі позначки' : 'Позначити всі'}
      </ActionButton>
    </div>
    <div className="max-h-64 space-y-2 overflow-auto">
      {visible.map(id => <div key={id} className={grid}>
        <Check label={names.get(id) ?? `Акаунт ${id}`}
          checked={marked.has(id)} onChange={value => setChecked(current => value ? [...current, id] : current.filter(item => item !== id))} />
        <select className={input} aria-label={`Джерело груп акаунта ${id}`} value={modes[id] ?? ''}
          onChange={event => {
            const next = { ...modes }
            if (event.target.value) next[id] = event.target.value
            else delete next[id]
            onChange(next)
          }}>
          <option value="">Поточний список кампанії</option>
          {Object.entries(groupSourceModes).map(([key, label]) => <option key={key} value={key}>{label}</option>)}
        </select>
      </div>)}
    </div>
    <PanePages page={pageIndex} size={pageSize} length={visible.length} onPage={setPage} />
  </div>
}

function Profiles({ Section, request, revision, profile, onSelect, perform, dirty, busy }) {
  const [search, setSearch] = useState('')
  const [state, setState] = useState('')
  const [page, setPage] = useState(0)
  const [copyName, setCopyName] = useState('')
  const list = useData(request, route(root + '/profiles', { q: search, state, offset: page * size, limit: size }), revision, 5000)
  function choose(row) {
    if (!dirty || window.confirm('Відкинути незбережені зміни кампанії?')) onSelect(row)
  }
  return <Section title="Заготовки запуску">
    <div className={grid}>
      <Field label="Пошук кампаній"><input className={input} value={search} maxLength={120} onChange={e => { setSearch(e.target.value); setPage(0) }} /></Field>
      <Field label="Стан кампанії"><select className={input} value={state} onChange={e => { setState(e.target.value); setPage(0) }}>
        <option value="">Усі</option><option value="enabled">Увімкнені</option><option value="disabled">Вимкнені</option>
        <option value="running">Виконуються</option><option value="paused">На паузі</option>
      </select></Field>
    </div>
    <Feedback result={list} />
    <div className="my-3 grid gap-2 sm:grid-cols-2">
      {list.data?.map(row => <ActionButton type="button" key={row.id} disabled={busy} onClick={() => choose(row)}
        className={(profile?.id === row.id ? primary : button) + ' text-left'}>
        <strong className="block">{row.name}</strong>
        <small className="text-gray-300">{row.enabled ? 'Увімкнено' : 'Вимкнено'} · {row.dry_run ? 'Тестовий режим' : 'Реальний режим'}
          {row.run_status ? ` · ${statuses[row.run_status]}` : ''}</small>
        <small className="block text-gray-400">
          Створено {dateLabel(row.created_at)} · Змінено {dateLabel(row.updated_at)}
        </small>
      </ActionButton>)}
    </div>
    {!list.data?.length && <p className="text-sm text-gray-400">Кампаній за цими умовами немає.</p>}
    <PanePages page={page} size={size} length={list.data?.length ?? 0} onPage={setPage} />
    <div className="mt-3 flex flex-wrap items-end gap-2">
      <ActionButton type="button" className={primary} disabled={busy} onClick={() => choose(null)}>Новий профіль</ActionButton>
      {profile && <>
        <Field label="Назва копії"><input className={input} value={copyName} maxLength={120} onChange={e => setCopyName(e.target.value)} /></Field>
        <ActionButton type="button" className={button} disabled={busy || !copyName.trim()} onClick={() => {
          if (dirty && !window.confirm('Відкинути незбережені зміни й скопіювати збережений профіль?')) return
          return perform(async () => {
            onSelect(await request(`${root}/profiles/${profile.id}/copy`, json('POST', { name: copyName.trim() })))
            setCopyName('')
            return 'Вимкнену тестову копію створено.'
          })
        }}>Копіювати профіль</ActionButton>
        <ActionButton type="button" className={button} disabled={busy}
          disabledReason={why([[busy, 'Недоступно: виконується інша операція, зачекайте.']])} onClick={() => {
          if (dirty && !window.confirm('Профіль має незбережені зміни. Архівувати збережену версію?')) return cancelledAction
          const archived = profile
          undoableDelete({
            title: 'Профіль архівовано.', message: `«${archived.name}»: історію збережено.`,
            apply: () => onSelect(null),
            restore: () => onSelect(archived),
            commit: () => request(`${root}/profiles/${archived.id}`, { method: 'DELETE' }),
            done: () => perform(async () => '', { quiet: true }),
          })
        }}>Архівувати профіль</ActionButton>
      </>}
    </div>
  </Section>
}

function Templates({ request, perform, revision, selected, onSelect, vacancyId, busy, vacancyPicker, children }) {
  const result = useData(request, selected ? `publication-templates/${selected}` : null, revision)
  const current = result.data
  const [mode, setMode] = useState('template')
  const [generated, setGenerated] = useState(null)
  const [tone, setTone] = useState('neutral')
  const [instruction, setInstruction] = useState('')
  const [fallback, setFallback] = useState(false)
  return <div className="space-y-3">
    <div className="mailing-segments" role="group" aria-label="Підготовка повідомлення">
      <ActionButton type="button" className={mode === 'template' ? primary : button} aria-pressed={mode === 'template'}
        onClick={() => setMode('template')}>Мій текст / шаблон</ActionButton>
      <ActionButton type="button" className={mode === 'ai' ? primary : button} aria-pressed={mode === 'ai'}
        onClick={() => setMode('ai')}>AI-підготовка тексту</ActionButton>
    </div>
    {mode === 'ai' && <div className="space-y-2 rounded-xl border border-white/10 p-3">
      <Field label="Тон оголошення"><select className={input} value={tone} onChange={e => setTone(e.target.value)}>
        <option value="neutral">Нейтральний</option><option value="formal">Офіційний</option>
        <option value="friendly">Доброзичливий</option>
      </select></Field>
      <Field label="Інструкція для AI та вимоги групи">
        <textarea className={input} maxLength={1000} value={instruction} onChange={e => setInstruction(e.target.value)}
          placeholder="Вимоги до структури без персональних даних" />
      </Field>
      <Check label="У разі помилки використати вибраний шаблон" checked={fallback && Boolean(selected)}
        disabled={!selected} onChange={setFallback} />
      <ActionButton type="button" className={button} disabled={!vacancyId || busy} onClick={() => {
        if (!window.confirm('Передати перевірені поля вакансії та введені вимоги до Gemini для створення чернетки?')) return
        return perform(async () => {
          const draft = await request('publication-drafts', json('POST', {
            vacancy_id: vacancyId, tone, instruction, fallback_template_id: fallback && selected ? selected : null,
          }))
          setGenerated(draft)
          return draft.fallback_used ? 'Gemini недоступний. Чернетку створено із запасного шаблону.'
            : 'Чернетку створено. Перевірте її перед збереженням шаблону.'
        })
      }}>Створити AI-чернетку</ActionButton>
      {generated?.vacancy_id === vacancyId && <TemplateForm key={generated.id} initialBody={generated.text}
        request={request} perform={perform} onSelect={id => { onSelect(id); setMode('template') }} />}
    </div>}
    <details className="mailing-subpanel">
    <summary>Вакансія, шаблон і вкладення</summary>
    {vacancyPicker}
    <CatalogPicker request={request} revision={revision} path="publication-templates" label="Текстовий шаблон"
      placeholder="Вибрати шаблон" value={selected} selected={current} onChange={id => onSelect(Number(id) || '')}
      describe={item => item.name} />
    <Feedback result={result} />
    {mode === 'template' && (!selected || current) && <TemplateForm
      key={`${current?.id}:${current?.updated_at}`} item={current} request={request} perform={perform} onSelect={onSelect} />}
    {children}
    </details>
  </div>
}

function TemplateForm({ item, initialBody, request, perform, onSelect }) {
  const [name, setName] = useState(item?.name ?? '')
  const [body, setBody] = useState(item?.body ?? initialBody?.replaceAll('{', '{{').replaceAll('}', '}}') ?? '')
  function save(method) {
    return perform(async () => {
      const saved = await request(method === 'PUT' ? `publication-templates/${item.id}` : 'publication-templates', json(method, { name, body }))
      onSelect(saved.id)
      return 'Шаблон збережено.'
    })
  }
  return <ActionForm className="space-y-2" onSubmit={event => { event.preventDefault(); return save(item ? 'PUT' : 'POST') }}>
    <Field label="Назва шаблону"><input className={input} required maxLength={120} value={name} onChange={e => setName(e.target.value)} /></Field>
    <Field label="Текст шаблону"><textarea className={input} required rows={5} maxLength={4000} value={body} onChange={e => setBody(e.target.value)} /></Field>
    <p className="text-xs text-gray-400">Поля вакансії для підстановки {'{title}, {country}, {city}, {salary}, {terms}, {description}, {source}, {valid_until}'}</p>
    <ActionButton className={button}>{item ? 'Оновити спільний шаблон' : 'Створити шаблон'}</ActionButton>
  </ActionForm>
}

function FormattedText({ source, fallback }) {
  const text = source?.display_text ?? source?.text ?? fallback
  if (!text) return <p className="text-gray-400">Текст ще недоступний</p>
  const tags = { bold: 'strong', italic: 'em', strike: 's', code: 'code', pre: 'code' }
  let cursor = 0
  const parts = []
  for (const entity of source?.entities ?? []) {
    if (entity.start < cursor || entity.end > text.length || entity.end <= entity.start) continue
    parts.push(text.slice(cursor, entity.start))
    const content = text.slice(entity.start, entity.end)
    const Tag = tags[entity.kind]
    const key = `${entity.start}:${entity.end}`
    if (entity.kind === 'link' && /^https?:\/\//i.test(entity.url ?? '')) {
      parts.push(<a key={key} className="text-[#a3ff12] underline" href={entity.url} rel="noreferrer" target="_blank">{content}</a>)
    } else if (Tag) parts.push(<Tag key={key}>{content}</Tag>)
    else parts.push(content)
    cursor = entity.end
  }
  parts.push(text.slice(cursor))
  return <p className="whitespace-pre-wrap break-words text-sm text-gray-200">{parts}</p>
}

function FormatSelect({ value, onChange, inherited = false }) {
  return <Field label="Формат тексту"><select className={input} value={value ?? ''} onChange={e => onChange(e.target.value || null)}>
    {inherited && <option value="">Формат профілю</option>}
    <option value="plain">Звичайний текст</option><option value="markdown">Форматований текст Telegram (Markdown)</option>
  </select></Field>
}

const detectionActive = job => ['running', 'stopping'].includes(job?.status)
const sourceBlocks = ['source_not_approved', 'source_excluded', 'source_rejected', 'ads_forbidden']

/** Одна дія: прочитати доступну історію погоджених груп і визначити їхню мову. */
function LanguageDetection({ profileId, sources, request, perform, busy, onDone }) {
  const [job, setJob] = useState(null)
  const path = `${root}/profiles/${profileId}/languages/detect`
  const running = detectionActive(job)
  const unknown = sources.filter(source => source.reserve === 'group_language_unknown')
  // Історію читаємо лише для погоджених груп; решта спершу потребує погодження в кроці 2.
  const unapproved = unknown.filter(source => source.errors.some(error => sourceBlocks.includes(error)))
  const readable = unknown.filter(source => !unapproved.includes(source))
  const pending = readable.filter(source => source.language_reason !== 'language_no_reader')
  const counts = Object.entries(Object.groupBy?.(readable, source => source.language_reason) ?? {})
  useEffect(() => {
    if (!running) return undefined
    const timer = setInterval(async () => {
      try {
        const next = await request(path)
        setJob(next)
        if (!detectionActive(next)) onDone()
      } catch { /* Наступна спроба оновить стан. */ }
    }, 1500)
    return () => clearInterval(timer)
  }, [running, path, request, onDone])
  if (!unknown.length && !job) return null
  const reason = why([
    [busy, 'Недоступно: виконується інша операція, зачекайте.'],
    [running, 'Визначення мови вже виконується.'],
    [!pending.length, 'Немає груп, історію яких можуть прочитати акаунти кампанії.'],
  ])
  function detect() {
    if (!window.confirm(`Прочитати доступну історію груп (${pending.length}) акаунтами кампанії, які вже є їх учасниками? Без вступу до груп і без повідомлень.`)) return
    return perform(async () => {
      setJob(await request(path, json('POST', { confirm: true })))
      return 'Читання історії груп розпочато.'
    })
  }
  return <div className="mailing-language-detection space-y-1 text-gray-300">
    {counts.length > 0 && <ul className="list-inside list-disc text-gray-400">
      {counts.map(([key, items]) => <li key={key}>Мову не визначено: {languageReasons[key] ?? key} — {items.length}</li>)}
    </ul>}
    {unapproved.length > 0 && <p className="text-gray-400">Груп без чинного погодження: {unapproved.length}. Мову визначимо після погодження в кроці 2.</p>}
    <ActionButton type="button" className={button} disabled={Boolean(reason)} disabledReason={reason} onClick={detect}>
      Визначити мову з історії Telegram ({pending.length})</ActionButton>
    {job && <p role="status">{running ? `Читання історії: ${job.checked} з ${job.total}`
      : `Визначення мови завершено: визначено ${job.detected} з ${job.total}.`}
      {!running && Object.keys(job.reasons ?? {}).length > 0 && ` Не визначено: ${Object.entries(job.reasons)
        .map(([key, count]) => `${languageReasons[key] ?? key} — ${count}`).join(', ')}.`}</p>}
  </div>
}

function Preview({ value, accounts, apiUrl, extra = null }) {
  if (!value) return null
  const reserve = value.sources?.filter(source => source.reserve) ?? []
  const blocked = value.sources?.filter(source => !source.reserve && source.errors.length) ?? []
  const reasons = Object.entries(Object.groupBy?.(reserve, source => source.reserve) ?? {})
  return <div className="space-y-3 rounded-xl border border-white/10 bg-black/20 p-3">
    <p className="font-semibold">{value.eligible ? 'Умови виконано' : 'Публікацію заблоковано'}</p>
    {value.sources?.length > 1 && <div className="text-sm" role="status">
      <p>Готові до публікації: {value.sources.length - reserve.length - blocked.length} · У резерві: {reserve.length}
        {blocked.length ? ` · Потребують виправлення: ${blocked.length}` : ''}</p>
      {reasons.length > 0 && <ul className="list-inside list-disc text-gray-400">
        {reasons.map(([reason, items]) => <li key={reason}>{errors[reason] ?? reason} — {items.length}</li>)}
      </ul>}
      {reasons.some(([reason]) => reason === 'group_language_unknown') && <p className="text-gray-400">
        Мову цих груп не визначено. Визначте її з доступної історії Telegram або виберіть «Мова для груп із невизначеною мовою» в бібліотеці матеріалів.</p>}
      {value.schedule_start && value.schedule_end && value.schedule_start !== value.schedule_end && <p className="text-gray-400">
        Публікації розподілено з {dateLabel(value.schedule_start)} до {dateLabel(value.schedule_end)} з урахуванням інтервалів, робочих годин і правил груп.</p>}
      {extra}
    </div>}
    {value.missing_fields?.length > 0 && <p className="text-sm text-gray-400">Заповніть поля зі списку «Перед запуском».</p>}
    {value.scheduled_at && <p className="text-sm text-gray-400">{dateLabel(value.scheduled_at)}{value.media ? ' · З вкладенням' : ''}</p>}
    {value.sources?.length <= 1 && <FormattedText source={value.sources?.[0]} fallback={value.text} />}
    {value.sources?.length === 1 && <AttachmentPreview media={value.media} apiUrl={apiUrl} />}
    <ul className="max-h-64 space-y-2 overflow-auto">
      {value.sources?.map(source => <li key={source.material_token ?? `${source.chat_id}:${source.vacancy_id}`} className="border-t border-white/10 pt-2 text-sm">
        <strong>{source.title ?? source.chat_id}</strong>
        {source.group_language && <p className="text-gray-400">
          Мова групи — {groupLanguages[source.group_language]} · Мова матеріалу — {materialLanguages[source.material_language]}
        </p>}
        {source.library_material && <small className="ml-2 text-gray-400">{source.library_material.name} · {source.library_material.id}</small>}
        {source.scheduled_at && <small className="ml-2 text-gray-400">{dateLabel(source.scheduled_at)}</small>}
        {source.language_reason && <p className="text-gray-400">Мову групи не визначено: {languageReasons[source.language_reason] ?? source.language_reason}</p>}
        {value.sources.length > 1 && <FormattedText source={source} />}
        {value.sources.length > 1 && <AttachmentPreview media={source.media} apiUrl={apiUrl} />}
        {source.rules && <p className="whitespace-pre-wrap text-gray-400">{source.rules}</p>}
        {source.errors.length ? <ul className="text-amber-300">{source.errors.map(error => <li key={error}>{errors[error] ?? 'Помилка перевірки джерела'}</li>)}</ul>
          : <p className="text-[#a3ff12]">Джерело доступне для публікації</p>}
        {source.eligible_account_ids.length > 0 && <p className="text-gray-400">Придатні рекрутери {source.eligible_account_ids.map(id => accounts.find(a => a.id === id)?.name ?? id).join(', ')}</p>}
        {source.reserve ? <p className="text-amber-300">Резерв: {errors[source.reserve] ?? 'немає вільного акаунта'}. Група не ввійде в запуск.</p>
          : source.assigned_account_id && <p className="text-gray-300">Закріплено за акаунтом {accounts.find(a => a.id === source.assigned_account_id)?.name ?? source.assigned_account_id}</p>}
      </li>)}
    </ul>
  </div>
}

function AttachmentPreview({ media, apiUrl }) {
  if (!media) return null
  const src = `${apiUrl}/api/${root}/media/${media.id}`
  if (media.kind === 'document') return <a className={button + ' my-2 inline-block'} href={src} download>Завантажити PDF</a>
  return ['photo', 'sticker'].includes(media.kind)
    ? <img className="my-2 max-h-36 rounded-lg" src={src} alt={`${mediaNames[media.kind]} у попередньому перегляді`} />
    : <video className="my-2 max-h-36 rounded-lg" src={src} aria-label="Відео у попередньому перегляді" controls preload="metadata" />
}

function ChatTemplates({ chats, selected, values, onChange, request, revision }) {
  const [id, setId] = useState('')
  const chat = selected.includes(Number(id)) ? Number(id) : null
  const material = values.find(item => item.chat_id === chat)
  const templateId = material?.template_id
  const template = useData(request, templateId ? `publication-templates/${templateId}` : null, revision)
  const vacancy = useData(request, material?.vacancy_id ? `vacancies/${material.vacancy_id}` : null, revision)
  const media = useData(request, material?.media_id ? `${root}/media/${material.media_id}/metadata` : null, revision)
  const replace = value => onChange([...values.filter(item => item.chat_id !== chat), ...(value ? [value] : [])])
  return <div className="space-y-3">
    <Field label="Чат для індивідуального тексту"><select className={input} value={chat ?? ''}
      onChange={event => setId(event.target.value)}>
      <option value="">Вибрати групу профілю</option>
      {selected.map(id => <option key={id} value={id}>{chats.find(item => item.telegram_chat_id === id)?.title ?? id}</option>)}
    </select></Field>
    {chat && <CatalogPicker key={chat} request={request} revision={revision} path="publication-templates"
      label="Індивідуальний шаблон" placeholder="Загальний шаблон кампанії" value={templateId}
      selected={template.data} describe={item => item.name} onChange={id => replace(
        id ? { ...material, chat_id: chat, template_id: Number(id) } : null,
      )} />}
    {material && <Check label="Використовувати загальне вкладення" checked={material.use_shared_media !== false}
      onChange={checked => replace({ ...material, use_shared_media: checked, media_id: null })} />}
    {material && <FormatSelect inherited value={material.text_format}
      onChange={value => replace({ ...material, text_format: value })} />}
    {material && <CatalogPicker request={request} revision={revision} path="vacancies" params={{ status: 'verified' }}
      label="Індивідуальна вакансія" placeholder="Загальна вакансія кампанії" value={material.vacancy_id}
      selected={vacancy.data} describe={item => item.title} accept={item => item.current}
      onChange={id => replace({ ...material, vacancy_id: id ? Number(id) : null })} />}
    {material?.use_shared_media === false && <CatalogPicker request={request} revision={revision} path={root + '/media'}
      label="Індивідуальне вкладення" placeholder="Без вкладення" value={material.media_id} selected={media.data}
      describe={item => `${mediaNames[item.kind]} · ${item.size} байт · ${item.id.slice(0, 8)}`}
      onChange={id => replace({ ...material, media_id: id || null })} />}
  </div>
}

function MaterialFields({ material, groups, request, revision, change }) {
  const vacancy = useData(request, material.vacancy_id ? `vacancies/${material.vacancy_id}` : null, revision)
  const template = useData(request, material.template_id ? `publication-templates/${material.template_id}` : null, revision)
  const media = useData(request, material.media_id ? `${root}/media/${material.media_id}/metadata` : null, revision)
  return <>
    <div className={grid}>
      <Field label="Група матеріалу"><select className={input} value={material.chat_id}
        onChange={e => change('chat_id', Number(e.target.value) || '')}>
        <option value="">Вибрати групу</option>
        {groups.map(group => <option key={group.id} value={group.id}>{group.title}</option>)}
      </select></Field>
      <Field label="Дата й час публікації матеріалу"><input className={input} type="datetime-local"
        value={material.scheduled_at} onChange={e => change('scheduled_at', e.target.value)} /></Field>
    </div>
    <CatalogPicker request={request} revision={revision} path="vacancies" params={{ status: 'verified' }}
      label="Вакансія матеріалу" value={material.vacancy_id} selected={vacancy.data} describe={item => item.title}
      accept={item => item.current} onChange={id => change('vacancy_id', Number(id) || '')} />
    <CatalogPicker request={request} revision={revision} path="publication-templates"
      label="Шаблон матеріалу" value={material.template_id} selected={template.data} describe={item => item.name}
      onChange={id => change('template_id', Number(id) || '')} />
    <FormatSelect inherited value={material.text_format} onChange={value => change('text_format', value)} />
    <CatalogPicker request={request} revision={revision} path={root + '/media'}
      label="Вкладення матеріалу" placeholder="Без вкладення" value={material.media_id} selected={media.data}
      describe={item => `${mediaNames[item.kind]} · ${item.id.slice(0, 8)}`}
      onChange={id => change('media_id', id || null)} />
  </>
}

function ExtraMaterials({ form, chats, request, revision, onChange, profile, dirty, accounts, apiUrl }) {
  const [preview, setPreview] = useState(null)
  const values = form.extra_materials
  const room = values.length + form.chat_ids.length < 100
  const groups = form.chat_ids.map(id => ({ id, title: chats.find(item => item.telegram_chat_id === id)?.title ?? String(id) }))
  const replace = (index, value) => onChange(values.map((item, offset) => offset === index ? value : item))
  function move(index, direction) {
    const next = [...values]
    const destination = index + direction
    next[index] = values[destination]
    next[destination] = values[index]
    onChange(next)
  }
  return <div className="space-y-3">
    {values.length > 0 && <p className="text-sm text-gray-300">Додаткових матеріалів {values.length}</p>}
    <ActionButton type="button" className={button + ' mailing-add-message'} disabled={!room || !groups.length} disabledReason={why([[!groups.length, 'Недоступно: спочатку виберіть групи кампанії.'], [!room, 'Недоступно: досягнуто ліміту 100 груп разом із додатковими повідомленнями.']])}
      onClick={() => onChange([...values, { chat_id: '', vacancy_id: '', template_id: '', scheduled_at: '', media_id: null }])}>
      Додати повідомлення
    </ActionButton>
    {values.map((material, index) => <details key={index} className="space-y-3 rounded-xl border border-white/10 p-3">
      <summary className="cursor-pointer font-medium">Матеріал {index + 1} · {groups.find(group => group.id === material.chat_id)?.title ?? 'Виберіть групу'}</summary>
      <div className="flex flex-wrap gap-2">
        <ActionButton type="button" className={button} disabled={index === 0} onClick={() => move(index, -1)}>Вище</ActionButton>
        <ActionButton type="button" className={button} disabled={index === values.length - 1} onClick={() => move(index, 1)}>Нижче</ActionButton>
        <ActionButton type="button" className={button} disabled={!room}
          onClick={() => onChange([...values, { ...material, vacancy_id: '' }])}>Копіювати</ActionButton>
        <ActionButton type="button" className={button} onClick={() => onChange(values.filter((_, offset) => offset !== index))}>Видалити</ActionButton>
        <ActionButton type="button" className={button} disabled={!profile || dirty} onClick={async () => {
          const key = `${profile.revision}:${material.chat_id}:${material.vacancy_id}`
          try {
            const result = await request(route(`${root}/profiles/${profile.id}/preview`, {
              chat_id: material.chat_id, vacancy_id: material.vacancy_id,
            }))
            setPreview({ key, result })
          } catch (error) {
            setPreview({ key, error: uiError(error.message) })
            return failedAction(error)
          }
        }}>Переглянути матеріал</ActionButton>
      </div>
      <MaterialFields material={material} groups={groups} request={request} revision={revision}
        change={(field, value) => replace(index, { ...material, [field]: value })} />
      {!dirty && preview?.key === `${profile?.revision}:${material.chat_id}:${material.vacancy_id}` && <>
        <Feedback result={preview} />
        <Preview value={preview.result} accounts={accounts} apiUrl={apiUrl} />
      </>}
    </details>)}
  </div>
}

function DialoguePresetForm({ preset, builtins, request, perform, onSaved }) {
  const [name, setName] = useState(preset?.name ?? '')
  const [base, setBase] = useState(preset?.base_preset ?? 'recruiter')
  const [instruction, setInstruction] = useState(preset?.instruction ?? '')
  return <ActionForm className="space-y-2 rounded-lg border border-white/10 p-2" onSubmit={event => {
    event.preventDefault()
    return perform(async () => {
      const endpoint = root + '/dialogue-presets/custom' + (preset ? `/${preset.id}` : '')
      const saved = await request(endpoint, json(preset ? 'PUT' : 'POST', { name, base_preset: base, instruction }))
      onSaved(saved.id)
      return 'AI-пресет збережено.'
    })
  }}>
    <Field label="Назва власного пресету"><input className={input} required maxLength={100}
      value={name} onChange={e => setName(e.target.value)} /></Field>
    <Field label="Базовий системний промпт"><select className={input} value={base} onChange={e => setBase(e.target.value)}>
      {builtins.map(item => <option key={item.id} value={item.id}>{item.label}</option>)}
    </select></Field>
    <Field label="Власний промпт"><textarea className={input} required maxLength={1000}
      value={instruction} onChange={e => setInstruction(e.target.value)} /></Field>
    <ActionButton className={primary} type="submit" disabled={!name.trim() || !instruction.trim()}>
      {preset ? 'Зберегти зміни пресету' : 'Створити AI-пресет'}
    </ActionButton>
  </ActionForm>
}

function NeuroDialogues({ value, onChange, request, revision, profile, dirty, openCandidates, perform }) {
  const presets = useData(request, value.mode === 'ai' ? root + '/dialogue-presets' : null, revision)
  const [page, setPage] = useState(0)
  const [editing, setEditing] = useState(false)
  const extras = useData(request, value.mode === 'ai' ? route(root + '/dialogue-presets/custom', { limit: 25, offset: 25 * page }) : null, revision)
  const custom = extras.data?.find(item => item.id === value.custom_preset_id)
  const edit = (field, next) => onChange({ ...value, [field]: next })
  const latest = useRef(value)
  useEffect(() => { latest.current = value })
  return <div className="space-y-3">
    <div className="mailing-segments" role="group" aria-label="Режим нейродіалогів">
      {[['off', 'Вимкнено'], ['text', 'Текст'], ['ai', 'AI-діалоги']].map(([mode, label]) =>
        <ActionButton key={mode} type="button" className={button} aria-pressed={value.mode === mode}
          aria-label={mode === 'ai' ? 'Режим AI-діалогів' : undefined}
          onClick={() => { edit('mode', mode); setEditing(false) }}>{label}</ActionButton>)}
    </div>
    {value.mode === 'text' && <>
      <CatalogPicker request={request} revision={revision} path={root + '/profiles'} params={{ dialogue_mode: 'text' }}
        label="Збережений текст відповіді" placeholder="Скопіювати текст з іншої заготовки"
        describe={item => item.name} onChange={(id, item) => {
          if (id && item?.dialogue?.text) edit('text', item.dialogue.text)
        }} />
      <Field label="Текст стандартної відповіді"><textarea className={input} maxLength={1200}
        value={value.text} onChange={e => edit('text', e.target.value)} /></Field>
      {!!value.text.trim() && <p className="whitespace-pre-wrap rounded-lg bg-white/5 p-2 text-sm text-gray-300">
        Вітаю! На зв’язку рекрутинговий сервіс GramGPT.{'\n\n'}{value.text}
      </p>}
    </>}
    {value.mode === 'ai' && <>
      <Feedback result={presets} />
      <Field label="Системний AI-пресет"><select className={input} value={value.preset} disabled={Boolean(value.custom_preset_id)}
        onChange={e => edit('preset', e.target.value)}>
        {(presets.data ?? []).map(preset => <option key={preset.id} value={preset.id}>{preset.label}</option>)}
      </select></Field>
      <details className="mailing-subpanel">
      <summary>Власні пресети й інструкція</summary>
      <Feedback result={extras} />
      <Field label="Користувацький AI-пресет"><select className={input} value={value.custom_preset_id ?? ''}
        onChange={e => { edit('custom_preset_id', Number(e.target.value) || null); setEditing(false) }}>
        <option value="">Використовувати системний пресет</option>
        {value.custom_preset_id && !custom && <option value={value.custom_preset_id}>Вибраний пресет поза цією сторінкою</option>}
        {(extras.data ?? []).map(item => <option key={item.id} value={item.id}>{item.name}</option>)}
      </select></Field>
      <PanePages page={page} size={25} length={extras.data?.length ?? 0} onPage={setPage} />
      <div className="flex flex-wrap gap-2">
        <ActionButton type="button" className={button} onClick={() => setEditing('new')}>Новий власний пресет</ActionButton>
        <ActionButton type="button" className={button} disabled={!custom} onClick={() => setEditing('existing')}>Редагувати пресет</ActionButton>
        <ActionButton type="button" className={button} disabled={!custom}
          disabledReason={why([[!custom, 'Виберіть власний AI-пресет зі списку.']])} onClick={() => {
          if (!window.confirm('Архівувати цей AI-пресет? Інші профілі мають вибрати заміну. Протягом 7 секунд дію можна скасувати.')) return cancelledAction
          const archived = custom
          undoableDelete({
            title: 'AI-пресет архівовано.', message: `«${archived.name}».`,
            apply: () => { edit('custom_preset_id', null); setEditing(false) },
            restore: () => onChange({ ...latest.current, custom_preset_id: archived.id }),
            commit: () => request(`${root}/dialogue-presets/custom/${archived.id}`, { method: 'DELETE' }),
            done: () => perform(async () => '', { quiet: true }),
          })
        }}>Архівувати AI-пресет</ActionButton>
      </div>
      {!!editing && (editing !== 'existing' || custom) && <DialoguePresetForm
        key={editing === 'new' ? 'new' : custom.id} preset={editing === 'existing' ? custom : null}
        builtins={presets.data ?? []} request={request} perform={perform}
        onSaved={id => { edit('custom_preset_id', id); setPage(0); setEditing(false) }} />}
      <Field label="Інструкція для AI"><textarea className={input} maxLength={1000}
        value={value.instruction} onChange={e => edit('instruction', e.target.value)} /></Field>
      </details>
    </>}
    {value.mode !== 'off' && <details className="mailing-subpanel">
      <summary>Робота зі зверненнями</summary>
      <p className="text-sm text-gray-400">Чернетки створює оператор лише для добровільних вхідних звернень.</p>
      <ActionButton type="button" className={button} disabled={!profile || dirty}
        onClick={() => openCandidates({ id: profile.id, mode: value.mode, name: profile.name })}>Відкрити кандидатів</ActionButton>
    </details>}
  </div>
}

function EditorPreview({ profile, form, chats, request, dirty, accounts, apiUrl, revision }) {
  const [chat, setChat] = useState('')
  const [result, setResult] = useState(null)
  const [refresh, setRefresh] = useState(0)
  const chosen = form.chat_ids.includes(Number(chat)) ? chat : ''
  const payload = dirty || !profile ? JSON.stringify(profilePayload(form)) : null
  const endpoint = chosen && (payload && payload !== 'null' ? route(root + '/preview', { chat_id: chosen, profile_id: profile?.id })
    : (!dirty && profile ? route(`${root}/profiles/${profile.id}/preview`, { chat_id: chosen }) : null))
  const key = `${endpoint}:${payload}:${refresh}:${revision}`
  useEffect(() => {
    if (!endpoint) return
    const controller = new AbortController()
    const timer = setTimeout(async () => {
      try {
        const options = payload ? { ...json('POST', JSON.parse(payload)), signal: controller.signal }
          : { signal: controller.signal }
        const data = await request(endpoint, options)
        if (!controller.signal.aborted) setResult({ key, data })
      } catch (error) {
        if (!controller.signal.aborted) setResult({ key, error: uiError(error.message) })
      }
    }, 450)
    return () => { controller.abort(); clearTimeout(timer) }
  }, [endpoint, key, payload, request])
  const current = result?.key === key ? result : null
  if (!form.chat_ids.length) return <p className="mailing-preview-placeholder">Тут з’явиться матеріал для вибраної групи.</p>
  return <div className="space-y-2">
    <Field label="Джерело попереднього перегляду"><select className={input} value={chosen} onChange={e => setChat(e.target.value)}>
      <option value="">Вибрати групу</option>{form.chat_ids.map(id => <option key={id} value={id}>{chats.find(item => item.telegram_chat_id === id)?.title ?? id}</option>)}
    </select></Field>
    <ActionButton type="button" className={button} disabled={!endpoint} onClick={() => setRefresh(value => value + 1)}>
      Переглянути матеріал і правила
    </ActionButton>
    {current?.error && <p role="alert" className="text-sm text-red-300">{current.error}</p>}
    <Preview value={current?.data} accounts={accounts} apiUrl={apiUrl} />
  </div>
}

function Control({ Section, profile, dirty, request, revision, perform, accounts, busy, coordinator, apiUrl, history }) {
  const [simulation, setSimulation] = useState(null)
  const [confirmed, setConfirmed] = useState(false)
  const [recruiters, setRecruiters] = useState(false)
  const [approvedMaterials, setApprovedMaterials] = useState([])
  const current = history.data?.find(run => active.includes(run.status)) ?? history.data?.[0]
  const live = profile && !profile.dry_run
  const separateApprovals = Boolean(profile?.extra_materials?.length)
  const startReason = why([
    [busy, 'Недоступно: виконується інша операція, зачекайте.'], [dirty, 'Зачекайте збереження змін кампанії.'],
    [!profile?.enabled, 'Увімкніть кампанію в кроці 4.'],
    [active.includes(current?.status), 'Кампанія вже має активний запуск.'],
    [coordinator?.automation?.emergency_stopped, 'Діє аварійна зупинка.'],
    [!simulation, 'Спочатку симулюйте кампанію.'],
    [simulation?.sources?.length > 0 && simulation.sources.every(source => source.reserve),
      'Усі групи в резерві: причини наведено в підсумку симуляції.'],
    [simulation && !simulation.eligible, 'Симуляція знайшла перешкоди: виправте їх і повторіть симуляцію.'],
    [live && !coordinator?.automation?.enabled, 'Увімкніть спільну автоматизацію в розширених налаштуваннях.'],
    [live && coordinator?.paused, 'Координатор на паузі.'],
    [live && (!confirmed || !recruiters), 'Підтвердьте матеріал, групи й рекрутерів нижче.'],
    [live && separateApprovals && approvedMaterials.length !== simulation?.sources.length, 'Погодьте кожен додатковий матеріал.'],
  ])
  function simulate() {
    setSimulation(null)
    setConfirmed(false)
    setRecruiters(false)
    setApprovedMaterials([])
    return perform(async () => {
      setSimulation(await request(`${root}/profiles/${profile.id}/simulate`, { method: 'POST' }))
      return 'Симуляцію завершено.'
    })
  }
  function start() {
    if (!window.confirm(live ? 'Підтвердити погоджену публікацію для вибраних груп?' : 'Запланувати тестовий запуск без надсилання?')) return
    return perform(async () => {
      await request(`${root}/profiles/${profile.id}/start`, json('POST', live ? {
        confirm_publish: confirmed, confirm_recruiters: recruiters, approval_token: simulation.approval_token,
        approved_materials: approvedMaterials,
      } : {}))
      setSimulation(null)
      return 'Запуск додано до спільного календаря.'
    })
  }
  function control(command) {
    if (command === 'stop' && !window.confirm('Зупинити цей запуск і скасувати його заплановані завдання?')) return
    return perform(async () => {
      const result = await request(`${root}/runs/${current.id}/${command}`, { method: 'POST' })
      const check = result?.resume_check
      if (!check) return 'Стан запуску оновлено.'
      // Після паузи невиконані публікації зсунуто на тривалість паузи; умови перевірено повторно.
      const minutes = Math.round(check.shifted_seconds / 60)
      return `Кампанію відновлено. Невиконаних публікацій — ${check.planned}${minutes ? `, графік зсунуто на ${minutes} хв` : ''}.`
        + (check.not_current ? ` Не пройдуть перевірку актуальності чи погодження — ${check.not_current}.` : '')
        + (check.account_blocked ? ` Чекають через обмеження акаунта — ${check.account_blocked}.` : '')
    })
  }
  return <div className="space-y-4">
    <Fold id="mailing-new-run" title="Новий запуск" defaultOpen>
      {!profile ? <p>Виберіть або збережіть профіль кампанії.</p> : <>
        <p className="text-sm text-gray-300">{profile.name} · {profile.enabled ? 'Увімкнено' : 'Вимкнено'} · {live ? 'Реальний режим' : 'Тестовий режим'}</p>
        <div className="flex flex-wrap gap-2">
          <ActionButton type="button" className={button} disabled={dirty || busy} onClick={simulate}
            disabledReason={why([[busy, 'Недоступно: виконується інша операція, зачекайте.'], [dirty, 'Зачекайте збереження змін кампанії.']])}>Симулювати кампанію</ActionButton>
          <ActionButton type="button" className={primary} disabled={Boolean(startReason)} disabledReason={startReason} onClick={start}>
            {live ? 'Запланувати підтверджену публікацію' : 'Запланувати тестовий запуск'}
          </ActionButton>
        </div>
        {!dirty && <Preview value={simulation} accounts={accounts} apiUrl={apiUrl} extra={simulation?.sources && <LanguageDetection
          profileId={profile.id} sources={simulation.sources} request={request} perform={perform} busy={busy} onDone={simulate} />} />}
        {!dirty && live && simulation?.eligible && <div className="space-y-2">
          <Check label="Підтверджую цей матеріал, групи й час публікації" checked={confirmed} onChange={setConfirmed} />
          <Check label="Підтверджую, що вибрані акаунти належать справжнім рекрутерам" checked={recruiters} onChange={setRecruiters} />
          {separateApprovals && simulation.sources.map((source, index) => <Check key={source.material_token}
            label={`Погоджую матеріал ${index + 1} · ${source.title ?? source.chat_id} · ${dateLabel(source.scheduled_at)}`}
            checked={approvedMaterials.includes(source.material_token)}
            onChange={checked => setApprovedMaterials(current => checked ? [...current, source.material_token]
              : current.filter(token => token !== source.material_token))} />)}
        </div>}
      </>}
    </Fold>
    <Section title="Стан і журнал виконання">
      <Feedback result={history} />
      {current ? <div className="space-y-3">
        <p>{statuses[current.status]} · запуск #{current.id} · оброблено {current.processed} із {current.total}</p>
        <p className="mailing-state">Створено {dateLabel(current.created_at)}
          {current.finished_at && ` · Завершено ${dateLabel(current.finished_at)}`}</p>
        <progress aria-label="Прогрес кампанії" className="w-full accent-[#a3ff12]" value={current.processed} max={Math.max(current.total, 1)} />
        <Counts counts={current.counts} />
        {active.includes(current.status) && <div className="flex flex-wrap gap-2">
          {current.status === 'running' ? <ActionButton type="button" className={button} disabled={busy} onClick={() => control('pause')}>Пауза кампанії</ActionButton>
            : <ActionButton type="button" className={button} disabled={busy} onClick={() => control('resume')}>Відновити кампанію</ActionButton>}
          <ActionButton type="button" className={button} disabled={busy} onClick={() => control('stop')}>Зупинити кампанію</ActionButton>
        </div>}
        <AccountJournal key={`journal-${current.id}`} runId={current.id} request={request} revision={revision} perform={perform} />
        <RunJournal key={current.id} request={request} revision={revision} runId={current.id} />
      </div> : <p className="mailing-state">Зупинено · запусків кампанії ще немає</p>}
    </Section>
  </div>
}

function HistoryDialog({ onClose, historyProps }) {
  const ref = useRef(null)
  useEffect(() => { ref.current.showModal() }, [])
  return <dialog ref={ref} onClose={onClose} aria-labelledby="mailing-history-title"
    className="m-auto max-h-[90vh] w-[min(94vw,66rem)] overflow-y-auto rounded-xl border p-4 text-white backdrop:bg-black/70">
    <div className="mb-3 flex items-center justify-between">
      <h2 id="mailing-history-title" className="font-semibold">Історія розсилок</h2>
      <ActionButton className={button} type="button" aria-label="Закрити історію розсилок" onClick={() => ref.current.close()}><X size={16} aria-hidden="true" /></ActionButton>
    </div>
    <History {...historyProps} />
  </dialog>
}

export default function ChatMailingsPage({ SourceImportPanel, apiUrl, openCandidates }) {
  const [accountPicker, setAccountPicker] = useState(false)
  const [tab, setTab] = useState('campaign')
  const [showHistory, setShowHistory] = useState(false)
  const [profile, setProfile] = useState(null)
  const [form, setForm] = useState(defaultProfile)
  const [dirty, setDirty] = useState(false)
  const [saveInfo, setSaveInfo] = useState({ state: null, at: null, error: null })
  const [revision, setRevision] = useState(0)
  const [result, setResult] = useState(null)
  const [busy, setBusy] = useState(false)
  const [restoring, setRestoring] = useState(true)
  const [draftKey, setDraftKey] = useState(newDraftKey)
  const operationLock = useRef(false)
  const editVersion = useRef(0)
  const failedDraft = useRef(null)
  const pendingWrite = useRef(null)
  const storageKey = `gramgpt:chat-mailings:${apiUrl}`
  const request = useCallback(async (path, options) => {
    const response = await fetch(`${apiUrl}/api/${path}`, options)
    const data = response.status === 204 ? null : await response.json().catch(() => null)
    if (!response.ok) {
      const detail = data?.detail
      if (Array.isArray(detail) && detail.length && /^chat-mailings\/profiles(?:\/\d+)?(?:\?|$)/.test(path)) {
        throw new Error(profileValidationError(detail))
      }
      const reasons = detail?.sources?.flatMap(source => source.errors.map(key => `${source.title ?? source.chat_id} — ${errors[key] ?? 'Помилка перевірки джерела'}`))
      throw new Error(uiError(detail, reasons?.join(' · ') || undefined))
    }
    return data
  }, [apiUrl])
  const accounts = useData(request, 'accounts', revision)
  const chats = useData(request, root + '/sources/page?limit=50', revision)
  const selectedChats = useData(request, form.chat_ids.length ? route(root + '/sources/page', {
    chat_ids: form.chat_ids, limit: 100,
  }) : null, revision)
  const vacancy = useData(request, form.vacancy_id ? `vacancies/${form.vacancy_id}` : null, revision)
  const media = useData(request, form.media_id ? `${root}/media/${form.media_id}/metadata` : null, revision)
  const coordinator = useData(request, 'coordinator/status', revision, 3000)
  const history = useData(request, profile && route(root + '/runs', { profile_id: profile.id, limit: 10 }), revision, 3000)
  const currentRun = history.data?.find(run => active.includes(run.status)) ?? history.data?.[0]
  const recruiters = accounts.data ?? empty
  const catalog = [...new Map([...(chats.data ?? []), ...(selectedChats.data ?? [])]
    .map(chat => [chat.telegram_chat_id, chat])).values()]
  const select = useCallback(row => {
    editVersion.current += 1
    failedDraft.current = null
    pendingWrite.current = null
    setProfile(row)
    setForm(profileForm(row))
    setDraftKey(row?.draft_key ?? newDraftKey())
    setDirty(false)
  }, [])

  useEffect(() => {
    const controller = new AbortController()
    const { signal } = controller
    let saved
    try { saved = JSON.parse(localStorage.getItem(storageKey)) } catch { saved = null }
    async function restore() {
      try {
        const row = saved?.profile?.id
          ? await request(`${root}/profiles/${saved.profile.id}`, { signal })
          : saved ? null : (await request(`${root}/profiles?limit=1`, { signal }))[0]
        if (signal.aborted) return
        const remotePayload = row ? payloadKey(profileForm(row)) : null
        if (saved?.form && remotePayload !== payloadKey(saved.form)) {
          pendingWrite.current = saved.pending ?? null
          const revision = saved.pending === remotePayload ? row?.revision : saved.profile?.revision
          setProfile(row ? { ...row, revision } : saved.profile)
          setForm({ ...defaultProfile, ...saved.form })
          setDraftKey(saved.draftKey ?? newDraftKey())
          setDirty(true)
        } else {
          select(row)
        }
      } catch (error) {
        if (signal.aborted) return
        if (saved?.form) {
          pendingWrite.current = saved.pending ?? null
          setProfile(saved.profile)
          setForm({ ...defaultProfile, ...saved.form })
          setDraftKey(saved.draftKey ?? newDraftKey())
          setDirty(true)
        }
        setResult({ error: uiError(error.message) })
      } finally {
        if (!signal.aborted) setRestoring(false)
      }
    }
    void restore()
    return () => controller.abort()
  }, [request, select, storageKey])

  const keepDraft = useCallback((profile, draftKey, form) => {
    try {
      localStorage.setItem(storageKey, JSON.stringify({
        profile: profile && {
          id: profile.id, revision: profile.revision, name: profile.name,
          account_ids: profile.account_ids, enabled: profile.enabled, dry_run: profile.dry_run,
        },
        draftKey, form, pending: pendingWrite.current,
      }))
    } catch { /* SQLite autosave remains available when browser storage is full or disabled. */ }
  }, [storageKey])

  useEffect(() => {
    if (restoring) return
    keepDraft(profile, draftKey, dirty ? form : null)
  }, [restoring, keepDraft, profile, draftKey, dirty, form])

  function edit(key, value) {
    editVersion.current += 1
    setForm(current => ({
      ...current, [key]: value,
      ...(key === 'account_ids' && { account_group_sources: Object.fromEntries(Object.entries(current.account_group_sources)
        .filter(([id]) => value.includes(Number(id)))) }),
      ...(key === 'account_ids' && { account_pace: Object.fromEntries(Object.entries(current.account_pace ?? {})
        .filter(([id]) => value.includes(Number(id)))) }),
      ...(key === 'chat_ids' && { chat_templates: current.chat_templates.filter(item => value.includes(item.chat_id)) }),
      ...(key === 'chat_ids' && { group_schedule: Object.fromEntries(Object.entries(current.group_schedule)
        .filter(([id]) => value.includes(Number(id)))) }),
      ...(key === 'chat_ids' && { extra_materials: current.extra_materials.filter(item => !item.chat_id || value.includes(item.chat_id)) }),
    }))
    setDirty(true)
  }
  const perform = useCallback(async (operation, { quiet = false } = {}) => {
    // Дія користувача чекає завершення фонового автозбереження, а не губиться.
    while (!quiet && operationLock.current?.quiet) await operationLock.current.done
    if (operationLock.current) return cancelledAction
    const lock = { quiet }
    lock.done = new Promise(resolve => { lock.release = resolve })
    operationLock.current = lock
    setBusy(true)
    if (!quiet) setResult(null)
    try {
      const message = await operation()
      // Автозбереження не затирає повідомлення про результат попередньої дії.
      if (message) setResult(current => quiet && current ? current : { message })
    } catch (error) {
      setResult({ error: uiError(error.message) })
      return failedAction(error)
    } finally {
      operationLock.current = null
      lock.release()
      setBusy(false)
      setRevision(current => current + 1)
    }
  }, [])
  const save = useCallback(async (automatic = false) => {
    return perform(async () => {
      const payload = profilePayload(form)
      if (!payload) throw new Error('Перевірте назву кампанії, незаповнені матеріали, додаткові повідомлення та введений час. Незавершені зміни зберігаються в цьому браузері.')
      const version = editVersion.current
      failedDraft.current = form
      const previousWrite = pendingWrite.current
      const submitted = payloadKey(form)
      pendingWrite.current = submitted
      keepDraft(profile, draftKey, form)
      setSaveInfo({ state: 'saving', at: null, error: null })
      let row
      try {
        row = await request(profile
          ? route(`${root}/profiles/${profile.id}`, { revision: profile.revision })
          : root + '/profiles', json(profile ? 'PUT' : 'POST', { ...payload, draft_key: draftKey }))
      } catch (error) {
        setSaveInfo({ state: 'error', at: null, error: uiError(error.message) })
        throw error
      }
      // «Збережено» показується лише після відповіді backend.
      setSaveInfo({ state: 'saved', at: Date.now(), error: null, profileId: row.id })
      const stored = payloadKey(profileForm(row))
      if (!profile && stored !== submitted && stored !== previousWrite) {
        throw new Error('Цю чернетку вже збережено з іншими даними. Відкрийте її актуальну версію зі списку кампаній.')
      }
      if (version === editVersion.current && (profile || stored === submitted)) {
        select(row)
      } else {
        pendingWrite.current = null
        setProfile(row)
        failedDraft.current = null
      }
      return automatic ? 'Чернетку збережено автоматично.' : 'Профіль кампанії збережено.'
    }, { quiet: automatic })
  }, [draftKey, form, keepDraft, perform, profile, request, select])
  // Чернетка зберігається й у браузері, але браузер попереджає, доки SQLite не підтвердила збереження.
  useUnsavedWarning(dirty)
  useEffect(() => {
    if (restoring || !dirty || busy || failedDraft.current === form || !profilePayload(form)) return
    const timer = setTimeout(() => { void save(true) }, 1000)
    return () => clearTimeout(timer)
  }, [busy, dirty, form, restoring, save])
  function dispatch(path, message, confirm) {
    if (confirm && !window.confirm(confirm)) return
    return perform(async () => { await request(`coordinator/${path}`, { method: 'POST' }); return message })
  }
  const status = coordinator.data
  // Перелік того, що бракує до запуску; кожен пункт веде до потрібного кроку.
  const library = libraryMode(form)
  const enabledMaterials = form.library_materials.filter(item => item.enabled)
  const publicationDay = form.scheduled_at ? form.scheduled_at.slice(0, 10) : today()
  const staleMaterials = enabledMaterials.filter(item => !materialCurrent(item, publicationDay))
  const missing = [
    ['account_ids', 'Виберіть акаунти', 'mailing-step-accounts'], ['chat_ids', 'Виберіть групи', 'mailing-sources'],
    ...(library ? [] : [['vacancy_id', 'Виберіть перевірену вакансію', 'mailing-editor'], ['template_id', 'Додайте шаблон', 'mailing-editor']]),
  ].filter(([field]) => !form[field] || form[field].length === 0)
  if (library) {
    if (!enabledMaterials.length) missing.push(['library_materials', 'Додайте готові матеріали до бібліотеки', 'mailing-editor'])
    else if (form.material_selection === 'single' && !enabledMaterials.some(item => item.id === form.selected_material_id)) {
      missing.push(['selected_material', 'Виберіть матеріал для публікації', 'mailing-editor'])
    } else if (form.material_selection === 'ab' && enabledMaterials.length < 2) {
      missing.push(['ab_materials', 'Для A/B-тестування увімкніть щонайменше два матеріали', 'mailing-editor'])
    }
    if (enabledMaterials.length && staleMaterials.length === enabledMaterials.length && !form.vacancy_id) {
      missing.push(['material_currency', 'Підтвердьте актуальність матеріалів на дату публікації', 'mailing-editor'])
    }
  }
  if (!Number.isFinite(Date.parse(form.scheduled_at))) missing.push(['scheduled_at', 'Вкажіть майбутній час публікації', 'mailing-schedule'])
  else if (pastDate(form.scheduled_at)) missing.push(['scheduled_at', 'Час публікації вже минув: вкажіть майбутній', 'mailing-schedule'])
  if (!Number(form.max_groups_per_account) || !Number(form.daily_posts_per_account)) {
    missing.push(['account_limits', 'Вкажіть ліміти груп і публікацій на акаунт', 'mailing-schedule'])
  }
  if (form.dialogue.mode === 'text' && !form.dialogue.text.trim()) {
    missing.push(['dialogue', 'Додайте текст стандартної відповіді або вимкніть цей режим', 'mailing-dialogues'])
  }
  if (!form.enabled) missing.push(['enabled', 'Увімкніть кампанію', 'mailing-schedule'])
  function goTo(id) {
    const panel = document.getElementById(id)
    if (!panel) return
    if (panel.tagName === 'DETAILS') panel.open = true
    panel.scrollIntoView({ block: 'start', behavior: 'smooth' })
  }
  const historyProps = { Section, apiUrl, request, revision, chats: catalog, accounts: recruiters, perform }
  function importGroups(ids) {
    setTab('campaign')
    select(null)
    setForm({ ...defaultProfile, name: 'Перевірені групи', chat_ids: ids })
    setDirty(true)
  }
  const tabs = <div className="mailing-tabs" role="tablist" aria-label="Розділи чат-розсилок">
    {[['campaign', 'Кампанія', SlidersHorizontal], ['stats', 'Статистика', BarChart3]].map(([key, label, Icon]) =>
      <button key={key} type="button" role="tab" aria-selected={tab === key} aria-pressed={tab === key}
        className={button} onClick={() => setTab(key)}><Icon aria-hidden="true" className="mailing-inline-icon" />{label}</button>)}
  </div>
  if (restoring) return <p className="mailing-state" role="status">Відновлюємо кампанію…</p>
  if (tab === 'stats') return <div className="mailing-workspace">
    {tabs}
    <Feedback result={result} />
    <MailingStatistics apiUrl={apiUrl} request={request} revision={revision} perform={perform} busy={busy} onImport={importGroups} />
  </div>
  const materialsTitle = library ? `3. Готові матеріали · ${enabledMaterials.length}` : '3. Матеріали · шаблон вакансії'
  return <div className="mailing-workspace">
    {tabs}
    <div className="mailing-card mailing-account-strip">
      <div className="mailing-profile-strip">
        <Fold id="mailing-profiles" title="Заготовки запуску" Icon={CalendarClock}>
          <Profiles Section={Section} request={request} revision={revision} profile={profile} onSelect={select} perform={perform} dirty={dirty} busy={busy} />
          <Section title="Налаштування профілю">
            <Field label="Назва кампанії"><input className={input} maxLength={120} value={form.name} onChange={e => edit('name', e.target.value)} /></Field>
          </Section>
        </Fold>
        <ActionButton type="button" className={primary} onClick={() => save()} disabled={busy || !dirty}
          disabledReason={why([[busy, 'Недоступно: виконується інша операція, зачекайте.'], [!dirty, 'Змін немає: профіль уже збережено.']])}>Зберегти профіль</ActionButton>
      </div>
      {(profile || dirty) && <p className="mailing-profile-state">{profile?.name ?? 'Нова заготовка'}{dirty ? ' · Незбережені зміни' : ''}</p>}
      <SaveState state={saveInfo.state === 'saving' ? 'saving' : saveInfo.state === 'error' && dirty ? 'error'
        : dirty ? 'dirty' : profile ? 'saved' : null}
        savedAt={saveInfo.state === 'saved' && saveInfo.profileId === profile?.id ? saveInfo.at : profile?.updated_at} error={saveInfo.error} />
    </div>
    <Feedback result={result} />
    <ol className="mailing-steps" aria-label="Етапи підготовки кампанії">
      {[['mailing-step-accounts', 'Акаунти', !form.account_ids.length], ['mailing-sources', 'Групи', !form.chat_ids.length],
        ['mailing-editor', 'Матеріали', missing.some(([, , target]) => target === 'mailing-editor')],
        ['mailing-schedule', 'Графік і запуск', missing.some(([, , target]) => target === 'mailing-schedule')],
        ['mailing-control', 'Перевірка готовності', Boolean(missing.length)], ['mailing-control', 'Запуск', Boolean(missing.length) || dirty]]
        .map(([target, label, pending], index) => <li key={label} className={pending ? 'pending' : 'done'}>
          <button type="button" className="mailing-step-link" onClick={() => goTo(target)}
            aria-label={`Крок ${index + 1}: ${label} — ${pending ? 'потребує дій' : 'готово'}`}>
            <span aria-hidden="true">{index + 1}</span>{label}</button></li>)}
    </ol>
    {accountPicker && <AccountPicker accounts={recruiters} selected={form.account_ids}
      onClose={() => setAccountPicker(false)} onConfirm={ids => edit('account_ids', ids)} />}
    <section id="mailing-step-accounts" className="mailing-card">
      <header className="mailing-card-header">
        <h2 className="mailing-heading"><Users aria-hidden="true" />1. Акаунти <span className="mailing-count">{form.account_ids.length}</span></h2>
        <ActionButton className={button} type="button" onClick={() => setAccountPicker(true)}>Вибрати акаунти</ActionButton>
      </header>
      <div className="mailing-card-body">
        <p className="text-sm text-gray-300">{form.account_ids.length
          ? form.account_ids.map(id => recruiters.find(account => account.id === id)?.name ?? `#${id}`).join(', ')
          : 'Акаунти ще не вибрано.'}</p>
      </div>
    </section>
    <Fold id="mailing-sources" title={<>2. Групи <span className="mailing-count">{form.chat_ids.length}</span></>} Icon={Hash} defaultOpen>
      <p className="text-sm text-gray-400">Групи без чинного погодження, прав акаунта чи дозволу на вкладення не блокують кампанію: вони лишаються в резерві з причиною й не отримують публікацій.</p>
      <AccountGroupSources ids={form.account_ids} accounts={recruiters} modes={form.account_group_sources}
        onChange={modes => edit('account_group_sources', modes)} />
      <BulkApproval selected={form.chat_ids} request={request} perform={perform} revision={revision} busy={busy} />
      <Feedback result={chats} /><Feedback result={selectedChats} /><Sources
      chats={catalog} accountIds={form.account_ids} selected={form.chat_ids}
      setSelected={ids => edit('chat_ids', ids)} request={request} perform={perform} revision={revision} SourceImportPanel={SourceImportPanel}
      mediaKind={media.data?.kind} vacancyId={form.vacancy_id} busy={busy} extraCount={form.extra_materials.length} /></Fold>
    <Fold id="mailing-editor" title={materialsTitle} Icon={SlidersHorizontal} defaultOpen>
      <fieldset className="mailing-mode">
        <legend>Джерело публікацій</legend>
        <label><input type="radio" name="mailing-material-mode" checked={library}
          onChange={() => edit('material_selection', 'ordered')} /> Готові матеріали з бібліотеки</label>
        <label><input type="radio" name="mailing-material-mode" checked={!library}
          onChange={() => edit('material_selection', 'legacy')} /> Шаблон і вакансія з каталогу</label>
      </fieldset>
      {library ? <>
        <p className="text-sm text-gray-400">Тексти, зображення й зображення з підписами публікуються як є. Окремий текстовий шаблон і запис у каталозі вакансій не потрібні.</p>
        <MailingLibrary apiUrl={apiUrl} form={form} edit={edit} request={request} perform={perform} busy={busy} />
      </> : <>
        <Templates request={request} perform={perform} revision={revision} selected={form.template_id}
          onSelect={id => edit('template_id', id)} vacancyId={form.vacancy_id} busy={busy}
          vacancyPicker={<><Feedback result={vacancy} /><CatalogPicker request={request} revision={revision} path="vacancies" params={{ status: 'verified' }}
          label="Перевірена вакансія" placeholder="Вибрати вакансію" value={form.vacancy_id} selected={vacancy.data}
          onChange={id => edit('vacancy_id', Number(id) || '')} accept={item => item.current}
          describe={item => `${item.title} · ${item.country}${item.current ? '' : ' · втратила чинність'}`} /></>}>
          <FormatSelect value={form.text_format} onChange={value => edit('text_format', value)} />
          <Media apiUrl={apiUrl} request={request} perform={perform} revision={revision} value={form.media_id} onChange={id => edit('media_id', id)} />
        </Templates>
      </>}
      {(!library || form.extra_materials.length > 0) && <details className="mailing-subpanel">
        <summary>Ланцюжок повідомлень ({form.extra_materials.length})</summary>
        <ExtraMaterials form={form} chats={catalog} request={request} revision={revision} profile={profile}
          dirty={dirty} accounts={recruiters} apiUrl={apiUrl}
          onChange={items => edit('extra_materials', items)} />
      </details>}
      {(!library || form.chat_templates.length > 0) && <details className="mailing-subpanel"><summary>Індивідуальні тексти для чатів ({form.chat_templates.length})</summary>
        {library && <p className="text-sm text-amber-300">Ці групи отримають індивідуальний шаблон замість матеріалу бібліотеки.</p>}
        <ChatTemplates chats={catalog} selected={form.chat_ids} values={form.chat_templates}
          onChange={value => edit('chat_templates', value)} request={request} revision={revision} />
      </details>}
    </Fold>
    <section id="mailing-schedule" className="mailing-card">
      <header className="mailing-card-header"><h2 className="mailing-heading"><CalendarClock aria-hidden="true" />4. Графік і параметри запуску</h2></header>
      <div className="mailing-card-body space-y-3">
        <p className="text-sm text-gray-400">Усі обов’язкові налаштування запуску зібрано тут.</p>
        <div className={grid}>
          <Field label={`Погоджена дата й час (${Intl.DateTimeFormat().resolvedOptions().timeZone})`}><input className={input} type="datetime-local" value={form.scheduled_at} onChange={e => edit('scheduled_at', e.target.value)} /></Field>
          <Field label="Максимум груп на один акаунт"><input className={input} type="number" min="1" max="100" required
            value={form.max_groups_per_account ?? ''} onChange={e => edit('max_groups_per_account', e.target.value)} /></Field>
          <Field label="Публікацій на один акаунт за добу"><input className={input} type="number" min="1" max="100" required
            value={form.daily_posts_per_account ?? ''} onChange={e => edit('daily_posts_per_account', e.target.value)} /></Field>
        </div>
        <Hours title="Робочий графік кампанії" value={form.hours} onChange={value => edit('hours', value)} quick />
        <Check label="Кампанію увімкнено" checked={form.enabled} onChange={value => edit('enabled', value)} />
        <Check label="Тестовий режим без надсилання" checked={form.dry_run} onChange={value => {
          if (value || window.confirm('Перевести профіль у режим реальних публікацій? Кожен запуск потребуватиме окремого погодження.')) edit('dry_run', value)
        }} />
      </div>
    </section>
    <Fold id="mailing-control" title="5–6. Перевірка готовності й запуск" Icon={Play} defaultOpen>
      <div className="mailing-readiness"><h3>До запуску залишилося</h3>
        {missing.length
          ? <ul className="list-inside list-disc space-y-1 text-sm text-amber-300">
              {missing.map(([field, label, target]) => <li key={field}>
                <button type="button" className="mailing-text-action" onClick={() => goTo(target)}>{label}</button></li>)}
            </ul>
          : <p className="text-sm text-gray-300">{dirty ? 'Зачекайте автозбереження, потім симулюйте кампанію.' : 'Симулюйте кампанію: вона перевірить погодження груп, актуальність матеріалів і ліміти Telegram.'}</p>}
        {library && staleMaterials.length > 0 && staleMaterials.length < enabledMaterials.length &&
          <p className="text-sm text-gray-400">Неактуальні на дату публікації матеріали ({staleMaterials.length}) буде пропущено.</p>}
      </div>
      <dl className="mailing-metrics">
        {[['Акаунти', form.account_ids.length], ['Групи', form.chat_ids.length],
          ['Матеріали', library ? `${enabledMaterials.length - staleMaterials.length} із ${enabledMaterials.length}` : '—'],
          ['Ліміт на акаунт', form.max_groups_per_account ? `${form.max_groups_per_account} груп · ${form.daily_posts_per_account || '—'}/добу` : '—']]
          .map(([label, value]) => <div key={label}><dt>{label}</dt><dd>{value}</dd></div>)}
      </dl>
      <Control key={`${profile?.id}:${profile?.revision}`} {...historyProps} profile={profile} dirty={dirty} busy={busy} coordinator={status} history={history} />
      <details className="mailing-subpanel">
        <summary>Попередній перегляд для окремої групи</summary>
        <EditorPreview key={profile?.id} profile={profile} form={form} chats={catalog} request={request}
          dirty={dirty} accounts={recruiters} apiUrl={apiUrl} revision={revision} />
      </details>
      <div className="flex flex-wrap gap-2">
        <ActionButton type="button" className={button + ' text-red-200'} disabled={busy || !status || status.automation.emergency_stopped} disabledReason={why([[busy, 'Недоступно: виконується інша операція, зачекайте.'], [!status, 'Недоступно: стан координатора ще завантажується.'], [status?.automation.emergency_stopped, 'Недоступно: аварійну зупинку вже виконано.']])}
          onClick={() => dispatch('emergency-stop', 'Глобальну аварійну зупинку активовано.', 'Аварійно зупинити автоматизацію всього GramGPT?')}>Аварійна зупинка</ActionButton>
      </div>
    </Fold>
    <Fold id="mailing-history" title="Підсумок запуску" Icon={BarChart3}
      action={<ActionButton type="button" className={button + ' mailing-fold-action'} onClick={() => setShowHistory(true)}>Історія розсилок</ActionButton>}>
      <p className="text-sm text-gray-400">{currentRun ? `Запуск №${currentRun.id} · ${statuses[currentRun.status]}` : 'Статистика вибраного профілю з’явиться після запуску.'}</p>
      <dl className="mailing-metrics">
        {[['Цілі', currentRun?.total], ['Доставлено', currentRun?.counts.published],
          ['Видалено після публікації', currentRun?.counts.confirmed_deleted], ['Помилки', currentRun?.counts.failed]]
          .map(([label, value]) => <div key={label}><dt>{label}</dt><dd>{value ?? 0}</dd></div>)}
      </dl>
      {currentRun && <Counts counts={currentRun.counts} />}
    </Fold>
    {showHistory && <HistoryDialog historyProps={historyProps} onClose={() => setShowHistory(false)} />}
    <details id="mailing-advanced" className="mailing-advanced">
      <summary>Розширені налаштування</summary>
      <div className="mailing-stack">
        <Fold id="mailing-calendar" title="Темп і режим роботи" Icon={SlidersHorizontal}>
          <div className="mailing-stack">
          <Section title="Темп і ліміти">
            <p className="text-sm text-gray-300">У черзі {status?.tasks?.pending ?? '—'} · У роботі {status?.tasks?.running ?? '—'}</p>
            <MailingPace form={form} edit={edit} accounts={recruiters} campaignFields={<div className="space-y-3">
              <Duration label="Мінімальний інтервал в одній групі" min={60} value={intervalSeconds(form, 'min_interval')}
                onChange={value => edit('min_interval_seconds', value)} />
              <Duration label="Інтервал одного акаунта між різними групами (0 — вимкнено)"
                value={intervalSeconds(form, 'account_min_interval')} onChange={value => edit('account_min_interval_seconds', value)} />
              <div className={grid}>
                <Field label="Максимум погоджених публікацій"><input className={input} type="number" min="1" max="100"
                  value={form.max_publications} onChange={e => edit('max_publications', e.target.value)} /></Field>
                <Field label="Максимум одночасних завдань профілю"><input className={input} type="number" min="1" max="8"
                  value={form.task_concurrency} onChange={e => edit('task_concurrency', e.target.value)} /></Field>
              </div>
              <p className="text-sm text-gray-400">Ліміти груп і публікацій на акаунт задаються в кроці 4. Кожна група закріплюється за одним акаунтом. Групи понад ліміти потрапляють у резерв і не публікуються.</p>
            </div>} />
          </Section>
          <Section title="Розклад і вікна">
            <Field label="Допустиме запізнення у хвилинах"><input className={input} type="number" min="1" max="120" value={form.grace_minutes} onChange={e => edit('grace_minutes', e.target.value)} /></Field>
            {!!form.chat_ids.length && <details className="mailing-subpanel">
              <summary>Окремий час публікації для груп</summary>
              <p className="text-sm text-gray-400">Порожнє поле використовує погоджений час кампанії.</p>
              <div className={grid}>{form.chat_ids.map(id => <Field key={id}
                label={catalog.find(chat => chat.telegram_chat_id === id)?.title ?? String(id)}>
                <input className={input} type="datetime-local" value={form.group_schedule[id] ?? ''} onChange={event => {
                  const schedule = { ...form.group_schedule }
                  if (event.target.value) schedule[id] = event.target.value
                  else delete schedule[id]
                  edit('group_schedule', schedule)
                }} />
              </Field>)}</div>
            </details>}
            <Check label="Пропускати некритичні помилки" checked={form.skip_noncritical_errors}
              onChange={value => edit('skip_noncritical_errors', value)} />
          </Section>
          </div>
          <details className="mailing-subpanel">
            <summary>Особливі налаштування й календар</summary>
            <p className="text-sm text-gray-400">Частоту налаштовують у правилах групи. Симуляція перевіряє робочі години, квоти й мінімальний інтервал. Координатор враховує Slow Mode і FloodWait.</p>
            <History {...historyProps} calendar />
          </details>
        </Fold>
        <Fold id="mailing-preparation" title="Підготовка груп і членство акаунтів" Icon={ShieldCheck}>
          <MailingPreparation profile={profile} dirty={dirty} request={request} perform={perform} busy={busy}
            revision={revision} onProfile={select} />
        </Fold>
        <Fold id="mailing-dialogues" title="Нейродіалоги" Icon={MessageSquare}>
          <NeuroDialogues value={form.dialogue} onChange={value => edit('dialogue', value)} request={request}
            revision={revision} profile={profile} dirty={dirty} openCandidates={openCandidates} perform={perform} />
        </Fold>
        <Fold id="mailing-diagnostics" title="Діагностика акаунтів і черги" Icon={ShieldCheck}>
          <Feedback result={coordinator} />
          <p className="text-sm text-gray-300">Підключені акаунти {recruiters.filter(account => account.status === 'connected').length}
            {' · '}У черзі {status?.tasks?.pending ?? '—'} · У роботі {status?.tasks?.running ?? '—'}</p>
          {status && <>
            <p className="text-sm text-gray-300">{status.automation.emergency_stopped ? 'Діє аварійна зупинка'
              : status.paused ? (status.pause_reason === 'rate_limit' ? `Обмеження Telegram до ${dateLabel(status.paused_until)}` : 'Координатор на паузі')
                : status.running ? 'Координатор працює' : 'Координатор зупинено'} · {status.automation.enabled ? 'Автоматизація увімкнена' : 'Автоматизація вимкнена'}</p>
            <div className="mt-2 flex flex-wrap gap-2">
              {status.automation.emergency_stopped && <ActionButton type="button" className={button} disabled={busy} onClick={() => dispatch('reset-emergency', 'Аварійне блокування скинуто.', 'Скинути глобальне аварійне блокування?')}>Скинути аварійне блокування</ActionButton>}
              {!status.automation.emergency_stopped && !status.automation.enabled && <ActionButton type="button" className={button} disabled={busy} onClick={() => {
                if (!window.confirm('Увімкнути спільну автоматизацію GramGPT? Раніше погоджені завдання можуть відновитися після запуску координатора.')) return
                return perform(async () => { await request('coordinator/automation', json('PUT', { enabled: true })); return 'Спільну автоматизацію увімкнено.' })
              }}>Увімкнути спільну автоматизацію</ActionButton>}
              {!status.running && status.automation.enabled && <ActionButton type="button" className={button} disabled={busy} onClick={() => dispatch('start', 'Координатор запущено.', 'Запустити спільний координатор GramGPT?')}>Запустити координатор</ActionButton>}
              {status.paused && <ActionButton type="button" className={button} disabled={busy} onClick={() => dispatch('resume', 'Координатор відновлено.')}>Відновити координатор</ActionButton>}
            </div>
          </>}
        </Fold>
        <Fold id="mailing-blacklist" title="Чорний список груп" Icon={Ban}>
          <MailingExclusions apiUrl={apiUrl} request={request} perform={perform} revision={revision} busy={busy} />
        </Fold>
      </div>
    </details>
  </div>
}
