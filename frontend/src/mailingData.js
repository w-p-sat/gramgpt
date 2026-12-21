import { useEffect, useRef, useState } from 'react'
import { uiError } from './uk'
export { vacancyFormInput as input } from './VacancyWorkflows'

export const button = 'rounded-lg border border-white/15 px-3 py-2 text-sm text-white hover:bg-white/10 disabled:opacity-40'
export const primary = button + ' bg-[#a3ff12]/15 border-[#a3ff12]/40'
export const grid = 'grid gap-3 sm:grid-cols-2'
export const root = 'chat-mailings'
export const mediaNames = { photo: 'Фото', video: 'Відео', document: 'Документ PDF', sticker: 'Стікер WebP' }
export const materialFormats = { text: 'Текст', photo: 'Зображення', captioned_photo: 'Зображення з підписом' }
export const groupLanguages = {
  uk: 'Українська', ru: 'Російська', pl: 'Польська', mixed: 'Змішана', other: 'Інша', unknown: 'Не визначено',
}
export const materialLanguages = { ...groupLanguages, universal: 'Універсальний' }
export const today = () => {
  const now = new Date()
  return new Date(now.getTime() - now.getTimezoneOffset() * 60_000).toISOString().slice(0, 10)
}
// Матеріал можна публікувати в день `day` (YYYY-MM-DD): актуальність підтверджено й строк не минув.
export const materialCurrent = (item, day = today()) => Boolean(item.verified_at && item.valid_until && item.valid_until >= day)
export const materialCurrency = item => !item.verified_at ? 'Актуальність не підтверджено'
  : !item.valid_until || item.valid_until < today() ? 'Строк актуальності минув'
    : `Актуально до ${new Date(item.valid_until + 'T00:00:00').toLocaleDateString('uk-UA')}`
export const json = (method, value = {}) => ({
  method, headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(value),
})

const profileFields = {
  name: 'Назва кампанії',
  draft_key: 'Ідентифікатор чернетки',
  account_ids: 'Акаунти',
  account_group_sources: 'Джерела груп акаунтів',
  chat_ids: 'Групи',
  vacancy_id: 'Вакансія',
  template_id: 'Шаблон',
  scheduled_at: 'Дата й час публікації',
  group_schedule: 'Окремий час для груп',
  library_materials: 'Бібліотека матеріалів',
  material_selection: 'Вибір матеріалу',
  auto_publication_language: 'Автоматичний вибір мови публікації',
  mixed_group_language: 'Мова для змішаних груп',
  selected_material_id: 'Вибраний матеріал',
  account_min_interval_minutes: 'Інтервал між різними групами',
  min_interval_minutes: 'Інтервал в одній групі',
  min_interval_seconds: 'Інтервал в одній групі',
  account_min_interval_seconds: 'Інтервал між різними групами',
  account_pace: 'Індивідуальний темп акаунтів',
  max_groups_per_account: 'Ліміт груп на акаунт',
  daily_posts_per_account: 'Добовий ліміт публікацій',
  extra_materials: 'Додаткові повідомлення',
  hours: 'Робочі години',
}

const draftFields = new Set([
  'draft_key', 'account_group_sources', 'group_schedule', 'library_materials', 'material_selection',
  'selected_material_id', 'account_min_interval_minutes', 'auto_publication_language', 'mixed_group_language',
  'min_interval_seconds', 'account_min_interval_seconds', 'account_pace',
])

export function profileValidationError(detail) {
  const problems = detail.map(({ loc, type, ctx, msg }) => {
    const [field, ...nested] = Array.isArray(loc) ? loc.slice(1) : []
    const label = profileFields[field] ?? field ?? 'Профіль кампанії'
    const position = nested.length ? ` (${nested.join('.')})` : ''
    const reasons = {
      missing: 'обов’язкове поле',
      extra_forbidden: 'поле не підтримується сервером',
      int_type: 'очікується ціле число',
      list_type: 'очікується список',
      bool_type: 'очікується значення «так» або «ні»',
      datetime_type: 'очікується дата й час',
      datetime_from_date_parsing: 'некоректна дата або час',
      timezone_aware: 'потрібно вказати часовий пояс',
      string_too_short: `мінімум символів — ${ctx?.min_length}`,
      string_too_long: `максимум символів — ${ctx?.max_length}`,
      too_short: `мінімум елементів — ${ctx?.min_length}`,
      too_long: `максимум елементів — ${ctx?.max_length}`,
      greater_than_equal: `мінімальне значення — ${ctx?.ge}`,
      less_than_equal: `максимальне значення — ${ctx?.le}`,
    }
    return `${label}${position} — ${reasons[type] ?? (msg?.replace(/^Value error, /, '') || 'некоректне значення')}`
  })
  if (detail.some(error => error.type === 'extra_forbidden' && draftFields.has(error.loc?.[1]))) {
    problems.unshift('Запущена версія backend не підтримує поля чернетки. Потрібен перезапуск GramGPT із поточного коду.')
  }
  return problems.join(' · ')
}

