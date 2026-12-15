import ActionButton from './ActionButton'
import { useState } from 'react'
import { Download, RotateCcw, Upload } from 'lucide-react'
import { button, input, root, route, json, useData, errors, dateLabel, preparationStates, membershipStates,
  materialFormats, materialLanguages, groupLanguages } from './mailingData'
import { Field, Feedback, PanePages } from './MailingControls'
import { MembershipList, PreparationMetrics } from './MailingPreparation'
import { MaterialImage } from './MailingLibrary'
import { AccountStatusBadge } from './AccountStatusBadge'
import { useAccountDirectory } from './accountStatus'

const size = 25
const publicationStates = {
  published: 'Опубліковано й підтверджено', sent: 'Опубліковано, очікує перевірки', unverifiable: 'Не вдалося перевірити',
  moderation: 'Очікує модерації', absent: 'Не знайдено, потребує підтвердження', deleted: 'Видалено (підтверджено)', forbidden: 'Публікації заборонені', failed: 'Помилка',
  review: 'Невідомий результат', planned: 'Заплановано', processing: 'В обробці', expired: 'Прострочено', not_sent: 'Не надсилалося (пропущено без спроби)',
  cancelled: 'Скасовано', simulated: 'Симуляція', reserve: 'Резерв (не розподілено)',
}
const groupCategories = {
  verified: 'Перевірені', rejected: 'Відхилені', moderation: 'На модерації', unchecked: 'Не перевірені',
  manual_review: 'Потребують ручної перевірки', blacklist: 'Чорний список',
}
const accountStates = { active: 'Активний', restricted: 'Обмежений', disabled: 'Вимкнений' }
const exportKinds = [
  ['successful', 'Успішні групи'], ['rejected', 'Відхилені групи'], ['unchecked', 'Неперевірені групи'],
  ['blacklist', 'Чорний список'], ['all', 'Уся статистика'],
]
const reason = value => value ? errors[value] ?? value : '—'

function Metric({ label, value, tone }) {
  return <div className={tone ? `mailing-metric-${tone}` : undefined}><dt>{label}</dt><dd>{value ?? '—'}</dd></div>
}

function Summary({ data }) {
  if (!data) return null
  const states = data.states
  return <dl className="mailing-metrics mailing-stats-metrics">
    <Metric label="Усього груп" value={data.groups} />
    <Metric label="Успішно опубліковано" value={data.successful} tone="ok" />
    <Metric label="Невдалі публікації" value={data.failed} tone="bad" />
    <Metric label="Видалені повідомлення" value={states.deleted} tone="bad" />
    <Metric label="Не знайдено, без підтвердження" value={states.absent} tone="warn" />
    <Metric label="Очікують модерації" value={states.moderation} tone="warn" />
    <Metric label="Публікації заборонені" value={states.forbidden} tone="bad" />
    <Metric label="Не перевірені групи" value={data.unchecked_groups} />
    <Metric label="Акаунти: активні / обмежені" value={`${data.accounts.active} / ${data.accounts.restricted}`} />
    <Metric label="Відсоток успішних" value={data.success_rate == null ? '—' : `${data.success_rate}%`} tone="ok" />
    <Metric label="Резерв нерозподілених" value={states.reserve} />
    <Metric label="У черзі" value={states.planned + states.processing} />
    <Metric label="Невідомий результат" value={states.review} tone="warn" />
  </dl>
}

