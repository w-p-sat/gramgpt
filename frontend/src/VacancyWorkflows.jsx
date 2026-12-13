import { why } from './uiState'
import ActionButton, { ActionForm } from './ActionButton'
import { failedAction, isFailedAction } from './buttonActions'
import { useState } from 'react'
import { FieldError, SaveState } from './StatusBadge'
import { useAutosave, useDraftState } from './uiHooks'
import { fieldProps, focusFirstInvalid, hasErrors, summary, validate } from './validation'

export const vacancyFormInput = 'rounded-lg border border-white/10 bg-[#090b0a] px-3 py-2 text-sm text-white'
const primary = 'w-fit rounded-lg bg-[#a3ff12] px-3 py-2 font-semibold text-black disabled:opacity-40'
const action = 'rounded-lg border border-white/10 px-3 py-2 disabled:opacity-40'

const vacancyFields = [
  ['title', 'Назва вакансії', 160, true], ['country', 'Країна', 90, true],
  ['city', 'Місто', 120], ['salary', 'Зарплата', 200],
  ['source', 'Джерело', 2000, true], ['valid_until', 'Актуальна до'],
  ['terms', 'Умови', 4000], ['description', 'Опис', 8000, true],
]
const vacancyLabels = { draft: 'Чернетка', verified: 'Перевірено', archived: 'Архів' }

function toVacancyForm(record) {
  return { id: record?.id, updated_at: record?.updated_at,
    ...Object.fromEntries(vacancyFields.map(([key]) => [key, record?.[key] ?? ''])) }
}

function jsonOptions(method, data) {
  return { method, headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(data) }
}

function useOperation(refresh) {
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [notice, setNotice] = useState('')
  async function run(execute, message) {
    setBusy(true)
    setError('')
    setNotice('')
    try {
      const result = await execute()
      setNotice(message)
      refresh()
      return result
    } catch (error) {
      setError(error.message)
      return failedAction(error)
    } finally {
      setBusy(false)
    }
  }
  return { busy, error, notice, run }
}

function OperationFeedback({ state }) {
  return <>
    {state.notice && <p role="status" className="text-sm text-gray-300">{state.notice}</p>}
    {state.error && <p role="alert" className="text-sm text-red-300">{state.error}</p>}
  </>
}

