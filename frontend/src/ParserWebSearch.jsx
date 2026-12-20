import ActionButton, { ActionForm } from './ActionButton'
import { failedAction } from './buttonActions'
import { Fragment, useState } from 'react'
import { dateLabel, json, route, useData } from './mailingData'
import { why } from './uiState'
import { FieldError, SaveState } from './StatusBadge'
import { useAutosave, useUnsavedWarning } from './uiHooks'
import { fieldProps, isPositiveInteger } from './validation'
import { engineWait, verificationState } from './parserStatus'
import { StatusPill } from './parserUi'

const root = 'group-search/web'
const labels = { running: 'Працює', stopped: 'Зупинено', paused: 'На паузі', ready: 'Готово',
  ok: 'Виконано', error: 'Помилка API', auth_error: 'API відхилив доступ · потрібен чинний ключ',
  quota: 'Безкоштовна квота недоступна', gateway_timeout: 'Сервер не відповів вчасно',
  network_error: 'Помилка мережі',
  local_quota: 'Вичерпано локальний ліміт', reserved: 'Запит зарезервовано',
  free_credit_required: 'Потрібне актуальне підтвердження безкоштовного залишку',
  free_credit_exhausted: 'Вичерпано підтверджений безкоштовний залишок',
  low_yield: 'На паузі після серії порожніх відповідей',
  rate_limited: 'Обмеження частоти запитів', interrupted: 'Перервано під час перезапуску' }
const fields = { topics: 'Теми', countries: 'Країни', cities: 'Міста', professions: 'Професії', keywords: 'Ключові слова' }
const checks = { pending: 'Очікують перевірки', channel: 'Канали', bot_profile: 'Боти та особисті профілі',
  unavailable: 'Недоступні групи', closed: 'Публікацію обмежено', open: 'Типові права дозволяють текст', verification_error: 'Помилки перевірки',
  review: 'Права невідомі', unknown: 'Історичний результат без категорії',
  invalid_link: 'Непридатні посилання', duplicate: 'Дублікат' }
const reasons = {
  legacy_pending: 'Відновлено зі збереженої черги', awaiting_telegram: 'Очікує підтвердження Telegram',
  username_already_in_catalog: 'Публічне ім’я вже є в каталозі', url_not_public_telegram_username: 'Немає публічного імені Telegram',
  already_queued: 'Ім’я вже є в черзі перевірки', recent_telegram_verification: 'Ім’я вже перевірено, строк повторної перевірки ще не настав',
  telegram_username_unavailable: 'Telegram не зміг знайти або відкрити ім’я', telegram_private_group: 'Telegram повернув приватну групу',
  telegram_username_invalid: 'Telegram відхилив формат публічного імені', telegram_username_not_occupied: 'Публічне ім’я ніким не зайняте',
  telegram_group_invalid: 'Telegram відхилив ідентифікатор групи',
  telegram_no_public_group: 'Telegram не повернув публічну групу', telegram_bot: 'Telegram підтвердив бота',
  telegram_profile: 'Telegram підтвердив особистий профіль', telegram_broadcast_channel: 'Telegram підтвердив канал',
  telegram_group_unavailable: 'Telegram обмежив доступ до групи', telegram_default_text_restricted: 'Типові права забороняють текст',
  telegram_public_text_allowed: 'Типові права дозволяють текст', telegram_text_rights_unknown: 'Типові текстові права не визначені',
  catalog_write_failed: 'Помилка запису SQLite', catalog_identity_conflict: 'Конфлікт Telegram ID та публічного імені',
  telegram_id_or_username_already_in_catalog: 'Telegram ID або ім’я вже є в каталозі', catalog_invalid_group: 'Запис не пройшов перевірку каталогу',
  telegram_rate_limit: 'Telegram обмежив запити', telegram_timeout: 'Telegram не відповів вчасно',
  telegram_unauthorized: 'Акаунт Telegram не авторизовано', telegram_unavailable: 'Telegram недоступний',
  telegram_failed: 'Помилка перевірки Telegram', verification_expired: 'Строк очікування перевірки минув',
  legacy_no_verdict: 'Попередня версія не зберегла причину', legacy_public_group: 'Знайдено збережений результат перевірки',
  candidate_evidence_missing: 'Немає запису джерела',
  cached_telegram_channel: 'Telegram уже підтвердив, що це канал',
  target_missing_evidence: 'Бракує даних для остаточного підтвердження',
  target_keywords: 'Тематика не відповідає пресету', target_stop_word: 'Виявлено стоп-слово',
  target_language: 'Мова не відповідає пресету', target_country: 'Країна не відповідає пресету',
  target_members: 'Кількість учасників поза межами пресету', target_kind: 'Тип спільноти не відповідає пресету',
  target_not_group: 'Запис не є групою', target_unavailable: 'Група недоступна', target_activity: 'Активність поза межами пресету',
  target_rights: 'Типові права групи забороняють потрібну публікацію', target_rights_unknown: 'Типові права групи невідомі',
  target_account_rights: 'Акаунту перевірки заборонено публікувати', target_account_rights_unknown: 'Права акаунта невідомі: він не учасник групи',
  target_abroad_unconfirmed: 'Немає підтвердження роботи за кордоном', target_access_required: 'Потрібен вступ, заявка або капча',
  target_country_unknown: 'Країну не визначено',
  confirmed_by_web: 'Підтверджено публічним вебджерелом',
}