function Accounts({ result, request, perform, busy }) {
  function confirm(item) {
    if (!window.confirm(`Підтвердити, що Telegram зняв обмеження з акаунта «${item.name}»? Перевірте це, наприклад, через @SpamBot. Після підтвердження акаунт знову отримуватиме завдання.`)) return
    return perform(async () => {
      await request(`${root}/stats/accounts/${item.account_id}/confirm-recovery`, json('POST', { confirm: true }))
      return 'Зняття обмеження підтверджено.'
    })
  }
  return <details className="mailing-subpanel">
    <summary>Стан акаунтів {result.data ? `· активні ${result.data.filter(item => item.state === 'active').length} з ${result.data.length}` : ''}</summary>
    <Feedback result={result} />
    <div className="overflow-x-auto">
      <table className="mailing-stats-table">
        <thead><tr>{['Акаунт', 'Антиспам-статус', 'Стан', 'Причина', 'До', 'Опубліковано сьогодні', 'Закріплено груп', 'Вступ до груп', 'Дії'].map(label => <th key={label}>{label}</th>)}</tr></thead>
        <tbody>{result.data?.map(item => <tr key={item.account_id}>
          <td>{item.name}</td>
          <td><AccountStatusBadge status={item.account_status} /></td>
          <td className={item.state === 'active' ? 'mailing-ok' : 'mailing-bad'}>{accountStates[item.state] ?? item.state}</td>
          <td>{reason(item.reason)}</td><td>{item.needs_confirmation ? 'До підтвердження оператора' : dateLabel(item.until)}</td>
          <td>{item.published_today}</td><td>{item.assigned_groups}</td>
          <td className={item.join_reason ? 'mailing-bad' : undefined}>{item.join_reason ? `${reason(item.join_reason)} до ${dateLabel(item.join_until)}` : 'Без обмежень'}</td>
          <td>{item.needs_confirmation && <ActionButton type="button" className={button + ' mailing-icon-button'} disabled={busy}
            onClick={() => confirm(item)}>Підтвердити зняття обмеження</ActionButton>}</td>
        </tr>)}</tbody>
      </table>
    </div>
    <p className="mailing-state">Обмежений акаунт не публікує й не вступає до груп до завершення обмеження. Після SpamBlock чи бану роботу відновлює лише підтвердження оператора. Групи не передаються іншим акаунтам. Статус @SpamBot перевіряється й вноситься в розділі «Акаунти» → «Статус».</p>
  </details>
}

function Exports({ href, selected, format, setFormat }) {
  return <div className="mailing-stats-exports">
    <Field label="Формат"><select className={input} value={format} onChange={e => setFormat(e.target.value)}>
      <option value="txt">TXT</option><option value="csv">CSV</option><option value="xlsx">XLSX</option>
    </select></Field>
    {exportKinds.map(([kind, label]) => <a key={kind} className={button} href={href(kind)}>
      <Download aria-hidden="true" className="mailing-inline-icon" />{label}</a>)}
    <a className={button} aria-disabled={!selected.length} href={selected.length ? href('selected') : undefined}
      onClick={event => { if (!selected.length) event.preventDefault() }}>
      <Download aria-hidden="true" className="mailing-inline-icon" />Вибрані групи ({selected.length})</a>
  </div>
}

function Selector({ checked, onChange, label }) {
  return <input type="checkbox" aria-label={label} checked={checked} onChange={e => onChange(e.target.checked)} />
}

const checkable = ['published', 'sent', 'unverifiable', 'moderation', 'absent']