export function VacancyCatalog({ Section, vacancies, request, refresh }) {
  const [form, setForm, draft] = useDraftState('vacancy.form', () => toVacancyForm())
  const [touched, setTouched] = useState(false)
  const state = useOperation(refresh)
  const entry = vacancies.find(item => item.id === form.id)
  const archived = entry?.status === 'archived'
  const dirty = vacancyFields.some(([key]) => form[key] !== (entry?.[key] ?? ''))
  const errors = validate(vacancyFields.filter(([, , , required]) => required)
    .map(([key, label]) => [key, !String(form[key] ?? '').trim(), `Заповніть поле «${label}».`]))
  const shown = touched ? errors : {}

  async function save(event) {
    event.preventDefault()
    setTouched(true)
    if (hasErrors(errors)) {
      focusFirstInvalid(event.currentTarget)
      return failedAction(summary(errors))
    }
    const data = Object.fromEntries(vacancyFields.map(([key, , , required]) => [
      key, required ? form[key] : form[key] || null,
    ]))
    const saved = await state.run(() => request(
      form.id ? `vacancies/${form.id}` : 'vacancies', jsonOptions(form.id ? 'PUT' : 'POST', data),
    ), 'Вакансію збережено.')
    if (isFailedAction(saved)) return saved
    if (saved) draft.clear(toVacancyForm(saved))
    setTouched(false)
  }

  async function changeStatus(operation) {
    const saved = await state.run(() => request(
      `vacancies/${form.id}/${operation}`,
      operation === 'verify' ? jsonOptions('POST', { expected_updated_at: form.updated_at }) : { method: 'POST' },
    ), operation === 'verify' ? 'Перевірку зафіксовано.' : 'Вакансію архівовано.')
    if (isFailedAction(saved)) return saved
    if (saved) setForm(toVacancyForm(saved))
  }

  return <Section title="Каталог вакансій">
    <label className="grid max-w-lg gap-1 text-sm text-gray-300">
      Вакансія
      <select className={vacancyFormInput} value={form.id ?? ''} disabled={state.busy}
        onChange={event => {
          setTouched(false)
          draft.clear(toVacancyForm(vacancies.find(item => String(item.id) === event.target.value)))
        }}>
        <option value="">Нова вакансія</option>
        {vacancies.map(item => <option key={item.id} value={item.id}>{item.title} · {vacancyLabels[item.status]}</option>)}
      </select>
    </label>
    <SaveState state={draft.state} savedAt={draft.savedAt} error={draft.error} />
    <ActionForm className="space-y-3 text-sm text-gray-300" onSubmit={save} noValidate>
      <div className="grid gap-3 md:grid-cols-2">
        {vacancyFields.map(([key, label, max, required]) => {
          const field = {
            value: form[key], required, maxLength: max, disabled: state.busy || archived,
            className: vacancyFormInput, onChange: event => setForm({ ...form, [key]: event.target.value }),
            ...fieldProps(shown, key, 'vacancy'),
          }
          return <label key={key} className="grid gap-1">
            {label}
            {key === 'description' || key === 'terms' ? <textarea rows={3} {...field} />
              : <input type={key === 'valid_until' ? 'date' : 'text'} {...field} />}
            <FieldError errors={shown} field={key} prefix="vacancy" />
          </label>
        })}
      </div>
      <div className="flex flex-wrap gap-2">
        <ActionButton className={primary} type="submit" disabled={state.busy || archived || !dirty}
          disabledReason={why([[state.busy, 'Вакансія зберігається.'], [archived, 'Архівну вакансію не можна змінювати.'],
            [!dirty, entry ? 'Змін немає: вакансію вже збережено.' : 'Заповніть поля нової вакансії.']])}>Зберегти вакансію</ActionButton>
        {entry && !archived && <>
          <ActionButton className={action} type="button" disabled={state.busy || dirty || !form.valid_until}
            disabledReason={why([[state.busy, 'Вакансія зберігається.'], [dirty, 'Спочатку збережіть зміни вакансії.'],
              [!form.valid_until, 'Вкажіть дату «Актуальна до».']])}
            onClick={() => changeStatus('verify')}>Підтвердити актуальність</ActionButton>
          <ActionButton className={action} type="button" disabled={state.busy}
            disabledReason={why([[state.busy, 'Вакансія зберігається.']])} onClick={() => changeStatus('archive')}>Архівувати</ActionButton>
        </>}
      </div>
    </ActionForm>
    <OperationFeedback state={state} />
  </Section>
}

function importError(input) {
  if (!input.trim()) return 'Вставте JSON-масив вакансій.'
  try {
    const rows = JSON.parse(input)
    if (!Array.isArray(rows)) return 'Потрібен JSON-масив: текст має починатися з [ і закінчуватися ].'
    if (rows.length < 1 || rows.length > 500) return `Масив має містити від 1 до 500 записів (зараз ${rows.length}).`
    return ''
  } catch (error) {
    return `JSON містить помилку: ${error.message}`
  }
}

export function VacancyImport({ Section, request, refresh }) {
  const [input, setInput, draft] = useDraftState('vacancy.import', '')
  const [invalid, setInvalid] = useState('')
  const [result, setResult] = useState(null)
  const state = useOperation(refresh)

  async function submit(event) {
    event.preventDefault()
    setResult(null)
    const problem = importError(input)
    setInvalid(problem)
    if (problem) {
      focusFirstInvalid(event.currentTarget)
      return failedAction(problem)
    }
    const rows = JSON.parse(input)
    const imported = await state.run(() => request('vacancies/import', jsonOptions('POST', { rows })), 'Імпорт завершено.')
    if (isFailedAction(imported)) return imported
    draft.clear('')
    setResult(imported)
  }

  return <Section title="Імпорт вакансій">
    <ActionForm onSubmit={submit} className="grid gap-2 text-sm text-gray-300" noValidate>
      <label className="grid gap-1">
        JSON-масив до 500 вакансій
        <textarea className={vacancyFormInput} value={input} rows={4} required disabled={state.busy}
          {...fieldProps(invalid ? { rows: invalid } : {}, 'rows', 'vacancy-import')}
          onChange={event => { setInput(event.target.value); setInvalid('') }} />
        <FieldError errors={invalid ? { rows: invalid } : {}} field="rows" prefix="vacancy-import" />
      </label>
      <SaveState state={draft.state} savedAt={draft.savedAt} error={draft.error} />
      <ActionButton className={primary} type="submit" disabled={state.busy}
        disabledReason={why([[state.busy, 'Імпорт уже виконується.']])}>Імпортувати вакансії</ActionButton>
    </ActionForm>
    {result && <div className="text-sm text-gray-300">
      <p>Додано {result.added}. Дублікатів {result.duplicates}.</p>
      <ul>{result.invalid_rows.map(issue => <li key={issue.row}>Рядок {issue.row} · {issue.fields.join(', ')}</li>)}</ul>
    </div>}
    <OperationFeedback state={state} />
  </Section>
}

