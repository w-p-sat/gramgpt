import { useCallback, useState } from 'react'
import { uiError } from './uk'
import { button, primary, grid, input, root, route, json, useData, statuses, errors, dateLabel } from './mailingData'
import { CatalogPicker, Field, Check, Feedback, Hours, PanePages } from './MailingControls'
import { Media, Recruiters, Sources } from './MailingEditor'
import { Counts, History, RunJournal, TaskTable } from './MailingHistory'

const size = 20
const active = ['running', 'paused']
const defaultProfile = {
  name: '', account_ids: [], chat_ids: [], vacancy_id: '', template_id: '', media_id: null,
  scheduled_at: '', hours: null, grace_minutes: 30, enabled: false, dry_run: true,
}
const empty = []
const tabs = [['profiles', 'Профілі'], ['accounts', 'Telegram-акаунти'], ['sources', 'Групи та канали'],
  ['editor', 'Редактор'], ['calendar', 'Розклад'], ['control', 'Управління'], ['history', 'Історія та аналітика']]
const localTime = value => {
  if (!value) return ''
  const date = new Date(value)
  // datetime-local displays wall time in the browser's current timezone.
  return new Date(date.getTime() - date.getTimezoneOffset() * 60_000).toISOString().slice(0, 16)
}

function Profiles({ Section, request, revision, profile, onSelect, perform, dirty }) {
  const [search, setSearch] = useState('')
  const [state, setState] = useState('')
  const [page, setPage] = useState(0)
  const [copyName, setCopyName] = useState('')
  const list = useData(request, route(root + '/profiles', { q: search, state, offset: page * size, limit: size }), revision, 5000)
  function choose(row) {
    if (!dirty || window.confirm('Відкинути незбережені зміни кампанії?')) onSelect(row)
  }
  return <Section title="Профілі кампаній">
    <div className={grid}>
      <Field label="Пошук кампаній"><input className={input} value={search} maxLength={120} onChange={e => { setSearch(e.target.value); setPage(0) }} /></Field>
      <Field label="Стан кампанії"><select className={input} value={state} onChange={e => { setState(e.target.value); setPage(0) }}>
        <option value="">Усі</option><option value="enabled">Увімкнені</option><option value="disabled">Вимкнені</option>
        <option value="running">Виконуються</option><option value="paused">На паузі</option>
      </select></Field>
    </div>
    <Feedback result={list} />
    <div className="my-3 grid gap-2 sm:grid-cols-2">
      {list.data?.map(row => <button type="button" key={row.id} onClick={() => choose(row)}
        className={(profile?.id === row.id ? primary : button) + ' text-left'}>
        <strong className="block">{row.name}</strong>
        <small className="text-gray-300">{row.enabled ? 'Увімкнено' : 'Вимкнено'} · {row.dry_run ? 'Тестовий режим' : 'Реальний режим'}
          {row.run_status ? ` · ${statuses[row.run_status]}` : ''}</small>
      </button>)}
    </div>
    {!list.data?.length && <p className="text-sm text-gray-400">Кампаній за цими умовами немає.</p>}
    <PanePages page={page} size={size} length={list.data?.length ?? 0} onPage={setPage} />
    <div className="mt-3 flex flex-wrap items-end gap-2">
      <button type="button" className={primary} onClick={() => choose(null)}>Новий профіль</button>
      {profile && <>
        <Field label="Назва копії"><input className={input} value={copyName} maxLength={120} onChange={e => setCopyName(e.target.value)} /></Field>
        <button type="button" className={button} disabled={!copyName.trim()} onClick={() => {
          if (dirty && !window.confirm('Відкинути незбережені зміни й скопіювати збережений профіль?')) return
          perform(async () => {
            onSelect(await request(`${root}/profiles/${profile.id}/copy`, json('POST', { name: copyName.trim() })))
            setCopyName('')
            return 'Вимкнену тестову копію створено.'
          })
        }}>Копіювати профіль</button>
        <button type="button" className={button} onClick={() => {
          if (!window.confirm('Архівувати профіль зі збереженням історії?')) return
          perform(async () => {
            await request(`${root}/profiles/${profile.id}`, { method: 'DELETE' })
            onSelect(null)
            return 'Профіль архівовано.'
          })
        }}>Архівувати профіль</button>
      </>}
    </div>
  </Section>
}

