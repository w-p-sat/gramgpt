import { why } from './uiState'
import ActionButton, { ActionForm } from './ActionButton'
import { useCallback, useRef, useState } from 'react'
import { button, primary, grid, input, root, route, json, useData, mediaNames, groupLanguages, dateLabel, errors } from './mailingData'
import { CatalogPicker, Field, Check, Feedback, Hours, PanePages } from './MailingControls'

const mediaRights = { photo: 'can_send_photos', video: 'can_send_videos', document: 'can_send_docs', sticker: 'can_send_stickers' }
const groupType = chat => ['group', 'supergroup'].includes(chat.chat_type)
const size = 16
const miB = bytes => (bytes / 2 ** 20).toLocaleString('uk', { maximumFractionDigits: 2 }) + ' МіБ'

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
    return perform(async () => {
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
  return <ActionForm onSubmit={save} className="space-y-3">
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
    <ActionButton className={primary}>Зберегти правила й погодження</ActionButton>
  </ActionForm>
}

function SourceLanguage({ chatId, request, revision, perform, busy }) {
  const path = `${root}/sources/${chatId}/language`
  const result = useData(request, path, revision)
  const data = result.data
  return <div className="space-y-2 border-t border-white/10 pt-2">
    <Feedback result={result} />
    {data && <>
      <p className="text-sm">Мова групи — {groupLanguages[data.language]}
        {data.analyzed_at && <> · Проаналізовано {dateLabel(data.analyzed_at)} · Розпізнано повідомлень {data.samples}</>}
      </p>
      <Field label="Мова групи вручну"><select className={input} value={data.manual ?? ''} disabled={busy}
        onChange={event => {
          const language = event.target.value || null
          return perform(async () => {
            await request(path, json('PUT', { language }))
            return 'Мову групи збережено.'
          })
        }}>
        <option value="">Використовувати результат аналізу</option>
        {Object.entries(groupLanguages).map(([id, label]) => <option key={id} value={id}>{label}</option>)}
      </select></Field>
      <ActionButton type="button" className={button} disabled={busy || !data.reading_allowed}
        onClick={() => perform(async () => {
          const result = await request(path + '/analyze', json('POST'))
          return `Мова групи — ${groupLanguages[result.language]}.`
        })}>Визначити мову за збереженими повідомленнями</ActionButton>
      {!data.reading_allowed && <p className="text-sm text-gray-400">Для аналізу потрібен дозвіл парсера на читання цієї групи.</p>}
    </>}
  </div>
}

const topicKinds = { job: 'вакансії', excluded: 'не за темою', other: 'інша тема' }

/** Гілка форумної групи для вакансій: система пропонує, оператор підтверджує. Звичайні групи панелі не мають. */
function SourceTopic({ chatId, request, revision, perform, busy }) {
  const path = `${root}/sources/${chatId}/topic`
  const result = useData(request, path, revision)
  const data = result.data
  if (!data?.forum) return null
  const save = topic_id => perform(async () => {
    await request(path, json('PUT', { topic_id }))
    return topic_id ? 'Гілку для вакансій підтверджено.' : 'Підтвердження гілки скасовано.'
  })
  const suggested = data.topics.find(topic => topic.id === data.suggested)
  return <div className="space-y-2 border-t border-white/10 pt-2" data-forum-topics={chatId}>
    <Feedback result={result} />
    <p className="text-sm">Форумна група · гілок {data.topics.length}{data.observed_at && <> · Перелік отримано {dateLabel(data.observed_at)}</>}</p>
    {data.reason && <p className="text-sm text-amber-300">{errors[data.reason] ?? data.reason}</p>}
    {suggested && data.confirmed !== suggested.id && <p className="text-sm text-gray-300">
      Пропозиція: «{suggested.title}» (ID {suggested.id}). Назва гілки не є дозволом на публікацію — звірте з правилами групи.</p>}
    <Field label="Гілка для вакансій"><select className={input} value={data.confirmed ?? ''} disabled={busy}
      onChange={event => save(event.target.value ? Number(event.target.value) : null)}>
      <option value="">Не підтверджено — група в резерві</option>
      {data.topics.filter(topic => !topic.hidden).map(topic => <option key={topic.id} value={topic.id}
        disabled={topic.closed || topic.kind === 'excluded'}>
        {topic.title} · ID {topic.id} · {topicKinds[topic.kind]}{topic.closed ? ' · закрита' : ''}</option>)}
    </select></Field>
  </div>
}

function SourceDetails({ chat, request, revision, perform, accountIds, mediaKind, busy }) {
  const result = useData(request, groupType(chat) ? `${root}/sources/${chat.telegram_chat_id}/approval` : null, revision)
  const policyResult = useData(request, groupType(chat) ? route('publication-sources', { chat_id: chat.telegram_chat_id }) : null, revision)
  const policy = policyResult.data?.[0]
  const members = chat.accounts.filter(a => accountIds.includes(a.account_id))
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
      {result.data?.current && <SourceLanguage chatId={chat.telegram_chat_id} request={request}
        revision={revision} perform={perform} busy={busy} />}
      {result.data?.current && <SourceTopic chatId={chat.telegram_chat_id} request={request}
        revision={revision} perform={perform} busy={busy} />}
    </>}
  </div>
}