const initialPolicy = { rules: '', timezone: 'Europe/Kyiv', max_posts_per_day: 1, enabled: false }

function validTimezone(value) {
  try {
    new Intl.DateTimeFormat('uk-UA', { timeZone: value })
    return true
  } catch {
    return false
  }
}

export function SourcePolicyEditor({ Section, chats, policies, request, refresh }) {
  const [sourceId, setSourceId] = useState('')
  const [form, setForm] = useState(initialPolicy)
  const state = useOperation(refresh)
  const stored = policies.find(source => String(source.telegram_chat_id) === sourceId)
  const errors = validate([
    ['rules', !form.rules.trim(), 'Опишіть правила джерела: що дозволено публікувати.'],
    ['timezone', !validTimezone(form.timezone), 'Вкажіть часовий пояс IANA, наприклад Europe/Kyiv.'],
    ['max_posts_per_day', ![1, 2].includes(Number(form.max_posts_per_day)), 'Допустимо 1 або 2 публікації на добу.'],
  ])

  function selectSource(id) {
    setSourceId(id)
    const saved = policies.find(source => String(source.telegram_chat_id) === id)
    const next = saved ? Object.fromEntries(Object.keys(initialPolicy).map(key => [key, saved[key]])) : initialPolicy
    autosave.reset(saved ? { sourceId: id, ...next } : undefined)
    setForm(next)
  }

  function persist(value) {
    return request(`publication-sources/${value.sourceId}`, jsonOptions('PUT', {
      rules: value.rules, timezone: value.timezone, enabled: value.enabled, max_posts_per_day: Number(value.max_posts_per_day),
    })).then(result => { refresh(); return result })
  }

  // Правила, пояс і ліміт зберігаються автоматично; дозвіл на публікації змінюється лише кнопкою.
  const autosave = useAutosave(stored ? { sourceId, ...form } : null, persist, {
    enabled: Boolean(stored),
    blocked: hasErrors(errors) ? Object.values(errors)[0]
      : stored && form.enabled !== stored.enabled ? 'зміну дозволу на публікації підтвердіть кнопкою «Зберегти правила».' : '',
  })

  async function save(event) {
    event.preventDefault()
    if (hasErrors(errors)) {
      focusFirstInvalid(event.currentTarget)
      return failedAction(summary(errors))
    }
    const saved = await state.run(() => persist({ sourceId, ...form }), 'Правила джерела збережено.')
    if (!isFailedAction(saved)) autosave.markSaved({ sourceId, ...form })
    return saved
  }

  return <Section title="Джерела публікацій">
    <ActionForm onSubmit={save} className="grid gap-3 text-sm text-gray-300" noValidate>
      <label className="grid max-w-lg gap-1">Група або канал
        <select required className={vacancyFormInput} value={sourceId} disabled={state.busy}
          onChange={event => selectSource(event.target.value)}>
          <option value="">Виберіть джерело</option>
          {chats.filter(chat => ['channel', 'group', 'supergroup'].includes(chat.chat_type)).map(chat => (
            <option key={chat.telegram_chat_id} value={chat.telegram_chat_id}>{chat.title}</option>
          ))}
        </select>
      </label>
      {sourceId && <>
        <SaveState state={autosave.state} savedAt={autosave.savedAt} error={autosave.error} />
        <label className="grid gap-1">Правила джерела
          <textarea className={vacancyFormInput} rows={3} required maxLength={4000} value={form.rules} disabled={state.busy}
            {...fieldProps(errors, 'rules', 'policy')} onChange={event => setForm({ ...form, rules: event.target.value })} />
          <FieldError errors={errors} field="rules" prefix="policy" />
        </label>
        <div className="grid gap-3 sm:grid-cols-2">
          <label className="grid gap-1">Часовий пояс IANA
            <input className={vacancyFormInput} required maxLength={64} value={form.timezone} disabled={state.busy}
              {...fieldProps(errors, 'timezone', 'policy')} onChange={event => setForm({ ...form, timezone: event.target.value })} />
            <FieldError errors={errors} field="timezone" prefix="policy" />
          </label>
          <label className="grid gap-1">Публікацій на добу
            <input className={vacancyFormInput} type="number" min="1" max="2" step="1" required value={form.max_posts_per_day}
              {...fieldProps(errors, 'max_posts_per_day', 'policy')}
              disabled={state.busy} onChange={event => setForm({ ...form, max_posts_per_day: event.target.value })} />
            <FieldError errors={errors} field="max_posts_per_day" prefix="policy" />
          </label>
        </div>
        <label className="flex items-center gap-2">
          <input type="checkbox" className="accent-[#a3ff12]" checked={form.enabled} disabled={state.busy}
            onChange={event => setForm({ ...form, enabled: event.target.checked })} />
          Дозволити рекрутингові публікації
        </label>
        <ActionButton type="submit" className={primary} disabled={state.busy}
          disabledReason={why([[state.busy, 'Правила джерела зберігаються.']])}>Зберегти правила</ActionButton>
      </>}
    </ActionForm>
    <OperationFeedback state={state} />
  </Section>
}