const verificationActions = [
  ['start', 'Запустити', 'stopped'],
  ['pause', 'Призупинити', 'running'],
  ['resume', 'Відновити', 'paused'],
  ['stop', 'Зупинити', null],
]

export function CandidateVerification({ request, presetRevision, period = 'all', active = true, children }) {
  const [revision, setRevision] = useState(0)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [sourcesOpen, setSourcesOpen] = useState(false)
  const { data, error: loadError } = useData(request, active ? root + '/verification?period=' + period : null, `${revision}:${presetRevision}`, 5000)
  const sources = useData(request, sourcesOpen ? root + '/verification/sources' : null, presetRevision, 30000)
  const format = new Intl.NumberFormat('uk-UA', { maximumFractionDigits: 1 })

  async function control(action) {
    setBusy(true)
    setError('')
    try {
      await request(root + '/verification/' + action, json('POST', {}))
      setRevision(value => value + 1)
    } catch (failure) {
      setError(failure.message)
      return failedAction(failure)
    } finally {
      setBusy(false)
    }
  }

  const status = verificationState(data)
  return <section aria-label="Перевірка та фільтрація">
    <div className="group-search-row"><h2>Перевірка та фільтрація</h2><StatusPill {...status} />
      {status.reason && <span role="status">{status.reason}{status.until && ` · до ${dateLabel(status.until)}`}</span>}</div>
    {(error || loadError) && <p role="alert">{error || loadError}</p>}
    {data && <dl className="group-search-cards">
      {[['Підключені акаунти', data.accounts?.connected], ['Вибрані акаунти', data.accounts?.selected],
        ['Максимум одночасно', data.accounts ? data.accounts.max_active ?? 'Усі вибрані' : null], ['Активні зараз', data.accounts?.active],
        ['Кандидати в черзі', data.queued], ['Перевірок за хвилину', format.format(data.rate_per_minute)]].map(([label, value]) =>
        <div key={label}><dt>{label}</dt><dd>{value ?? '—'}</dd></div>)}
    </dl>}
    {children}
    {data && <>
      <h3>Керування перевіркою</h3>
      <div className="group-search-row">
        {verificationActions.map(([action, label, state]) => <ActionButton key={action} type="button"
          disabled={busy || (state ? data.state !== state : data.state === 'stopped')}
          disabledReason={why([[busy, 'Недоступно: виконується інша операція, зачекайте.'], [true, {
            start: 'Перевірка вже запущена або призупинена.', pause: 'Перевірка зараз не виконується.',
            resume: 'Перевірку не призупинено.', stop: 'Перевірку вже зупинено.' }[action]]])}
          onClick={() => control(action)}>{label}</ActionButton>)}
      </div>
      <dl className="group-search-metrics">
        {data.accounts && [['waiting', 'Акаунти в черзі'], ['restricted', 'Акаунти з обмеженнями доступу'],
        ].map(([key, label]) => <div key={key}><dt>{label}</dt><dd>{format.format(data.accounts[key] ?? 0)}</dd></div>)}
        <div><dt>Знайдено кандидатів за період</dt><dd>{format.format(data.found ?? 0)}</dd></div>
        {data.eligible_queued != null &&
          <div><dt>Допущені до перевірки</dt><dd>{format.format(data.eligible_queued)}</dd></div>}
        <div><dt>Опрацьовані кандидати</dt><dd>{format.format(data.processed)}</dd></div>
        <div><dt>Підтверджені цільові групи</dt><dd>{format.format(data.confirmed)}</dd></div>
        <div><dt>Потребують ручної перевірки доступу</dt><dd>{format.format(data.manual_access ?? 0)}</dd></div>
        <div><dt>Відхилені кандидати</dt><dd>{format.format(data.rejected)}</dd></div>
        {data.unconfirmed > 0 && <div><dt>Потребують даних</dt><dd>{format.format(data.unconfirmed)}</dd></div>}
        <div><dt>Дублікати</dt><dd>{format.format(data.duplicates ?? 0)}</dd></div>
        <div><dt>Орієнтовний час завершення</dt>
          <dd>{data.eta_seconds == null ? 'Ще не розраховано' : data.eta_seconds === 0 ? 'Немає записів до перевірки'
            : `Приблизно ${format.format(Math.ceil(data.eta_seconds / 60))} хв`}</dd></div>
      </dl>
      {data.web && <>
        <h3>Пріоритетна вебперевірка</h3>
        <dl className="group-search-metrics">
          <div><dt>Перевірено через веб</dt><dd>{format.format(data.web.checked)}</dd></div>
          <div><dt>Підтверджено через веб</dt><dd>{format.format(data.web.confirmed)}</dd></div>
          <div><dt>Підтверджено через Telegram</dt><dd>{format.format(data.web.telegram_confirmed)}</dd></div>
          <div><dt>Очікують Telegram-перевірки</dt><dd>{format.format(data.web.telegram_pending)}</dd></div>
          <div><dt>Заощаджено Telegram-запитів</dt><dd>{format.format(data.web.saved)}</dd></div>
          <div><dt>Швидкість вебперевірки</dt><dd>{format.format(data.web.rate_per_minute)} / хв</dd></div>
        </dl>
        <h4>Причини відхилення за вебданими</h4>
        {Object.keys(data.web.reasons).length ? <ul>{Object.entries(data.web.reasons).map(([reason, count]) =>
          <li key={reason}>{reasons[reason] ?? 'Інша причина'} · {format.format(count)}</li>)}</ul>
          : <p>Відхилень за вебданими поки немає.</p>}
      </>}
      {Object.keys(data.queue_blocked ?? {}).length > 0 && <>
        <h3>Причини недопуску до перевірки</h3>
        <ul>{Object.entries(data.queue_blocked).map(([reason, count]) =>
          <li key={reason}>{reasons[reason] ?? reason} · {format.format(count)}</li>)}</ul>
      </>}
      <h3>Причини відхилення</h3>
      {data.rejected ? <ul>{Object.entries(data.reasons).sort((a, b) => b[1] - a[1]).map(([reason, count]) =>
        <li key={reason}>{reasons[reason] ?? 'Інша причина'} · {format.format(count)}</li>)}</ul>
        : <p>Відхилених кандидатів поки немає.</p>}
      {data.unconfirmed > 0 && <ul aria-label="Причини непідтвердження">{Object.entries(data.review_reasons).map(([reason, count]) =>
        <li key={reason}>{reasons[reason] ?? reason} · {format.format(count)}</li>)}</ul>}
      <details onToggle={event => setSourcesOpen(event.currentTarget.open)}>
        <summary>Ефективність джерел</summary>
        {sources.error && <p role="alert">{sources.error}</p>}
        {sources.data?.length === 0 && <p>Поки немає результатів за джерелами.</p>}
        {!!sources.data?.length && <div className="group-search-table"><table>
          <caption>Знайдені імена унікальні в межах джерела. Дублікати рахуються за повторними спостереженнями.</caption>
          <thead><tr><th>Джерело</th><th>Знайдено</th><th>Цільові групи</th><th>Канали</th><th>Дублікати</th><th>Цільові, %</th></tr></thead>
          <tbody>{sources.data.map(source => <tr key={source.source}>
            <th scope="row">{source.source}</th>
            {['found', 'confirmed', 'channels', 'duplicates', 'target_percent'].map(field =>
              <td key={field}>{format.format(source[field])}</td>)}
          </tr>)}</tbody>
        </table></div>}
      </details>
    </>}
  </section>
}