function Publications({ apiUrl, result, selected, toggle, filters, setSort, request, perform, busy }) {
  function verify(row) {
    if (!window.confirm('Перевірити в Telegram наявність цього повідомлення? Якщо його немає, видалення буде підтверджено.')) return
    return perform(async () => {
      const outcome = await request(`${root}/plans/${row.plan_id}/verify-deletion`, json('POST', { confirm: true }))
      return outcome.deleted_confirmed_at ? 'Видалення підтверджено.' : 'Повідомлення доступне в групі.'
    })
  }
  const rows = result.data?.rows ?? []
  const header = (label, key) => key ? <ActionButton type="button" className="mailing-sort" onClick={() => setSort(key)}
    aria-label={`Сортувати: ${label}`}>{label}{filters.sort === key ? (filters.order === 'desc' ? ' ↓' : ' ↑') : ''}</ActionButton> : label
  return <div className="overflow-x-auto">
    <table className="mailing-stats-table">
      <thead><tr>
        <th><Selector label="Вибрати всі групи сторінки" checked={rows.length > 0 && rows.every(row => selected.includes(row.chat_id))}
          onChange={value => toggle(rows.map(row => row.chat_id), value)} /></th>
        <th>{header('Група', 'title')}</th><th>{header('Кампанія', 'campaign')}</th><th>{header('Акаунт', 'account')}</th>
        <th>{header('Дата й час', 'date')}</th><th>{header('Статус', 'state')}</th><th>Причина</th><th>ID повідомлення</th>
        <th>{header('Категорія', 'category')}</th><th>Мова групи</th><th>Мова публікації</th>
        <th>Матеріал</th><th>Перегляди / реакції / відповіді</th>
      </tr></thead>
      <tbody>{rows.map(row => <tr key={row.plan_id ?? `${row.run_id}:${row.chat_id}`}>
        <td><Selector label={`Вибрати ${row.title ?? row.chat_id}`} checked={selected.includes(row.chat_id)} onChange={value => toggle([row.chat_id], value)} /></td>
        <td><strong>{row.title ?? row.chat_id}</strong>
          {row.link ? <a className="mailing-link" href={row.link} target="_blank" rel="noreferrer">{row.link}</a>
            : <small className="block text-gray-400">{row.chat_id}</small>}</td>
        <td>{row.campaign}<small className="block text-gray-400">запуск #{row.run_id}</small></td>
        <td>{row.account ?? '—'}</td>
        <td className="whitespace-nowrap">{dateLabel(row.published_at ?? row.started_at ?? row.scheduled_at)}
          {row.checked_at && <small className="block text-gray-400">Перевірено {dateLabel(row.checked_at)}</small>}</td>
        <td className={`mailing-state-${row.state}`}>{publicationStates[row.state] ?? row.state}</td>
        <td>{reason(row.reason)}</td>
        <td>{row.message_link ? <a className="mailing-link" href={row.message_link} target="_blank" rel="noreferrer">
          {row.telegram_message_id}</a> : row.telegram_message_id ?? '—'}
          {checkable.includes(row.state) && !row.dry_run && row.telegram_message_id &&
            <ActionButton type="button" className={button + ' mailing-icon-button'} disabled={busy} onClick={() => verify(row)}>
              Підтвердити видалення</ActionButton>}</td>
        <td>{groupCategories[row.category] ?? '—'}</td>
        <td>{groupLanguages[row.group_language] ?? '—'}</td>
        <td>{materialLanguages[row.material_language] ?? '—'}</td>
        <td>{row.material_id ? <>
          <MaterialImage apiUrl={apiUrl} id={row.media_id} alt="Зображення матеріалу" />
          <small>{row.material_id}</small><div>{materialFormats[row.material_format]}</div>
        </> : '—'}</td>
        <td>{[row.views, row.reactions, row.replies].map(value => value ?? 'Недоступно').join(' / ')}</td>
      </tr>)}</tbody>
    </table>
    {result.data && !rows.length && <p className="py-3 text-sm text-gray-400">Публікацій за цими умовами немає.</p>}
  </div>
}

const materialMetrics = {
  planned: 'Заплановано', successful: 'Успішні', failed: 'Невдалі', deleted: 'Видалення',
  views: 'Перегляди', reactions: 'Реакції', replies: 'Відповіді', clicks: 'Переходи', leads: 'Ліди',
}

function LanguageSelect({ label, value, onChange, languages }) {
  return <Field label={label}><select className={input} value={value}
    onChange={event => onChange(event.target.value)}>
    <option value="">Усі мови</option>
    {Object.entries(languages).map(([id, name]) => <option key={id} value={id}>{name}</option>)}
  </select></Field>
}

function LanguageReport({ request, revision, scope }) {
  const result = useData(request, route(root + '/stats/languages', scope), revision)
  const data = result.data
  return <details className="mailing-subpanel">
    <summary>Статистика за мовами</summary>
    <Feedback result={result} />
    {data && <>
      <dl className="mailing-metrics">
        {Object.entries(groupLanguages).map(([id, title]) =>
          <div key={id}><dt>Погоджені групи · {title}</dt><dd>{data.catalog_groups[id] ?? 0}</dd></div>)}
      </dl>
      <div className="overflow-x-auto"><table className="mailing-stats-table">
        <thead><tr>{['Мова групи', 'Мова публікації', 'Групи', 'Успішні', 'Невдалі', 'Перегляди', 'Реакції',
          'Відповіді', 'Ліди'].map(title => <th key={title}>{title}</th>)}</tr></thead>
        <tbody>{data.publications.map(row => <tr key={`${row.group_language}:${row.material_language}`}>
          <td>{groupLanguages[row.group_language]}</td><td>{materialLanguages[row.material_language]}</td>
          {['groups', 'successful', 'failed', 'views', 'reactions', 'replies', 'leads'].map(metric =>
            <td key={metric}>{row[metric] ?? 'Недоступно'}</td>)}
        </tr>)}</tbody>
      </table></div>
    </>}
  </details>
}