export function route(path, params = {}) {
  const query = new URLSearchParams(Object.entries(params).flatMap(([key, value]) => {
    if (value === '' || value == null) return []
    return Array.isArray(value) ? value.map(item => [key, item]) : [[key, value]]
  }))
  return query.size ? path + '?' + query : path
}
export const statuses = {
  running: 'Виконується', paused: 'На паузі', completed: 'Завершено', stopped: 'Зупинено',
  planned: 'Заплановано', processing: 'В обробці', published: 'Опубліковано', simulated: 'Симуляцію виконано',
  cancelled: 'Скасовано', failed: 'Помилка', review: 'Потребує звірки',
}
// Стани публікацій у статистиці та в історії акаунта.
export const publicationStates = {
  published: 'Опубліковано й підтверджено', sent: 'Опубліковано, очікує перевірки', unverifiable: 'Не вдалося перевірити',
  moderation: 'Очікує модерації', absent: 'Не знайдено, потребує підтвердження', deleted: 'Видалено (підтверджено)', forbidden: 'Публікації заборонені', failed: 'Помилка',
  review: 'Невідомий результат', planned: 'Заплановано', processing: 'В обробці', expired: 'Прострочено', not_sent: 'Не надсилалося (пропущено без спроби)',
  cancelled: 'Скасовано', simulated: 'Симуляція', reserve: 'Резерв (не розподілено)',
}
// Чому мову групи не визначено: показується в симуляції для кожної групи.
export const languageReasons = {
  language_not_analyzed: 'історію групи ще не прочитано',
  language_few_messages: 'у доступній історії замало текстових повідомлень',
  language_no_reader: 'жоден акаунт кампанії не є учасником групи з правом читання',
  language_flood_wait: 'Telegram тимчасово обмежив читання акаунтом (FloodWait)',
  language_account_restricted: 'акаунт для читання обмежено',
  language_account_unauthorized: 'акаунт для читання не авторизовано',
  language_unavailable: 'група недоступна для читання',
}
export const errors = {
  group_language_unknown: 'Потребує перевірки: мову групи не визначено',
  material_language_unavailable: 'Потребує перевірки: бракує матеріалів потрібною мовою для вибраного режиму',
  template_unavailable: 'Збережений шаблон недоступний',
  account_group_source: 'Режим джерел акаунта не дозволяє вступ для цієї групи',
  library_material_unavailable: 'Виберіть доступний матеріал. Для A/B-тестування увімкніть щонайменше два матеріали',
  account_minimum_interval: 'Час публікацій у різних групах порушує мінімальний інтервал акаунта',
  vacancy_stale: 'Вакансія втратила чинність',
  material_stale: 'Немає актуального матеріалу: підтвердіть актуальність у бібліотеці або продовжте дату «Актуально до»',
  content_invalid: 'Текст порожній або задовгий',
  media_unavailable: 'Файл відсутній або пошкоджений', schedule_past: 'Запланований час минув',
  outside_campaign_hours: 'Поза робочими годинами кампанії', source_not_approved: 'Немає чинного погодження',
  media_not_allowed: 'Правила групи забороняють цей тип вкладення', outside_source_hours: 'Поза робочими годинами групи',
  no_account: 'Жоден вибраний рекрутер не має доступу, потрібних прав або робочих годин',
  account_hours: 'Акаунт із доступом до групи працює за власним графіком, який не охоплює час публікації',
  not_sent_expired: 'Не надсилалося: час публікації минув без спроби надсилання',
  not_sent_invalid: 'Не надсилалося: умови публікації змінилися до надсилання',
  forum_topics_unknown: 'Форумна група: перелік гілок ще не отримано — оновіть статус груп',
  forum_topic_missing: 'Форумна група: немає гілки для вакансій або підтверджену гілку видалено',
  forum_topic_ambiguous: 'Форумна група: кілька можливих гілок для вакансій — виберіть гілку вручну',
  forum_topic_closed: 'Форумна група: гілку для вакансій закрито адміністраторами',
  forum_topic_unconfirmed: 'Форумна група: підтвердьте запропоновану гілку для вакансій',
  forum_topic_required: 'Форумна група: публікація можлива лише в підтверджену гілку',
  daily_quota: 'Вичерпано денну квоту', minimum_interval: 'Конфлікт мінімального інтервалу', duplicate: 'Вакансія вже запланована або опублікована в цій групі',
  campaign_publication_limit: 'Кількість груп перевищує ліміт публікацій профілю',
  publication_invalid: 'Слот прострочено або його умови більше не виконуються',
  source_excluded: 'Група в чорному списку розсилок',
  flood_wait: 'Telegram FloodWait', slow_mode: 'Повільний режим Telegram (Slow Mode)', rate_limit: 'Обмеження Telegram',
  timeout: 'Вичерпано час очікування', permanent: 'Публікацію відхилено', unavailable: 'Сервіс недоступний',
  unauthorized: 'Акаунт не авторизовано', interrupted: 'Виконання перервано', task_cancelled: 'Завдання скасовано',
  source_rejected: 'Група у відхилених: публікації заборонені',
  account_limits_missing: 'Не вказано ліміти груп і публікацій на акаунт',
  message_not_found: 'Повідомлення не знайдено двічі, видалення не підтверджено', ads_forbidden: 'Правила групи забороняють рекламу',
  account_group_limit: 'Вичерпано ліміт груп на акаунт', account_daily_limit: 'Вичерпано добовий ліміт публікацій акаунта',
  spam_block: 'SpamBlock: Telegram обмежив акаунт',
  account_banned: 'SpamBlock у групах: Telegram заборонив акаунту публікувати (USER_BANNED_IN_CHANNEL)',
  account_frozen: 'Акаунт заморожено Telegram',
  account_unauthorized: 'Сесію акаунта втрачено', account_restricted: 'Акаунт обмежено в цій групі',
  posting_forbidden: 'Публікації в групі заборонені для учасників', plain_forbidden: 'Група забороняє текстові повідомлення',
  media_forbidden: 'Група забороняє вкладення', admin_required: 'Публікувати можуть лише адміністратори',
  write_forbidden: 'Telegram заборонив писати в групу', chat_restricted: 'Групу обмежено для акаунта',
  guest_forbidden: 'Потрібно вступити до групи', access_lost: 'Доступ до групи втрачено',
  removed: 'Акаунт більше не учасник групи', not_sent: 'Повідомлення не надіслано',
  unknown_outcome: 'Результат невідомий, потрібна звірка', campaign_checks: 'Умови кампанії змінилися перед надсиланням',
  limit_changed: 'Змінилися ліміти, доступ або погодження', group_rejected: 'Групу переведено до відхилених',
  message_deleted: 'Повідомлення недоступне, причина не встановлена', message_not_visible: 'Повідомлення не видно: модерація або видалення',
  manual: 'Встановлено вручну', disabled: 'Акаунт вимкнено', disconnected: 'Акаунт не підключено',
  consent_revoked: 'Згоду відкликано', blocked: 'Заблоковано',
  account_blocked: 'Акаунт обмежено Telegram: група чекає в резерві', invite_link: 'Посилання-запрошення: вступіть вручну й синхронізуйте членство',
  invalid_reference: 'Некоректне посилання або @username', not_group: 'Це не група (канал або користувач)',
  unknown_id: 'ID невідомий GramGPT: додайте групу через @username', not_found: 'Групу не знайдено в Telegram',
  private_group: 'Приватна група: вступ лише вручну за запрошенням', new_member_check: 'Перевірка нового учасника після вступу',
  new_member_restricted: 'Новий учасник обмежений: пройдіть CAPTCHA вручну', manual_captcha: 'Оператор позначив CAPTCHA', group_mismatch: 'Telegram повернув іншу групу: перевірте посилання вручну',
  group_unavailable: 'Група недоступна акаунту за ID або посиланням', account_missing: 'Акаунт видалено',
  captcha: 'Потрібно пройти CAPTCHA вручну', admin_approval: 'Заявку на вступ надіслано адміністратору',
  channels_too_much: 'Акаунт досяг ліміту груп Telegram', join_forbidden: 'Telegram не дозволяє вступ до групи',
  no_available_account: 'Немає акаунта без обмежень для вступу', not_in_campaign: 'Групи немає в кампанії',
  sync_conflict: 'Синхронізацію перервано змінами акаунта', rate_limited: 'Обмеження Telegram, повторіть пізніше',
}
// Стан гілки форумної групи, який потребує рішення оператора.
export const topicStates = {
  source_not_approved: 'спершу погодьте групу', forum_topics_unknown: 'перелік гілок не отримано — оновіть статус груп',
  forum_topic_missing: 'немає гілки для вакансій', forum_topic_ambiguous: 'кілька можливих гілок — виберіть вручну',
  forum_topic_closed: 'гілку закрито адміністраторами',
}
export const preparationStates = {
  ready: 'Готова до розсилки', posting_allowed: 'Публікації дозволені', posting_forbidden: 'Публікації заборонені',
  member: 'Уже є учасником', not_member: 'Не є учасником', join_queued: 'У черзі на вступ', joined: 'Вступ виконано',
  captcha_required: 'Потрібно пройти CAPTCHA вручну', join_pending: 'Очікує схвалення адміністратора',
  telegram_restricted: 'Обмеження Telegram', join_failed: 'Вступ неможливий',
}
export const membershipStates = {
  member: 'Уже є учасником', not_member: 'Не є учасником', join_queued: 'У черзі на вступ', joined: 'Вступ виконано',
  captcha_required: 'Потрібно пройти CAPTCHA вручну', join_pending: 'Очікує схвалення адміністратора',
  telegram_restricted: 'Обмеження Telegram', join_failed: 'Вступ неможливий',
}
export const referenceStates = {
  pending: 'Очікує пошуку в Telegram', rate_limited: 'Пошук відкладено через обмеження', not_found: 'Не знайдено',
  not_group: 'Не група', overflow: 'Перевищено ліміт 100 груп кампанії',
}
export function useData(request, path, revision = 0, poll = 0) {
  const [result, setResult] = useState({})
  const manual = useRef(null)
  useEffect(() => {
    if (!path) return
    const controller = new AbortController()
    const generation = { current: 0 }
    const waiting = { current: false }
    // A hidden tab skips polling and refreshes as soon as it becomes visible again.
    const visible = () => {
      if (waiting.current && document.visibilityState === 'visible') { waiting.current = false; load() }
    }
    document.addEventListener('visibilitychange', visible)
    async function load(refreshing = false) {
      if (controller.signal.aborted) return
      if (!refreshing && poll && generation.current && document.visibilityState === 'hidden') { waiting.current = true; return }
      const current = ++generation.current
      try {
        const data = await request(path, { signal: controller.signal })
        if (!controller.signal.aborted && current === generation.current) setResult({ path, request, data })
      } catch (error) {
        if (!controller.signal.aborted && current === generation.current) setResult({ path, request, error: uiError(error.message) })
        if (refreshing) throw error
      }
      if (!refreshing && poll && !controller.signal.aborted) setTimeout(load, poll)
    }
    manual.current = () => load(true)
    load()
    return () => { controller.abort(); manual.current = null; document.removeEventListener('visibilitychange', visible) }
  }, [path, poll, request, revision])
  return { ...(path && result.path === path && result.request === request ? result : {}), refresh: () => manual.current?.() }
}

// Невдала публікація без спроби надсилання (attempted === false) — «пропущено», а не невдала спроба.
export const skipped = row => row.status === 'failed' && row.attempted === false
export const rowMatches = (row, filter) => filter === 'all' || (filter === 'queued'
  ? ['planned', 'processing'].includes(row.status) : filter === 'skipped' ? skipped(row)
    : filter === 'failed' ? row.status === 'failed' && !skipped(row) : row.status === filter)

// Після видалення акаунта його спроби лишаються в журналі без посилання на нього: це не «ще не призначено».
export const accountTitle = account => account.name ?? (account.account_id ? `#${account.account_id}`
  : account.rows.some(row => row.attempted) ? 'Невідомий акаунт' : 'Ще не призначено')

export const dateLabel = value => value ? new Date(value).toLocaleString('uk-UA') : '—'