function EngineForm({ engine, save, busy, accountRequired, progress, checkUsage }) {
  const [enabled, setEnabled] = useState(engine.enabled)
  const [cap, setCap] = useState(engine.cap)
  const [key, setKey] = useState('')
  const [freeAccount, setFreeAccount] = useState(engine.free_account ?? false)
  const [freeCredits, setFreeCredits] = useState('')
  // Ключ не входить до знімка стану: індикатор лише фіксує, що його введено.
  const status = useAutosave({ enabled, cap, freeAccount, freeCredits, keyEntered: Boolean(key) }, null,
    { blocked: 'параметр змінює квоти, дозволи або розклад автоматичного пошуку, тому зберігається лише кнопкою.' })
  useUnsavedWarning(status.state === 'manual')
  const errors = {
    ...(!isPositiveInteger(cap, { max: engine.maximum }) && { cap: `Ліміт запитів — ціле число від 1 до ${engine.maximum}.` }),
    ...(freeAccount && freeCredits !== '' && !isPositiveInteger(freeCredits, { min: 0, max: engine.maximum })
      && { freeCredits: `Залишок — ціле число від 0 до ${engine.maximum}.` }),
  }
  return <ActionForm noValidate onSubmit={event => {
    event.preventDefault()
    if (Object.keys(errors).length) return failedAction(Object.values(errors).join(' '))
    return save(engine.id, { enabled, cap: Number(cap), key: key.trim() || null, free_account: freeAccount,
      free_credits: !freeAccount || freeCredits === '' ? null : Number(freeCredits) }, () => {
      setKey(''); setFreeCredits('')
      status.markSaved({ enabled, cap, freeAccount, freeCredits: '', keyEntered: false })
    })
  }}>
    <SaveState state={status.state} savedAt={status.savedAt} error={status.error} />
    <h3><a href={engine.terms} target="_blank" rel="noreferrer">{engine.name}</a></h3>
    <p>{engine.enabled ? 'Підключено' : accountRequired && !engine.has_key ? 'Потрібен API-ключ' : 'Вимкнено'} ·
      Кандидатів в історії {engine.found_candidates ?? 0} · Перевірених імен груп {engine.verified_groups ?? 0} ·
      Повторів {engine.duplicates ?? 0}</p>
    <p>{labels[engine.status]} · Вперше додано в каталог: {engine.new_groups}
      {' · '}Нових підтверджених цільових: {engine.confirmed_new ?? 0}</p>
    {engine.last_failure && <p>Остання помилка: {labels[engine.last_failure.status] ?? engine.last_failure.status}
      {' · '}{dateLabel(engine.last_failure.at)}</p>}
    <p>Локальний ліміт GramGPT · використано {engine.used}/{engine.cap} · залишок {engine.local_remaining}
      {engine.local_reset_at ? ` · оновлення ${dateLabel(engine.local_reset_at)}` : ' · без планового оновлення'}</p>
    {engine.preset_cap != null && <p>Ліміт пресету GramGPT · використано {engine.preset_used}/{engine.preset_cap}
      {' · '}залишок {engine.preset_remaining}</p>}
    <p>Зовнішній залишок · {engine.reported_remote_remaining == null
      ? 'невідомий' : `останнє значення ${engine.reported_remote_remaining}`}</p>
    {accountRequired && <p>Підтверджений безкоштовний залишок для GramGPT · {engine.free_remaining ?? 'не підтверджено'}</p>}
    {engine.next_retry_at && <p>Наступна спроба джерела · {dateLabel(engine.next_retry_at)}</p>}
    <p>Остання успішна операція {dateLabel(engine.last_success_at)} · Помилки {engine.errors ?? 0}</p>
    {progress && <p>Опрацьовано: {progress.processed} · Уже виконані раніше: {progress.cached}
      {' · '}Залишилося: {progress.remaining}
      {progress.deferred_by_quota > 0 && ` · відкладено через ліміт пресету: ${progress.deferred_by_quota}`}
      {progress.deferred_by_error > 0 && ` · відкладено після помилки: ${progress.deferred_by_error}`}
      {progress.retry_exhausted > 0 && ` · вичерпано повторні спроби: ${progress.retry_exhausted}`}
      {progress.interrupted > 0 && ' · Перервано: ' + progress.interrupted}
      {progress.current && <><br />Поточне або наступне слово: {progress.current}</>}</p>}
    <div className="group-search-row">
      <label><input type="checkbox" checked={enabled} onChange={event => setEnabled(event.target.checked)} /> Увімкнути</label>
      <label className="group-search-field">Ліміт запитів<input type="number" required min={1} max={engine.maximum}
        value={cap} {...fieldProps(errors, 'cap', `engine-${engine.id}`)} onChange={event => setCap(event.target.value)} />
        <FieldError errors={errors} field="cap" prefix={`engine-${engine.id}`} /></label>
      {accountRequired && <>
        <label className="group-search-field">{engine.has_key ? 'Замінити збережений ключ' : 'API-ключ'}
          <input type="password" autoComplete="new-password" maxLength={512} value={key}
            onChange={event => { setKey(event.target.value); setFreeAccount(false); setFreeCredits('') }} /></label>
        <label><input type="checkbox" checked={freeAccount} onChange={event => setFreeAccount(event.target.checked)} />
          {' '}Ключ належить перевіреному безкоштовному акаунту. Автопоповнення, платне перевищення й автооновлення тарифу вимкнені або недоступні.</label>
        <label className="group-search-field">Залишок безкоштовних запитів за новою перевіркою
          <input type="number" min={0} max={engine.maximum} value={freeCredits} disabled={!freeAccount}
            {...fieldProps(errors, 'freeCredits', `engine-${engine.id}`)} onChange={event => setFreeCredits(event.target.value)} />
          <FieldError errors={errors} field="freeCredits" prefix={`engine-${engine.id}`} />
        </label>
      </>}
      <ActionButton disabled={busy} disabledReason={why([[busy, 'Недоступно: виконується інша операція, зачекайте.']])}>Зберегти джерело</ActionButton>
      {engine.id === 'tavily' && engine.has_key && <ActionButton type="button" disabled={busy} onClick={checkUsage}>
        Перевірити квоту
      </ActionButton>}
      {engine.has_key && <ActionButton type="button" disabled={busy} onClick={() => {
        return save(engine.id, { enabled: false, cap: Number(cap), remove: true }, () => { setKey(''); setEnabled(false); setFreeAccount(false) })
      }}>Видалити ключ</ActionButton>}
    </div>
  </ActionForm>
}