function MaterialPerformance({ apiUrl, request, revision, campaigns }) {
  const [sort, setSort] = useState('successful')
  const [profile, setProfile] = useState('')
  const [page, setPage] = useState(0)
  const [language, setLanguage] = useState('')
  const [groupLanguage, setGroupLanguage] = useState('')
  const result = useData(request, route(`${root}/stats/materials`,
    { sort, profile_id: profile, publication_language: language, group_language: groupLanguage,
      limit: size, offset: page * size }), revision)
  return <>
    <div className="mailing-stats-filters">
      <Field label="Кампанія"><select className={input} value={profile}
        onChange={event => { setProfile(event.target.value); setPage(0) }}>
        <option value="">Усі кампанії</option>
        {campaigns?.map(item => <option key={item.id} value={item.id}>{item.name}</option>)}
      </select></Field>
      <LanguageSelect label="Мова опублікованого матеріалу" value={language} languages={materialLanguages}
        onChange={value => { setLanguage(value); setPage(0) }} />
      <LanguageSelect label="Мова групи" value={groupLanguage} languages={groupLanguages}
        onChange={value => { setGroupLanguage(value); setPage(0) }} />
      <Field label="Сортувати за"><select className={input} value={sort}
        onChange={event => { setSort(event.target.value); setPage(0) }}>
        {Object.entries(materialMetrics).slice(0, 7).map(([key, title]) => <option key={key} value={key}>{title}</option>)}
      </select></Field>
    </div>
    <Feedback result={result} />
    <div className="overflow-x-auto"><table className="mailing-stats-table">
      <thead><tr><th>Матеріал</th><th>Групи</th><th>Акаунти</th>
        {Object.values(materialMetrics).map(title => <th key={title}>{title}</th>)}</tr></thead>
      <tbody>{result.data?.map(item => <tr key={item.material_id}>
        <td><strong>{item.name}</strong><small className="block">{item.material_id}</small>
          <small className="block">{(item.published_languages?.length ? item.published_languages : [item.material_language])
            .map(id => materialLanguages[id]).join(', ')}</small>
          <MaterialImage apiUrl={apiUrl} id={item.media_id} alt={item.name} />
          <div className="max-w-72 whitespace-pre-wrap break-words">{item.body}</div></td>
        <td>{item.groups.join(', ') || '—'}</td><td>{item.accounts.join(', ') || '—'}</td>
        {Object.keys(materialMetrics).map(metric => <td key={metric}>{item[metric] ?? 'Недоступно'}</td>)}
      </tr>)}</tbody>
    </table></div>
    {result.data?.length === 0 && <p className="py-3 text-sm text-gray-400">Історія використання матеріалів порожня.</p>}
    <PanePages page={page} size={size} length={result.data?.length ?? 0} onPage={setPage} />
  </>
}