function Templates({ request, perform, revision, selected, onSelect }) {
  const result = useData(request, selected ? `publication-templates/${selected}` : null, revision)
  const current = result.data
  return <div className="space-y-3">
    <CatalogPicker request={request} revision={revision} path="publication-templates" label="Текстовий шаблон"
      placeholder="Вибрати шаблон" value={selected} selected={current} onChange={id => onSelect(Number(id) || '')}
      describe={item => item.name} />
    <Feedback result={result} />
    {(!selected || current) && <TemplateForm key={`${current?.id}:${current?.updated_at}`} item={current} request={request} perform={perform} onSelect={onSelect} />}
  </div>
}

function TemplateForm({ item, request, perform, onSelect }) {
  const [name, setName] = useState(item?.name ?? '')
  const [body, setBody] = useState(item?.body ?? '')
  function save(method) {
    perform(async () => {
      const saved = await request(method === 'PUT' ? `publication-templates/${item.id}` : 'publication-templates', json(method, { name, body }))
      onSelect(saved.id)
      return 'Шаблон збережено.'
    })
  }
  return <form className="space-y-2" onSubmit={event => { event.preventDefault(); save(item ? 'PUT' : 'POST') }}>
    <Field label="Назва шаблону"><input className={input} required maxLength={120} value={name} onChange={e => setName(e.target.value)} /></Field>
    <Field label="Текст шаблону"><textarea className={input} required rows={5} maxLength={4000} value={body} onChange={e => setBody(e.target.value)} /></Field>
    <p className="text-xs text-gray-400">Поля вакансії для підстановки {'{title}, {country}, {city}, {salary}, {terms}, {description}, {source}, {valid_until}'}</p>
    <button className={button}>{item ? 'Оновити спільний шаблон' : 'Створити шаблон'}</button>
  </form>
}

function Preview({ value, accounts }) {
  if (!value) return null
  return <div className="space-y-3 rounded-xl border border-white/10 bg-black/20 p-3">
    <p className="font-semibold">{value.eligible ? 'Умови виконано' : 'Публікацію заблоковано'}</p>
    <p className="text-sm text-gray-400">{dateLabel(value.scheduled_at)}{value.media ? ' · З вкладенням' : ''}</p>
    <p className="whitespace-pre-wrap break-words text-sm text-gray-200">{value.text || 'Текст ще недоступний'}</p>
    <ul className="max-h-64 space-y-2 overflow-auto">
      {value.sources?.map(source => <li key={source.chat_id} className="border-t border-white/10 pt-2 text-sm">
        <strong>{source.title ?? source.chat_id}</strong>
        {source.rules && <p className="whitespace-pre-wrap text-gray-400">{source.rules}</p>}
        {source.errors.length ? <ul className="text-amber-300">{source.errors.map(error => <li key={error}>{errors[error] ?? 'Помилка перевірки джерела'}</li>)}</ul>
          : <p className="text-[#a3ff12]">Джерело доступне для публікації</p>}
        {source.eligible_account_ids.length > 0 && <p className="text-gray-400">Придатні рекрутери {source.eligible_account_ids.map(id => accounts.find(a => a.id === id)?.name ?? id).join(', ')}</p>}
      </li>)}
    </ul>
  </div>
}

function EditorPreview({ profile, chats, request, perform, dirty, accounts }) {
  const [chat, setChat] = useState('')
  const [result, setResult] = useState(null)
  return <div className="space-y-2">
    <Field label="Джерело попереднього перегляду"><select className={input} value={chat} onChange={e => { setChat(e.target.value); setResult(null) }}>
      <option value="">Вибрати групу</option>{profile?.chat_ids.map(id => <option key={id} value={id}>{chats.find(item => item.telegram_chat_id === id)?.title ?? id}</option>)}
    </select></Field>
    <button type="button" className={button} disabled={dirty || !profile || !chat} onClick={() => perform(async () => {
      setResult(await request(route(`${root}/profiles/${profile.id}/preview`, { chat_id: chat })))
    })}>Переглянути матеріал і правила</button>
    {!dirty && <Preview value={result} accounts={accounts} />}
  </div>
}