export default function ParserWebSearch({ request, accounts, presetRevision, active: open, state }) {
  const [engineOpen, setEngineOpen] = useState(null)
  // Відкриті раніше форми лишаються змонтованими, щоб незбережені зміни не губилися.
  const [opened, setOpened] = useState([])
  const showEngine = id => {
    setEngineOpen(current => current === id ? null : id)
    setOpened(current => current.includes(id) ? current : [...current, id])
  }
  const [edit, setEdit] = useState(null)
  const [revision, setRevision] = useState(0)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const settings = useData(request, open ? root + '/settings' : null, `${revision}:${presetRevision}`, 5000)
  const config = settings.data
  const form = edit ?? config?.options
  const update = (name, value) => setEdit(current => ({ ...(current ?? config.options), [name]: value }))
  useUnsavedWarning(Boolean(edit))
  const settingsErrors = form && !config?.options.target && !isPositiveInteger(form.minutes, { min: 15, max: 43200 })
    ? { minutes: 'Інтервал — ціле число від 15 до 43200 хвилин.' } : {}

  async function send(path, method, data, after) {
    setBusy(true); setError('')
    try {
      await request(root + path, json(method, data))
      after?.()
      setRevision(value => value + 1)
    } catch (failure) { setError(failure.message); return failedAction(failure) }
    finally { setBusy(false) }
  }

  return <section>
    <div className="group-search-row"><h2>Пошук через інтернет</h2><StatusPill {...state} />
      {state.reason && <span>{state.reason}</span>}</div>
    <p>Пошук Telegram-груп, проіндексованих пошуковими системами. Обмеження Telegram не зупиняє вебпошук.</p>
    {(error || settings.error) && <p role="alert">{error || settings.error}</p>}
    {config && form && <>
      {config.options.preset_name && <p>Пресет · {config.options.preset_name}</p>}
      <p>Наступний цикл: {config.next_at ? dateLabel(config.next_at) : config.cycle_active
        ? 'після завершення поточного циклу' : 'ще не заплановано'}</p>
      <div className="group-search-row">
        <ActionButton type="button" disabled={busy || config.state === 'running' || !config.engines.some(engine =>
          engine.enabled && (!config.options.target || engine.id in config.options.target.providers))}
          disabledReason={why([[busy, 'Недоступно: виконується інша операція, зачекайте.'], [config.state === 'running', 'Вебпошук уже виконується.'],
            [true, 'Увімкніть хоча б одне джерело вебпошуку, дозволене в активному пресеті.']])}
          onClick={() => send('/control/start', 'POST', {})}>Запустити</ActionButton>
        <ActionButton type="button" disabled={busy || config.state !== 'running'}
          disabledReason={why([[busy, 'Недоступно: виконується інша операція, зачекайте.'], [true, 'Вебпошук зараз не виконується.']])}
          onClick={() => send('/control/pause', 'POST', {})}>Пауза</ActionButton>
        <ActionButton type="button" disabled={busy || config.state === 'stopped'}
          disabledReason={why([[busy, 'Недоступно: виконується інша операція, зачекайте.'], [true, 'Вебпошук уже зупинено.']])}
          onClick={() => send('/control/stop', 'POST', {})}>Зупинити</ActionButton>
      </div>
      <ActionForm noValidate onSubmit={event => {
        event.preventDefault()
        if (settingsErrors.minutes) return failedAction(settingsErrors.minutes)
        return send('/settings', 'PUT', { ...form, minutes: Number(form.minutes),
          verification_account: Number(form.verification_account) || null }, () => setEdit(null))
      }}>
        <div className="group-search-filters">
          {!config.options.target && <>{Object.entries(fields).map(([key, label]) => <label key={key} className="group-search-field">{label}
            <textarea maxLength={key === 'keywords' ? 500000 : 12000} rows={2} placeholder="Одне значення на рядок" value={form[key]}
              onChange={event => update(key, event.target.value)} /></label>)}
          <label className="group-search-field">Список ключових слів TXT або CSV<input type="file" accept=".txt,.csv,text/plain,text/csv"
            onChange={async event => {
              const file = event.target.files[0]
              if (!file) return
              if (file.size > 1000000) { setError('Розмір файлу ключових слів обмежений 1 МБ.'); return }
              try {
                const data = await file.text()
                if (data.length > 500000) { setError('Список ключових слів перевищує 500 000 символів.'); return }
                setError(''); update('keywords', data)
              } catch { setError('Не вдалося прочитати файл ключових слів.') }
            }} /></label>
          <label className="group-search-field">Інтервал у хвилинах<input type="number" min={15} max={43200} required
            value={form.minutes} {...fieldProps(settingsErrors, 'minutes', 'web')} onChange={event => update('minutes', event.target.value)} />
            <FieldError errors={settingsErrors} field="minutes" prefix="web" /></label></>}
          {form.verification_accounts == null && <label className="group-search-field">Акаунт для підтвердження груп<select value={form.verification_account ?? ''}
            onChange={event => update('verification_account', event.target.value)}>
            <option value="">Перевірку вимкнено</option>
            {accounts.filter(account => account.enabled).map(account => <option key={account.id} value={account.id}>
              {account.name || '#' + account.id}</option>)}
          </select></label>}
        </div>
        {(!config.options.target || form.verification_accounts == null) &&
          <ActionButton disabled={busy || !edit} disabledReason={why([[busy, 'Недоступно: виконується інша операція, зачекайте.'], [!edit, 'Змін немає: налаштування вже збережено.']])}>
            {config.options.target ? 'Зберегти акаунт' : 'Зберегти розклад і запити'}</ActionButton>}
        <SaveState state={edit ? 'manual' : null} error="розклад і запити вебпошуку зберігаються кнопкою." />
      </ActionForm>
      <p>Common Crawl шукає точні URL у вебархіві. Для додавання груп потрібен акаунт і дозвіл на перевірку через координатор.
        {' · '}Очікують підтвердження: {config.pending}</p>
      <div className="group-search-table"><table>
        <thead><tr><th>Джерело</th><th>Увімкнено</th><th>Стан</th><th>Загальна квота</th><th>Квота пресету</th><th>Залишок</th>
          <th>Виконано запитів</th><th>Нові кандидати</th><th>Налаштування</th></tr></thead>
        <tbody>{config.engines.map(engine => <Fragment key={engine.id}><tr data-engine={engine.id}>
          <th scope="row">{engine.name}</th><td>{engine.enabled ? 'Так' : 'Ні'}</td>
          <td>{engineWait[engine.wait_reason] ?? 'Працює'}{engine.wait_until && engine.wait_until < '9999'
            && <small className="block">до {dateLabel(engine.wait_until)}</small>}</td>
          <td>{engine.used}/{engine.cap}</td><td>{engine.preset_cap == null ? '—' : `${engine.preset_used}/${engine.preset_cap}`}</td>
          <td>{engine.remaining}</td><td>{engine.requests_done}</td><td>{engine.new_groups}</td>
          <td><ActionButton type="button" aria-expanded={engineOpen === engine.id} aria-label={`Налаштування ${engine.name}`}
            onClick={() => showEngine(engine.id)}>{engineOpen === engine.id ? 'Згорнути' : 'Налаштування'}</ActionButton></td>
        </tr>{opened.includes(engine.id) && <tr hidden={engineOpen !== engine.id}><td colSpan={9}>
          <EngineForm engine={engine} busy={busy} accountRequired={!config.keyless.includes(engine.id)}
            progress={config.progress?.[engine.id]} checkUsage={() => send('/engine/tavily/usage', 'POST', {})}
            save={(id, data, after) => send('/engine/' + id, 'PUT', data, after)} />
        </td></tr>}</Fragment>)}</tbody>
      </table></div>
      <details><summary>Непідключені джерела</summary>
        <ul>{Object.entries(config.unavailable).map(([name, reason]) => <li key={name}>{name} · {reason}</li>)}</ul></details>
    </>}
  </section>
}