function Preparation({ apiUrl, request, revision, accounts, profiles, format }) {
  const [filters, setFilters] = useState({ q: '', status: '', membership: '', account_id: '', profile_id: '' })
  const [page, setPage] = useState(0)
  const result = useData(request, route(root + '/stats/preparation', { ...filters, limit: size, offset: page * size }), revision, 10000)
  const data = result.data
  const rows = data?.rows ?? []
  function filter(name, value) { setFilters(current => ({ ...current, [name]: value })); setPage(0) }
  const href = kind => `${apiUrl}/api/${route(root + '/stats/preparation/export', { ...filters, kind, format })}`
  return <div className="space-y-2">
    <PreparationMetrics summary={data?.summary} />
    {data?.restrictions?.length > 0 && <details className="mailing-subpanel" open>
      <summary>Обмеження акаунтів ({data.restrictions.length})</summary>
      <ul className="text-sm">{data.restrictions.map(item => <li key={item.account_id} className="mailing-bad">{item.name}:
        {item.reason ? ` ${reason(item.reason)} ${item.needs_confirmation ? '(до підтвердження оператора)' : `до ${dateLabel(item.until)}`}` : ''}
        {item.join_reason ? ` · вступ обмежено: ${reason(item.join_reason)} до ${dateLabel(item.join_until)}` : ''}</li>)}</ul>
    </details>}
    {data && Object.keys(data.summary.reasons).length > 0 && <details className="mailing-subpanel">
      <summary>Причини недоступності груп</summary>
      <ul className="text-sm">{Object.entries(data.summary.reasons).map(([key, count]) => <li key={key}>{reason(key)} — {count}</li>)}</ul>
    </details>}
    <div className="mailing-stats-filters">
      <Field label="Пошук групи"><input className={input} value={filters.q} maxLength={120} placeholder="Назва, @username або ID"
        onChange={e => filter('q', e.target.value)} /></Field>
      <Field label="Статус підготовки"><select className={input} value={filters.status} onChange={e => filter('status', e.target.value)}>
        <option value="">Усі статуси</option>
        {Object.entries(preparationStates).map(([key, label]) => <option key={key} value={key}>{label}</option>)}
      </select></Field>
      <Field label="Членство акаунта"><select className={input} value={filters.membership} onChange={e => filter('membership', e.target.value)}>
        <option value="">Будь-яке</option>
        {Object.entries(membershipStates).map(([key, label]) => <option key={key} value={key}>{label}</option>)}
      </select></Field>
      <Field label="Акаунт"><select className={input} value={filters.account_id} onChange={e => filter('account_id', e.target.value)}>
        <option value="">Усі акаунти</option>
        {accounts?.map(item => <option key={item.account_id} value={item.account_id}>{item.name}</option>)}
      </select></Field>
      <Field label="Кампанія"><select className={input} value={filters.profile_id} onChange={e => filter('profile_id', e.target.value)}>
        <option value="">Усі кампанії</option>
        {profiles?.map(item => <option key={item.id} value={item.id}>{item.name}</option>)}
      </select></Field>
    </div>
    <Feedback result={result} />
    <div className="overflow-x-auto">
      <table className="mailing-stats-table">
        <thead><tr>{['Група', 'Статус підготовки', 'Членство акаунтів', 'Кампанії'].map(label => <th key={label}>{label}</th>)}</tr></thead>
        <tbody>{rows.map(group => <tr key={group.chat_id}>
          <td><strong>{group.title ?? group.chat_id}</strong>
            {group.link ? <a className="mailing-link" href={group.link} target="_blank" rel="noreferrer">{group.link}</a>
              : <small className="block text-gray-400">{group.chat_id}</small>}</td>
          <td className={`mailing-prep-${group.status}`}>{preparationStates[group.status] ?? group.status}
            {group.reason && <small className="block text-gray-400">{reason(group.reason)}</small>}</td>
          <td><MembershipList group={group} /></td>
          <td>{group.campaigns.join(', ')}</td>
        </tr>)}</tbody>
      </table>
      {data && !rows.length && <p className="py-3 text-sm text-gray-400">Груп за цими умовами немає.</p>}
    </div>
    <PanePages page={page} size={size} length={rows.length} onPage={setPage} />
    {data && <p className="mailing-state">Знайдено {data.total}</p>}
    <div className="mailing-stats-exports">
      <a className={button} href={href('memberships')}><Download aria-hidden="true" className="mailing-inline-icon" />Членство за фільтрами</a>
      <a className={button} href={href('groups')}><Download aria-hidden="true" className="mailing-inline-icon" />Групи за фільтрами</a>
    </div>
  </div>
}