const blockedNames = {
  source_excluded: 'у чорному списку', source_rejected: 'відхилені', ads_forbidden: 'правила забороняють рекламу',
  not_group: 'не групи', unknown_group: 'не знайдені в каталозі',
}

/** Одне підтвердження оператора для всіх вибраних груп кампанії замість окремої форми для кожної групи. */
export function BulkApproval({ selected, request, perform, revision, busy }) {
  const [confirmed, setConfirmed] = useState(false)
  const [photo, setPhoto] = useState(false)
  const params = new URLSearchParams(selected.map(id => ['chat_ids', id]))
  const state = useData(request, selected.length ? root + '/sources/approval-summary?' + params : null, revision)
  const data = state.data
  const blocked = Object.entries(data?.blocked ?? {})
  const reason = why([
    [!selected.length, 'Недоступно: спочатку виберіть групи кампанії.'],
    [busy, 'Недоступно: виконується інша операція, зачекайте.'],
    [!data, 'Зачекайте завантаження стану погоджень.'],
    [data && !data.pending, 'Усі доступні вибрані групи вже погоджено.'],
    [!confirmed, 'Позначте підтвердження, що правила вибраних груп дозволяють публікації вакансій.'],
  ])
  function approve() {
    return perform(async () => {
      const result = await request(root + '/sources/approvals', json('POST', {
        chat_ids: selected, confirm_rules_allow_vacancies: true, allow_photo: photo,
      }))
      setConfirmed(false)
      const skipped = Object.values(result.blocked).reduce((sum, count) => sum + count, 0)
      return `Погоджено груп — ${result.newly_approved}. Усього погоджено — ${result.approved} з ${result.total}.`
        + (skipped ? ` Не погоджено — ${skipped}: ці групи лишаються в резерві з причиною.` : '')
    })
  }
  return <section className="mailing-bulk-approval rounded-lg border border-white/10 p-3 grid gap-2" aria-label="Погодження вибраних груп">
    <h3 className="text-sm font-semibold text-gray-200">Погодження вибраних груп</h3>
    <p className="text-sm text-gray-300" role="status">{!selected.length ? 'Групи ще не вибрано.' : !data ? 'Завантаження стану погоджень…'
      : `Погоджено — ${data.approved} з ${data.total}. Очікують погодження — ${data.pending}.`
        + (blocked.length ? ` Не можна погодити: ${blocked.map(([key, count]) => `${blockedNames[key] ?? key} — ${count}`).join(', ')}.` : '')}</p>
    <p className="text-xs text-gray-400">Якщо ви вже вручну перевірили правила груп, погодьте їх однією дією. Ліміти й права акаунтів, інтервали, робочі години,
      а також FloodWait, SpamBlock і CAPTCHA перевіряються як і раніше. Групи з чорного списку, відхилені та з правилами, що забороняють рекламу, не погоджуються.</p>
    <Check label="Підтверджую, що правила вибраних груп дозволяють публікації вакансій" checked={confirmed} onChange={setConfirmed} />
    <Check label="Правила також дозволяють публікації з фото" checked={photo} onChange={setPhoto} />
    <div><ActionButton type="button" className={primary} disabled={Boolean(reason)} disabledReason={reason} onClick={approve}>
      Погодити вибрані групи{data?.pending ? ` (${data.pending})` : ''}</ActionButton></div>
    <Feedback result={state} />
    <BulkTopics selected={selected} request={request} perform={perform} revision={revision} busy={busy} />
  </section>
}