function Control({ Section, profile, dirty, request, revision, perform, chats, accounts, busy, coordinator }) {
  const [simulation, setSimulation] = useState(null)
  const [confirmed, setConfirmed] = useState(false)
  const [recruiters, setRecruiters] = useState(false)
  const history = useData(request, profile && route(root + '/runs', { profile_id: profile.id, limit: 10 }), revision, 3000)
  const current = history.data?.find(run => active.includes(run.status)) ?? history.data?.[0]
  const tasks = useData(request, current ? `${root}/runs/${current.id}/tasks?limit=100` : null, revision, 3000)
  const canRun = profile?.enabled && !dirty && !active.includes(current?.status) && !coordinator?.automation?.emergency_stopped
  const live = profile && !profile.dry_run
  function simulate() {
    setSimulation(null)
    setConfirmed(false)
    setRecruiters(false)
    perform(async () => {
      setSimulation(await request(`${root}/profiles/${profile.id}/simulate`, { method: 'POST' }))
      return 'Симуляцію завершено.'
    })
  }
  function start() {
    if (!window.confirm(live ? 'Підтвердити погоджену публікацію для вибраних груп?' : 'Запланувати тестовий запуск без надсилання?')) return
    perform(async () => {
      await request(`${root}/profiles/${profile.id}/start`, json('POST', live ? {
        confirm_publish: confirmed, confirm_recruiters: recruiters, approval_token: simulation.approval_token,
      } : {}))
      setSimulation(null)
      return 'Запуск додано до спільного календаря.'
    })
  }
  function control(command) {
    if (command === 'stop' && !window.confirm('Зупинити цей запуск і скасувати його заплановані завдання?')) return
    perform(async () => { await request(`${root}/runs/${current.id}/${command}`, { method: 'POST' }); return 'Стан запуску оновлено.' })
  }
  return <div className="space-y-4">
    <Section title="Симуляція та запуск">
      {!profile ? <p>Виберіть або збережіть профіль кампанії.</p> : <>
        <p className="text-sm text-gray-300">{profile.name} · {profile.enabled ? 'Увімкнено' : 'Вимкнено'} · {live ? 'Реальний режим' : 'Тестовий режим'}</p>
        <div className="flex flex-wrap gap-2">
          <button type="button" className={button} disabled={dirty || busy} onClick={simulate}>Симулювати кампанію</button>
          <button type="button" className={primary} disabled={busy || !canRun || !simulation?.eligible
            || (live && (!confirmed || !recruiters || !coordinator?.automation?.enabled || coordinator?.paused))} onClick={start}>
            {live ? 'Запланувати підтверджену публікацію' : 'Запланувати тестовий запуск'}
          </button>
        </div>
        {!dirty && <Preview value={simulation} accounts={accounts} />}
        {!dirty && live && simulation?.eligible && <div className="space-y-2">
          <Check label="Підтверджую цей матеріал, групи й час публікації" checked={confirmed} onChange={setConfirmed} />
          <Check label="Підтверджую, що вибрані акаунти належать справжнім рекрутерам" checked={recruiters} onChange={setRecruiters} />
        </div>}
      </>}
    </Section>
    <Section title="Виконання кампанії">
      <Feedback result={history} /><Feedback result={tasks} />
      {current ? <div className="space-y-3">
        <p>{statuses[current.status]} · запуск #{current.id} · оброблено {current.processed} із {current.total}</p>
        <progress aria-label="Прогрес кампанії" className="w-full accent-[#a3ff12]" value={current.processed} max={Math.max(current.total, 1)} />
        <Counts counts={current.counts} />
        {active.includes(current.status) && <div className="flex flex-wrap gap-2">
          {current.status === 'running' ? <button type="button" className={button} disabled={busy} onClick={() => control('pause')}>Пауза кампанії</button>
            : <button type="button" className={button} disabled={busy} onClick={() => control('resume')}>Відновити кампанію</button>}
          <button type="button" className={button} disabled={busy} onClick={() => control('stop')}>Зупинити кампанію</button>
        </div>}
        {tasks.data && <TaskTable rows={tasks.data} chats={chats} accounts={accounts} request={request} perform={perform} />}
        <RunJournal key={current.id} request={request} revision={revision} runId={current.id} />
      </div> : <p className="text-sm text-gray-400">Запусків кампанії ще немає.</p>}
    </Section>
  </div>
}