function Groups({ request, revision, perform, busy, selected, toggle }) {
  const [q, setQ] = useState('')
  const [category, setCategory] = useState('')
  const [order, setOrder] = useState({ sort: 'title', order: 'asc' })
  const [page, setPage] = useState(0)
  const result = useData(request, route(root + '/stats/groups', { q, category, ...order, limit: size, offset: page * size }), revision, 10000)
  const rows = result.data?.rows ?? []
  function change(row, value) {
    const message = value === 'blacklist' ? 'Додати групу до чорного списку? Погодження групи буде скасовано.'
      : row.category === 'blacklist' ? 'Прибрати групу з чорного списку? Погодження потрібно буде надати повторно.' : null
    if (message && !window.confirm(message)) return
    return perform(async () => {
      await request(`${root}/stats/groups/${row.chat_id}/category`, json('PUT', { category: value }))
      return 'Категорію групи змінено.'
    })
  }
  function reset(row) {
    return perform(async () => {
      await request(`${root}/stats/groups/${row.chat_id}/category`, { method: 'DELETE' })
      return 'Ручну категорію скинуто, діятиме автоматична оцінка.'
    })
  }
  return <div className="space-y-2">
    <div className="mailing-stats-filters">
      <Field label="Пошук групи"><input className={input} value={q} maxLength={120} placeholder="Назва, @username або ID"
        onChange={e => { setQ(e.target.value); setPage(0) }} /></Field>
      <Field label="Категорія"><select className={input} value={category} onChange={e => { setCategory(e.target.value); setPage(0) }}>
        <option value="">Усі категорії</option>
        {Object.entries(groupCategories).map(([key, label]) => <option key={key} value={key}>{label}</option>)}
      </select></Field>
      <Field label="Сортування"><select className={input} value={`${order.sort}:${order.order}`} onChange={e => {
        const [sort, direction] = e.target.value.split(':'); setOrder({ sort, order: direction })
      }}>
        <option value="title:asc">Назва А–Я</option><option value="title:desc">Назва Я–А</option>
        <option value="category:asc">Категорія</option><option value="date:desc">Остання зміна категорії</option>
      </select></Field>
    </div>
    <Feedback result={result} />
    <div className="overflow-x-auto">
      <table className="mailing-stats-table">
        <thead><tr>
          <th><Selector label="Вибрати всі групи сторінки" checked={rows.length > 0 && rows.every(row => selected.includes(row.chat_id))}
            onChange={value => toggle(rows.map(row => row.chat_id), value)} /></th>
          {['Група', 'Категорія', 'Причина', 'Остання публікація', 'Акаунт', 'Опубліковано / помилок', 'Дії'].map(label => <th key={label}>{label}</th>)}
        </tr></thead>
        <tbody>{rows.map(row => <tr key={row.chat_id}>
          <td><Selector label={`Вибрати ${row.title ?? row.chat_id}`} checked={selected.includes(row.chat_id)} onChange={value => toggle([row.chat_id], value)} /></td>
          <td><strong>{row.title ?? row.chat_id}</strong>
            {row.link ? <a className="mailing-link" href={row.link} target="_blank" rel="noreferrer">{row.link}</a>
              : <small className="block text-gray-400">{row.chat_id}</small>}</td>
          <td><select className={input} aria-label={`Категорія групи ${row.title ?? row.chat_id}`} value={row.category} disabled={busy}
            onChange={e => change(row, e.target.value)}>
            {Object.entries(groupCategories).map(([key, label]) => <option key={key} value={key}>{label}</option>)}
          </select>{row.manual && <small className="block text-gray-400">Встановлено вручну</small>}</td>
          <td>{reason(row.reason)}</td>
          <td className="whitespace-nowrap">{row.last_state ? publicationStates[row.last_state] : '—'}
            <small className="block text-gray-400">{dateLabel(row.last_published_at)}{row.telegram_message_id ? ` · ID ${row.telegram_message_id}` : ''}</small></td>
          <td>{row.account ?? '—'}</td>
          <td>{row.published} / {row.failed}</td>
          <td>{row.manual && <ActionButton type="button" className={button + ' mailing-icon-button'} disabled={busy} onClick={() => reset(row)}
            aria-label="Скинути ручну категорію"><RotateCcw aria-hidden="true" className="mailing-inline-icon" />Авто</ActionButton>}</td>
        </tr>)}</tbody>
      </table>
      {result.data && !rows.length && <p className="py-3 text-sm text-gray-400">Груп за цими умовами немає.</p>}
    </div>
    <PanePages page={page} size={size} length={rows.length} onPage={setPage} />
    {result.data && <p className="mailing-state">Знайдено {result.data.total}</p>}
  </div>
}