const topicStates = {
  source_not_approved: 'спершу погодьте групу', forum_topics_unknown: 'перелік гілок не отримано — оновіть статус груп',
  forum_topic_missing: 'немає гілки для вакансій', forum_topic_ambiguous: 'кілька можливих гілок — виберіть вручну',
  forum_topic_closed: 'гілку закрито адміністраторами',
}

/** Гілки форумних груп: однозначні пропозиції погоджених груп підтверджуються однією дією, решта — вручну. */
function BulkTopics({ selected, request, perform, revision, busy }) {
  const params = new URLSearchParams(selected.map(id => ['chat_ids', id]))
  const state = useData(request, selected.length ? root + '/sources/topic-summary?' + params : null, revision)
  const data = state.data
  if (!data?.forum) return null
  const ready = data.items.filter(item => item.state === 'ready')
  const manual = data.items.filter(item => topicStates[item.state])
  return <div className="grid gap-1 border-t border-white/10 pt-2" data-bulk-topics>
    <p className="text-sm text-gray-300" role="status">Форумних груп — {data.forum}. Гілку підтверджено — {data.confirmed}.
      Однозначна пропозиція — {data.ready}. Потребують рішення — {manual.length}.</p>
    {ready.length > 0 && <details className="text-xs text-gray-400"><summary>Запропоновані гілки ({ready.length})</summary>
      <ul className="mt-1 space-y-0.5">{ready.map(item => <li key={item.chat_id}>{item.title} › {item.topic_title} · ID {item.topic_id}</li>)}</ul></details>}
    {manual.length > 0 && <details className="text-xs text-gray-400"><summary>Потребують рішення ({manual.length})</summary>
      <ul className="mt-1 space-y-0.5">{manual.map(item => <li key={item.chat_id}>{item.title} — {topicStates[item.state]}</li>)}</ul></details>}
    {ready.length > 0 && <div><ActionButton type="button" className={button} disabled={busy}
      disabledReason={busy ? 'Недоступно: виконується інша операція, зачекайте.' : ''}
      onClick={() => perform(async () => {
        const result = await request(root + '/sources/topics', json('POST', { chat_ids: selected, confirm_suggested_topics: true }))
        return `Гілки підтверджено — ${result.newly_confirmed}. Потребують рішення — ${Object.values(result.manual).reduce((sum, count) => sum + count, 0)}.`
      })}>Підтвердити запропоновані гілки ({ready.length})</ActionButton></div>}
  </div>
}