export default function ChatMailingsPage({ Section, SourceImportPanel, apiUrl }) {
  const [tab, setTab] = useState('profiles')
  const [profile, setProfile] = useState(null)
  const [form, setForm] = useState(defaultProfile)
  const [dirty, setDirty] = useState(false)
  const [revision, setRevision] = useState(0)
  const [result, setResult] = useState(null)
  const [busy, setBusy] = useState(false)
  const request = useCallback(async (path, options) => {
    const response = await fetch(`${apiUrl}/api/${path}`, options)
    const data = response.status === 204 ? null : await response.json().catch(() => null)
    if (!response.ok) {
      const detail = data?.detail
      const reasons = detail?.sources?.flatMap(source => source.errors.map(key => `${source.title ?? source.chat_id} — ${errors[key] ?? 'Помилка перевірки джерела'}`))
      throw new Error(uiError(detail, reasons?.join(' · ') || undefined))
    }
    return data
  }, [apiUrl])
  const accounts = useData(request, 'accounts', revision)
  const chats = useData(request, 'chats', revision)
  const policies = useData(request, 'publication-sources?limit=200', revision)
  const vacancy = useData(request, tab === 'editor' && form.vacancy_id ? `vacancies/${form.vacancy_id}` : null, revision)
  const media = useData(request, tab === 'sources' && form.media_id ? `${root}/media/${form.media_id}/metadata` : null, revision)
  const coordinator = useData(request, 'coordinator/status', revision, 3000)
  const recruiters = accounts.data?.filter(a => a.role === 'recruiting') ?? empty
  const catalog = chats.data?.filter(chat => ['group', 'supergroup', 'channel'].includes(chat.chat_type)) ?? empty
  function select(row) {
    setProfile(row)
    setForm(row ? { ...Object.fromEntries(Object.keys(defaultProfile).map(key => [key, row[key]])), scheduled_at: localTime(row.scheduled_at) } : defaultProfile)
    setDirty(false)
  }
  function edit(key, value) { setForm(current => ({ ...current, [key]: value })); setDirty(true) }
  async function perform(operation) {
    if (busy) return
    setBusy(true)
    setResult(null)
    try {
      const message = await operation()
      if (message) setResult({ message })
    } catch (error) {
      setResult({ error: uiError(error.message) })
    } finally {
      setBusy(false)
      setRevision(current => current + 1)
    }
  }
  async function save() {
    await perform(async () => {
      if (!form.name.trim() || !form.account_ids.length || !form.chat_ids.length || !form.vacancy_id || !form.template_id || !form.scheduled_at) {
        throw new Error('Вкажіть назву, рекрутерів, групи, вакансію, шаблон і час у відповідних вкладках.')
      }
      const payload = { ...form, scheduled_at: new Date(form.scheduled_at).toISOString(), grace_minutes: Number(form.grace_minutes) }
      select(await request(profile ? `${root}/profiles/${profile.id}` : root + '/profiles', json(profile ? 'PUT' : 'POST', payload)))
      return 'Профіль кампанії збережено.'
    })
  }
  function dispatch(path, message, confirm) {
    if (confirm && !window.confirm(confirm)) return
    perform(async () => { await request(`coordinator/${path}`, { method: 'POST' }); return message })
  }
  const status = coordinator.data
  const historyProps = { Section, apiUrl, request, revision, chats: catalog, accounts: recruiters, perform }
  return <div className="space-y-4">
    <Section title="Розсилки в чати" description="Кампанії погоджених публікацій перевірених вакансій">
      <div className="space-y-3">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <p className="text-sm text-gray-300">{profile ? profile.name : 'Новий профіль'}{dirty ? ' · Незбережені зміни' : ''}</p>
          <button type="button" className={primary} onClick={save} disabled={busy || !dirty}>Зберегти профіль</button>
        </div>
        <div className="flex flex-wrap gap-2" aria-label="Вкладки розсилок у чати">
          {tabs.map(([id, label]) => <button key={id} type="button" aria-pressed={tab === id}
            className={tab === id ? primary : button} onClick={() => setTab(id)}>{label}</button>)}
        </div>
        <Feedback result={result} />
      </div>
    </Section>
    <Section title="Спільний координатор">
      <Feedback result={coordinator} />
      {status && <>
        <p className="text-sm text-gray-300">{status.automation.emergency_stopped ? 'Діє аварійна зупинка'
          : status.paused ? (status.pause_reason === 'rate_limit' ? `Обмеження Telegram до ${dateLabel(status.paused_until)}` : 'Координатор на паузі')
            : status.running ? 'Координатор працює' : 'Координатор зупинено'} · {status.automation.enabled ? 'Автоматизація увімкнена' : 'Автоматизація вимкнена'}</p>
        <div className="mt-2 flex flex-wrap gap-2">
          <button type="button" className={button} disabled={busy || status.automation.emergency_stopped} onClick={() => dispatch('emergency-stop', 'Глобальну аварійну зупинку активовано.', 'Аварійно зупинити автоматизацію всього GramGPT?')}>Аварійна зупинка</button>
          {status.automation.emergency_stopped && <button type="button" className={button} disabled={busy} onClick={() => dispatch('reset-emergency', 'Аварійне блокування скинуто.', 'Скинути глобальне аварійне блокування?')}>Скинути аварійне блокування</button>}
          {!status.automation.emergency_stopped && !status.automation.enabled && <button type="button" className={button} disabled={busy} onClick={() => {
            if (!window.confirm('Увімкнути спільну автоматизацію GramGPT? Раніше погоджені завдання можуть відновитися після запуску координатора.')) return
            perform(async () => { await request('coordinator/automation', json('PUT', { enabled: true })); return 'Спільну автоматизацію увімкнено.' })
          }}>Увімкнути спільну автоматизацію</button>}
          {!status.running && status.automation.enabled && <button type="button" className={button} disabled={busy} onClick={() => dispatch('start', 'Координатор запущено.', 'Запустити спільний координатор GramGPT?')}>Запустити координатор</button>}
          {status.paused && <button type="button" className={button} disabled={busy} onClick={() => dispatch('resume', 'Координатор відновлено.')}>Відновити координатор</button>}
        </div>
      </>}
    </Section>
    {tab === 'profiles' && <>
      <Profiles Section={Section} request={request} revision={revision} profile={profile} onSelect={select} perform={perform} dirty={dirty} />
      <Section title="Налаштування профілю">
        <div className="space-y-3">
          <Field label="Назва кампанії"><input className={input} maxLength={120} value={form.name} onChange={e => edit('name', e.target.value)} /></Field>
          <Check label="Кампанію увімкнено" checked={form.enabled} onChange={value => edit('enabled', value)} />
          <Check label="Тестовий режим без надсилання" checked={form.dry_run} onChange={value => {
            if (value || window.confirm('Перевести профіль у режим реальних публікацій? Кожен запуск потребуватиме окремого погодження.')) edit('dry_run', value)
          }} />
        </div>
      </Section>
    </>}
    {tab === 'accounts' && <Section title="Пул рекрутерів"><Feedback result={accounts} /><Recruiters accounts={recruiters} selected={form.account_ids}
      setSelected={ids => edit('account_ids', ids)} request={request} perform={perform} onHoursSaved={() => setRevision(value => value + 1)} /></Section>}
    {tab === 'sources' && <Section title="Спільний каталог і правила"><Feedback result={chats} /><Feedback result={policies} /><Sources
      chats={catalog} policies={policies.data ?? empty} accountIds={form.account_ids} selected={form.chat_ids}
      setSelected={ids => edit('chat_ids', ids)} request={request} perform={perform} revision={revision} SourceImportPanel={SourceImportPanel}
      mediaKind={media.data?.kind} /></Section>}
    {tab === 'editor' && <Section title="Редактор публікацій">
      <Feedback result={vacancy} />
      <CatalogPicker request={request} revision={revision} path="vacancies" params={{ status: 'verified' }}
        label="Перевірена вакансія" placeholder="Вибрати вакансію" value={form.vacancy_id} selected={vacancy.data}
        onChange={id => edit('vacancy_id', Number(id) || '')} accept={item => item.current}
        describe={item => `${item.title} · ${item.country}${item.current ? '' : ' · втратила чинність'}`} />
      <Templates request={request} perform={perform} revision={revision} selected={form.template_id} onSelect={id => edit('template_id', id)} />
      <Media apiUrl={apiUrl} request={request} perform={perform} revision={revision} value={form.media_id} onChange={id => edit('media_id', id)} />
      <EditorPreview key={`${profile?.revision}:${revision}`} profile={profile} chats={catalog} request={request}
        perform={operation => operation().catch(error => setResult({ error: uiError(error.message) }))} dirty={dirty} accounts={recruiters} />
    </Section>}
    {tab === 'calendar' && <>
      <Section title="Час і робочі години">
        <div className={grid}>
          <Field label={`Погоджена дата й час (${Intl.DateTimeFormat().resolvedOptions().timeZone})`}><input className={input} type="datetime-local" value={form.scheduled_at} onChange={e => edit('scheduled_at', e.target.value)} /></Field>
          <Field label="Допустиме запізнення у хвилинах"><input className={input} type="number" min="1" max="120" value={form.grace_minutes} onChange={e => edit('grace_minutes', e.target.value)} /></Field>
        </div>
        <Hours title="Робочий графік кампанії" value={form.hours} onChange={value => edit('hours', value)} />
        <p className="text-sm text-gray-400">Частоту налаштовують у правилах групи. Конфлікти робочих годин, квоти й мінімального інтервалу показує симуляція.</p>
      </Section>
      <History {...historyProps} calendar />
    </>}
    {tab === 'control' && <Control key={profile?.revision} {...historyProps} profile={profile} dirty={dirty} busy={busy} coordinator={status} />}
    {tab === 'history' && <History {...historyProps} />}
  </div>
}