export default function MailingStatistics({ apiUrl, request, revision, perform, busy, onImport }) {
  const [view, setView] = useState('publications')
  const [filters, setFilters] = useState({ q: '', state: '', category: '', account_id: '', profile_id: '', chat_id: '',
    material_id: '', material_format: '', group_language: '', material_language: '',
    date_from: '', date_until: '', sort: 'date', order: 'desc' })
  const [page, setPage] = useState(0)
  const [selected, setSelected] = useState([])
  const [format, setFormat] = useState('csv')
  const iso = value => value ? new Date(value).toISOString() : ''
  const scope = { q: filters.q, category: filters.category, account_id: filters.account_id, profile_id: filters.profile_id,
    chat_id: /^-[1-9]\d*$/.test(filters.chat_id) ? filters.chat_id : '',
    material_id: filters.material_id.length === 32 ? filters.material_id : '',
    material_format: filters.material_format,
    group_language: filters.group_language, material_language: filters.material_language,
    date_from: iso(filters.date_from), date_until: iso(filters.date_until) }
  const summary = useData(request, route(root + '/stats/summary', scope), revision, 5000)
  const publications = useData(request, route(root + '/stats/publications', {
    ...scope, state: filters.state, sort: filters.sort, order: filters.order, limit: size, offset: page * size,
  }), revision, 5000)
  const directory = useAccountDirectory()
  const accounts = useData(request, root + '/stats/accounts', `${revision}:${directory.receivedAt ?? 0}`, 10000)
  const profiles = useData(request, root + '/profiles?limit=200', revision)
  function filter(name, value) { setFilters(current => ({ ...current, [name]: value })); setPage(0) }
  function setSort(key) {
    setFilters(current => ({ ...current, sort: key, order: current.sort === key && current.order === 'desc' ? 'asc' : 'desc' }))
  }
  function toggle(ids, value) {
    setSelected(current => value ? [...new Set([...current, ...ids])] : current.filter(id => !ids.includes(id)))
  }
  const href = kind => `${apiUrl}/api/${route(root + '/stats/export', {
    kind, format, ...(kind === 'all' || kind === 'successful' ? { ...scope, state: kind === 'all' ? filters.state : '' } : {}),
    ...(kind === 'selected' ? { chat_ids: selected } : {}),
  })}`
  function importVerified() {
    return perform(async () => {
      const result = await request(route(root + '/stats/groups/ids', { category: 'verified', limit: 100 }))
      if (!result.chat_ids.length) throw new Error('Перевірених груп поки немає.')
      onImport(result.chat_ids)
      return `До нової кампанії додано перевірених груп: ${result.chat_ids.length}${result.total > result.chat_ids.length ? ` із ${result.total} (ліміт кампанії 100)` : ''}. Збережіть профіль.`
    })
  }
  return <div className="mailing-stack">
    <section className="mailing-card">
      <header className="mailing-card-header"><h2 className="mailing-heading">Статистика розсилки</h2>
        <span className="mailing-state">Оновлюється автоматично{summary.data ? ` · ${dateLabel(summary.data.updated_at)}` : ''}</span></header>
      <div className="mailing-card-body">
        <Feedback result={summary} />
        <Summary data={summary.data} />
        <Accounts result={accounts} request={request} perform={perform} busy={busy} />
      </div>
    </section>
    <section className="mailing-card">
      <div className="mailing-card-body">
        <div className="mailing-segments" role="tablist" aria-label="Розділ статистики">
          {[['publications', 'Публікації'], ['materials', 'Ефективність матеріалів'], ['groups', 'Категорії груп'], ['preparation', 'Підготовка груп']].map(([key, label]) => <button key={key} type="button" role="tab"
            className={button} aria-selected={view === key} aria-pressed={view === key} onClick={() => setView(key)}>{label}</button>)}
        </div>
        {view === 'publications' ? <>
          <div className="mailing-stats-filters">
            <Field label="Пошук"><input className={input} value={filters.q} maxLength={120} placeholder="Група, акаунт або кампанія"
              onChange={e => filter('q', e.target.value)} /></Field>
            <Field label="Статус"><select className={input} value={filters.state} onChange={e => filter('state', e.target.value)}>
              <option value="">Усі статуси</option>
              {Object.entries(publicationStates).map(([key, label]) => <option key={key} value={key}>{label}</option>)}
            </select></Field>
            <Field label="Категорія групи"><select className={input} value={filters.category} onChange={e => filter('category', e.target.value)}>
              <option value="">Усі категорії</option>
              {Object.entries(groupCategories).map(([key, label]) => <option key={key} value={key}>{label}</option>)}
            </select></Field>
            <Field label="Акаунт"><select className={input} value={filters.account_id} onChange={e => filter('account_id', e.target.value)}>
              <option value="">Усі акаунти</option>
              {accounts.data?.map(item => <option key={item.account_id} value={item.account_id}>{item.name}</option>)}
            </select></Field>
            <Field label="Кампанія"><select className={input} value={filters.profile_id} onChange={e => filter('profile_id', e.target.value)}>
              <option value="">Усі кампанії</option>
              {profiles.data?.map(item => <option key={item.id} value={item.id}>{item.name}</option>)}
            </select></Field>
            <Field label="Від"><input className={input} type="datetime-local" value={filters.date_from} onChange={e => filter('date_from', e.target.value)} /></Field>
            <Field label="До"><input className={input} type="datetime-local" value={filters.date_until} onChange={e => filter('date_until', e.target.value)} /></Field>
            <Field label="ID матеріалу"><input className={input} maxLength={32} value={filters.material_id}
              onChange={e => filter('material_id', e.target.value.toLowerCase().replace(/[^0-9a-f]/g, ''))} /></Field>
            <Field label="Формат матеріалу"><select className={input} value={filters.material_format}
              onChange={e => filter('material_format', e.target.value)}>
              <option value="">Усі формати</option>
              {Object.entries(materialFormats).map(([id, title]) => <option key={id} value={id}>{title}</option>)}
            </select></Field>
            <Field label="ID групи"><input className={input} value={filters.chat_id}
              onChange={e => filter('chat_id', e.target.value)} /></Field>
            <LanguageSelect label="Мова групи" value={filters.group_language} languages={groupLanguages}
              onChange={value => filter('group_language', value)} />
            <LanguageSelect label="Мова публікації" value={filters.material_language} languages={materialLanguages}
              onChange={value => filter('material_language', value)} />
          </div>
          <LanguageReport request={request} revision={revision} scope={{ ...scope, state: filters.state }} />
          <Feedback result={publications} />
          <Publications apiUrl={apiUrl} result={publications} selected={selected} toggle={toggle} filters={filters} setSort={setSort}
            request={request} perform={perform} busy={busy} />
          <PanePages page={page} size={size} length={publications.data?.rows.length ?? 0} onPage={setPage} />
          {publications.data && <p className="mailing-state">Записів {publications.data.total}</p>}
        </> : view === 'materials' ? <MaterialPerformance apiUrl={apiUrl} request={request} revision={revision} campaigns={profiles.data} />
          : view === 'groups' ? <Groups request={request} revision={revision} perform={perform} busy={busy} selected={selected} toggle={toggle} />
          : <Preparation apiUrl={apiUrl} request={request} revision={revision} accounts={accounts.data} profiles={profiles.data} format={format} />}
      </div>
    </section>
    <section className="mailing-card">
      <header className="mailing-card-header"><h2 className="mailing-heading">Експорт та імпорт</h2>
        {selected.length > 0 && <ActionButton type="button" className="mailing-text-action" onClick={() => setSelected([])}>Зняти вибір ({selected.length})</ActionButton>}</header>
      <div className="mailing-card-body">
        <Exports href={href} selected={selected} format={format} setFormat={setFormat} />
        <ActionButton type="button" className={button + ' mailing-icon-button'} disabled={busy} onClick={importVerified}>
          <Upload aria-hidden="true" className="mailing-inline-icon" />Імпортувати перевірені групи в нову кампанію</ActionButton>
        <p className="mailing-state">Експорт успішних груп і всієї статистики враховує поточні фільтри. Нова кампанія приймає до 100 груп і стартує вимкненою, у тестовому режимі.</p>
      </div>
    </section>
  </div>
}