// Історія вебзапитів і діагностика кандидатів показуються у вкладці «Журнал».
export function WebHistory({ request, revision, active, engines }) {
  const [offset, setOffset] = useState(0)
  const [auditId, setAuditId] = useState(null)
  const history = useData(request, active ? route(root + '/history', { offset }) : null, revision, 5000)
  const audit = useData(request, active ? route(root + '/diagnostics', { request_id: auditId }) : null, revision, 5000)
  return <details>
    <summary>Історія вебпошуку й діагностика кандидатів</summary>
    {history.error && <p role="alert">{history.error}</p>}
    <h3>Діагностика кандидатів</h3>
    {auditId && <ActionButton type="button" onClick={() => setAuditId(null)}>Показати всі запити</ActionButton>}
    {audit.error && <p role="alert">{audit.error}</p>}
    {audit.data && <>
      <dl className="group-search-metrics">
        {Object.entries({
          'Знайдено посилань': audit.data.found_links ?? 'Невідомо',
          'Унікальні кандидати': audit.data.unique_candidates,
          'Дублікати': audit.data.duplicates,
          ...Object.fromEntries(Object.entries(checks).filter(([key]) => !['duplicate', 'open', 'closed', 'review'].includes(key))
            .map(([key, label]) => [label, audit.data.outcomes[key] ?? 0])),
          'Успішно додано до бази': audit.data.added,
        }).map(([label, value]) => <div key={label}><dt>{label}</dt><dd>{value}</dd></div>)}
      </dl>
      {audit.data.historical.requests > 0 && <p>Попередня історія містить {audit.data.historical.observations} спостережень
        {' '}у {audit.data.historical.requests} запитах. Повні посилання й окремі причини тоді не зберігалися.</p>}
      {auditId && <div className="group-search-table"><table>
        <thead><tr><th>Кандидат</th><th>Результат</th><th>Причина</th><th>Каталог</th></tr></thead>
        <tbody>{audit.data.items.map(item => <tr key={item.ref}><td>{item.name ? '@' + item.name : item.ref}</td>
          <td>{checks[item.outcome]}</td><td>{reasons[item.reason] ?? 'Причина не зафіксована'}</td>
          <td>{item.added ? 'Додано' : item.duplicate ? 'Дублікат' : '—'}</td></tr>)}</tbody>
      </table></div>}
    </>}
    <h3>Історія вебпошуку</h3>
    <div className="group-search-table"><table>
      <thead><tr><th>Час</th><th>Джерело</th><th>Запит або випуск архіву</th><th>Результат</th><th>Кандидати</th><th>Нові групи</th></tr></thead>
      <tbody>{history.data?.items.map(item => <tr key={item.id}><td>{dateLabel(item.at)}</td>
        <td>{engines?.find(engine => engine.id === item.provider)?.name ?? item.provider}</td>
        <td>{item.query}</td><td>{labels[item.status]}</td><td><ActionButton type="button"
          onClick={() => setAuditId(item.id)} aria-label={'Причини для запиту №' + item.id}>{item.count}</ActionButton></td>
        <td>{item.new_groups}</td></tr>)}</tbody>
    </table></div>
    <div className="group-search-row">
      <ActionButton type="button" disabled={!offset} onClick={() => setOffset(value => value - 25)}>Назад</ActionButton>
      <ActionButton type="button" disabled={history.data?.items.length !== 25} onClick={() => setOffset(value => value + 25)}>Далі</ActionButton>
    </div>
  </details>
}