export function DraftPlanner({ Section, vacancies, templates, drafts, policies, request, refresh }) {
  const [vacancyId, setVacancyId] = useState('')
  const [templateId, setTemplateId] = useState('')
  const [draftId, setDraftId] = useState('')
  const [sourceId, setSourceId] = useState('')
  const [scheduleTime, setScheduleTime] = useState('')
  const [schedulePast, setSchedulePast] = useState(false)
  const [reviewed, setReviewed] = useState(null)
  const [live, setLive] = useState(false)
  const state = useOperation(refresh)
  const draft = drafts.find(item => String(item.id) === draftId)
  const selectedVacancy = vacancies.some(item => item.current && String(item.id) === vacancyId)
  const source = policies.find(item => item.enabled && String(item.telegram_chat_id) === sourceId)
  const revision = source ? `${sourceId}:${source.updated_at}` : null

  async function createDraft(event) {
    event.preventDefault()
    const created = await state.run(() => request('publication-drafts', jsonOptions('POST', {
      vacancy_id: Number(vacancyId), template_id: templateId ? Number(templateId) : null,
    })), 'Чернетку створено.')
    if (isFailedAction(created)) return created
    if (created) {
      setDraftId(String(created.id))
      setReviewed(null)
    }
  }

  async function plan(event) {
    event.preventDefault()
    if (Date.parse(scheduleTime) <= Date.now()) {
      setSchedulePast(true)
      return failedAction('Час публікації вже минув: виберіть майбутні дату й час.')
    }
    const created = await state.run(() => request('publication-plans', jsonOptions('POST', {
      draft_id: Number(draftId), chat_id: Number(sourceId), scheduled_at: new Date(scheduleTime).toISOString(),
      rules_reviewed_at: source.updated_at, dry_run: !live,
    })), 'Публікацію заплановано.')
    if (isFailedAction(created)) return created
    if (created) {
      setReviewed(null)
      setLive(false)
    }
  }

  return <Section title="Чернетки оголошень">
    <ActionForm className="flex flex-wrap items-end gap-3 text-sm text-gray-300" onSubmit={createDraft}>
      <label className="grid gap-1">Перевірена вакансія
        <select className={vacancyFormInput} value={vacancyId} disabled={state.busy} required
          onChange={event => setVacancyId(event.target.value)}>
          <option value="">Виберіть вакансію</option>
          {vacancies.filter(item => item.current).map(item => <option value={item.id} key={item.id}>{item.title}</option>)}
        </select>
      </label>
      <label className="grid gap-1">Спосіб створення
        <select className={vacancyFormInput} value={templateId} disabled={state.busy} onChange={event => setTemplateId(event.target.value)}>
          <option value="">Gemini</option>
          {templates.map(item => <option value={item.id} key={item.id}>{item.name}</option>)}
        </select>
      </label>
      <ActionButton type="submit" className={primary} disabled={state.busy || !selectedVacancy} disabledReason={why([[state.busy, 'Зачекайте: виконується попередня операція з вакансіями.'], [!selectedVacancy, 'Виберіть перевірену актуальну вакансію.']])}>Створити чернетку</ActionButton>
    </ActionForm>
    <label className="grid max-w-lg gap-1 text-sm text-gray-300">Чернетка для публікації
      <select className={vacancyFormInput} value={draftId} disabled={state.busy} onChange={event => {
        setDraftId(event.target.value)
        setReviewed(null)
      }}>
        <option value="">Виберіть чернетку</option>
        {drafts.map(item => <option key={item.id} value={item.id}>
          {item.text.split('\n')[0]} · {item.current ? 'Актуальна' : 'Застаріла'}
        </option>)}
      </select>
    </label>
    {draft && <pre className="whitespace-pre-wrap rounded-lg bg-black/20 p-3 text-sm">{draft.text}</pre>}
    {draft?.current && <ActionForm onSubmit={plan} className="grid gap-3 text-sm text-gray-300 sm:grid-cols-2">
      <label className="grid gap-1">Погоджене джерело
        <select className={vacancyFormInput} value={sourceId} required disabled={state.busy} onChange={event => {
          setSourceId(event.target.value)
          setReviewed(null)
        }}>
          <option value="">Виберіть джерело</option>
          {policies.filter(item => item.enabled).map(item => <option key={item.telegram_chat_id} value={item.telegram_chat_id}>{item.title}</option>)}
        </select>
      </label>
      <label className="grid gap-1">Локальні дата й час публікації
        <input type="datetime-local" className={vacancyFormInput} value={scheduleTime} disabled={state.busy} required
          aria-invalid={schedulePast || undefined}
          onChange={event => {
            setScheduleTime(event.target.value)
            setSchedulePast(Date.parse(event.target.value) <= Date.now())
          }} />
      </label>
      {source && <div className="space-y-2 sm:col-span-2">
        <p className="whitespace-pre-wrap rounded-lg border border-white/10 p-3">{source.rules}</p>
        <label className="flex items-center gap-2">
          <input type="checkbox" checked={reviewed === revision} disabled={state.busy} className="accent-[#a3ff12]"
            onChange={event => setReviewed(event.target.checked ? revision : null)} />
          Підтверджую правила джерела й текст оголошення
        </label>
        <label className="flex items-center gap-2">
          <input type="checkbox" checked={live} disabled={state.busy} className="accent-[#a3ff12]" onChange={event => {
            setLive(event.target.checked)
            setReviewed(null)
          }} />
          Дозволити фактичну публікацію
        </label>
      </div>}
      {schedulePast && <span className="ui-field-error sm:col-span-2" role="alert">
        Час публікації вже минув: виберіть майбутні дату й час.</span>}
      <ActionButton type="submit" className={primary}
        disabled={state.busy || !source || reviewed !== revision || !scheduleTime || schedulePast}
        disabledReason={why([[state.busy, 'Зачекайте: виконується попередня операція з вакансіями.'],
          [!source, 'Виберіть погоджене джерело з дозволом на публікації.'], [!scheduleTime, 'Вкажіть дату й час публікації.'],
          [schedulePast, 'Час публікації вже минув.'],
          [reviewed !== revision, 'Підтвердіть правила джерела й текст оголошення.']])}>
        {live ? 'Запланувати публікацію' : 'Запланувати симуляцію'}
      </ActionButton>
    </ActionForm>}
    <OperationFeedback state={state} />
  </Section>
}