export function Sources({ chats, accountIds, selected, setSelected, request, perform, revision, SourceImportPanel,
  mediaKind, vacancyId, busy, extraCount }) {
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
  const membershipRequest = useCallback((path, options) => request(path, {
    ...options, ...json('POST', { account_ids: accountIds, q: query, limit: size, offset: page * size }),
  }), [accountIds, page, query, request])
  const catalog = useData(scope === 'memberships' ? membershipRequest : request,
    historical || (scope === 'selected' && !selected.length) ? null : scope === 'memberships'
      ? root + '/sources/memberships' : route(root + '/sources/page', {
    scope: !scope || scope === 'selected' ? 'groups' : scope,
    q: query, limit: size, offset: page * size,
    chat_ids: scope === 'selected' ? selected : undefined,
  }), revision)
  const current = (historical ? history.data : catalog.data) ?? []
  const detail = useData(request, focus ? route(root + '/sources/page', { chat_ids: [focus] }) : null, revision)
  const details = detail.data?.[0]
  const capacity = 100 - extraCount
  function bulkSelect(mode) {
    return perform(async () => {
      const { chat_ids, overflow } = await request(root + '/sources/selection', json('POST', {
        mode, scope: scope || 'all', q: query, account_ids: accountIds, selected, extra_materials: extraCount,
      }))
      if (chat_ids.length) setSelected([...selected, ...chat_ids])
      return overflow
        ? `Вибрано груп — ${selected.length + chat_ids.length}. Понад ліміт — ${overflow}.`
        : chat_ids.length ? `Вибрано груп — ${selected.length + chat_ids.length}.` : 'Додаткових груп за цими умовами немає.'
    })
  }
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
        <ActionButton key={label} className={button} type="button" aria-pressed={scope === value}
          onClick={() => changeScope(value)}>{label}</ActionButton>)}
    </div>
    <SourceImportPanel chats={[...chats, ...current]} paginated compact importPath="/api/chat-mailings/sources/import" />
    <details className="mailing-subpanel" ref={groupPicker}>
    <summary>Вибір груп, пошук і правила</summary>
    <div className={grid}>
      <Field label="Пошук джерел"><input className={input} maxLength={120} value={query} onChange={e => { setQuery(e.target.value); setPage(0) }} /></Field>
      <Field label="Тип джерела"><select className={input} value={scope} onChange={e => changeScope(e.target.value)}>
        <option value="">Усі групи каталогу</option><option value="selected">Вибрані</option>
        <option value="memberships">Спільні чати вибраних акаунтів</option>
        <option value="delivered">Історія доставлених</option><option value="failed">Історія помилок і звірки</option>
      </select></Field>
    </div>
    <div className="flex flex-wrap gap-2" role="group" aria-label="Масовий вибір груп">
      <ActionButton type="button" className={button} disabled={busy || selected.length >= capacity}
        onClick={() => bulkSelect('all')}>Вибрати всі</ActionButton>
      <ActionButton type="button" className={button} disabled={busy || selected.length >= capacity} disabledReason={why([[busy, 'Недоступно: виконується інша операція, зачекайте.'], [selected.length >= capacity, 'Недоступно: досягнуто ліміту груп кампанії.']])}
        onClick={() => bulkSelect('filtered')}>Вибрати всі за фільтром</ActionButton>
      <ActionButton type="button" className={button} disabled={busy || selected.length >= capacity}
        onClick={() => bulkSelect('approved')}>Вибрати всі погоджені</ActionButton>
      <ActionButton type="button" className={button}
        disabled={busy || selected.length >= capacity || !current.some(chat => groupType(chat) && !selected.includes(chat.telegram_chat_id))}
        disabledReason={why([[busy, 'Недоступно: виконується інша операція, зачекайте.'], [selected.length >= capacity, 'Недоступно: досягнуто ліміту груп кампанії.'],
          [true, 'Недоступно: на цій сторінці немає невибраних груп.']])}
        onClick={() => {
          const page = current.filter(chat => groupType(chat)).map(chat => chat.telegram_chat_id).filter(id => !selected.includes(id))
          setSelected([...selected, ...page.slice(0, capacity - selected.length)])
        }}>Вибрати поточну сторінку</ActionButton>
      <ActionButton type="button" className={button} disabled={busy || !selected.length}
        onClick={() => {
          if (extraCount && !window.confirm(`Зняти вибір з усіх груп? Додаткові публікації, прив’язані до цих груп, буде також прибрано з чернетки.`)) return
          setSelected([])
        }}>Зняти весь вибір</ActionButton>
    </div>
    <p className="text-sm text-gray-300" aria-live="polite">Вибрано груп {selected.length} / {capacity}</p>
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
          <Check label={chat.title} disabled={busy || !groupType(chat) || (!checked && selected.length >= capacity)} checked={checked}
            onChange={yes => setSelected(yes ? [...selected, id] : selected.filter(item => item !== id))} />
          <ActionButton className={button} type="button" aria-label={`Права та правила ${chat.title}`} onClick={() => setFocus(id)}>Права й правила</ActionButton>
        </div>
      })}
    </div>
    {!current.length && (!historical || history.data) && <p className="text-sm text-gray-400">Джерел на цій сторінці немає.</p>}
    <PanePages page={page} size={size} length={current.length} onPage={setPage} />
    {details && <SourceDetails key={focus} chat={details} request={request} revision={revision} perform={perform}
      accountIds={accountIds} mediaKind={mediaKind} busy={busy} />}
    </details>
  </div>
}

export function Media({ apiUrl, request, perform, revision, value, onChange }) {
  const metadata = useData(request, value ? `${root}/media/${value}/metadata` : null, revision)
  const storage = useData(request, root + '/storage', revision)
  const selected = metadata.data
  const [file, setFile] = useState(null)
  function upload() {
    return perform(async () => {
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
      <ActionButton type="button" className={button} disabled={!file} disabledReason={why([[!file, 'Недоступно: спочатку виберіть файл.']])} onClick={upload}>Завантажити вкладення</ActionButton>
    </div>
    {file && <p className="text-sm text-gray-400">{file.name} · {file.size.toLocaleString('uk')} байт</p>}
    {storage.data && <p className="text-sm text-gray-400">Сховище {miB(storage.data.used_bytes)} із {miB(storage.data.max_bytes)}</p>}
  </div>
}
