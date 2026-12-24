import { revealCreated, why } from './uiState'
import ActionButton, { ActionForm } from './ActionButton'
import { actionFetch as fetch, cancelledAction, failedAction } from './buttonActions'
import AccountPicker from './AccountPicker'
import AccountDashboard from './AccountDashboard'
import { FolderManager, FolderMove, FolderTabs, StatusChecks, StatusDialog } from './AccountFolders'
import { accountStatusLabels, inFolder, statusText, useAccountDirectory } from './accountStatus'
import { AccountStatusBadge } from './AccountStatusBadge'

import { lazy, Suspense, useCallback, useEffect, useRef, useState } from 'react'
import { DraftPlanner, SourcePolicyEditor, VacancyCatalog, VacancyImport, vacancyFormInput } from './VacancyWorkflows'
import CandidatesPage from './CandidatesPage'
import AnalyticsPage from './AnalyticsPage'
import NeuroControls from './NeuroControls'
import { uiError } from './uk'
import { notify } from './notifications'
import { NotificationBell } from './NotificationCenter'
import { FieldError, SaveState, StatusBadge } from './StatusBadge'
import { readDraft, useAutosave, useDraftSnapshot, useDraftState } from './uiHooks'
import { undoableDelete } from './undo'
import { fieldProps, focusFirstInvalid, hasErrors, isPhone, isPositiveInteger, isTelegramName, summary, validate } from './validation'

import {
  LayoutDashboard, Send, Users, Radio, Search,
  Bot, BarChart3, Settings, Plus,
  Activity, ArrowUpRight,
  ArrowDownRight, MessageSquare, Zap,
  Globe, Clock, Menu, X, ShieldCheck,
  Server, Target, RefreshCw, Trash2, Eye, Heart, MessagesSquare,
  Smartphone, AlertCircle
} from 'lucide-react'

const DashboardChart = lazy(() => import('./DashboardChart'))
const GroupSearchPage = lazy(() => import('./GroupSearchPage'))
const ChatMailingsPage = lazy(() => import('./ChatMailingsPage'))
const MessageAuthorsPage = lazy(() => import('./MessageAuthorsPage'))
const PrimingPage = lazy(() => import('./PrimingPage'))
const SettingsPage = lazy(() => import('./SettingsPage'))
const MessengerPage = lazy(() => import('./MessengerPage'))
const AccountProfileBulk = lazy(() => import('./AccountProfileBulk'))

const API_URL = import.meta.env.VITE_API_URL ?? 'http://127.0.0.1:8000'

const navigation = [
  { title: 'ОГЛЯД', items: [
    { name: 'Dashboard', icon: LayoutDashboard },
    { name: 'Analytics', icon: BarChart3 },
  ]},
  { title: 'РОБОТА З TELEGRAM', items: [
    { name: 'Accounts', icon: Users },
    { name: 'Messages', icon: MessagesSquare },
    { name: 'Channels & Chats', icon: Radio },
    { name: 'Neuro Commenting', icon: MessageSquare },
    { name: 'Parser', icon: Search },
    { name: 'Priming', icon: Zap },
    { name: 'Campaigns', icon: Send },
    { name: 'Neuro Chatting', icon: MessageSquare },
    { name: 'Neurodialogs', icon: Users },
    { name: 'DM Mailings', icon: Send },
    { name: 'Mass Reactions', icon: Heart },
    { name: 'Mass Looking', icon: Eye },
    { name: 'Вакансії', icon: Target },
    { name: 'Кандидати', icon: Users },
  ]},
  { title: 'ІНСТРУМЕНТИ', items: [
    { name: 'AI Assistant', icon: Bot },
    { name: 'Task Manager', icon: Target },
    { name: 'Activity Monitor', icon: Activity },
  ]},
]

const pageLabels = {
  Dashboard: 'Головна', Analytics: 'Аналітика', Accounts: 'Акаунти',
  'Channels & Chats': 'Канали та чати', 'Neuro Commenting': 'AI-коментування',
  Parser: 'Парсер', Campaigns: 'Розсилки в чати', 'AI Assistant': 'AI-помічник',
  'Task Manager': 'Менеджер завдань', 'Activity Monitor': 'Моніторинг активності',
  'Neuro Chatting': 'AI-спілкування в чатах', Neurodialogs: 'AI-діалоги',
  'DM Mailings': 'Особисті розсилки', 'Mass Reactions': 'Масові реакції',
  'Mass Looking': 'Масові перегляди', Settings: 'Налаштування', Priming: 'Праймінг', Messages: 'Повідомлення',
}
// Розділи без реалізації: показуються як «Недоступно» з поясненням і переходом до наявних функцій.
const unavailablePages = {
  'Neuro Chatting': { text: 'Автоматичні AI-відповіді в чатах окремим модулем не реалізовано.', related: [['Neuro Commenting', 'AI-коментування'], ['Campaigns', 'Нейродіалоги в розсилках']] },
  Neurodialogs: { text: 'Окремий модуль AI-діалогів не реалізовано. Сценарії відповідей на звернення налаштовуються в розсилках, а звернення обробляються в кандидатах.', related: [['Campaigns', 'Нейродіалоги в розсилках'], ['Кандидати', 'Кандидати']] },
  'DM Mailings': { text: 'Особисті розсилки не реалізовано: GramGPT не надсилає масових приватних повідомлень. Добровільні вхідні звернення обробляються в розділі «Кандидати».', related: [['Кандидати', 'Кандидати']] },
  'Mass Reactions': { text: 'Масові реакції не реалізовано. Жодних реакцій від імені акаунтів не виконується.', related: [] },
  'Mass Looking': { text: 'Масові перегляди не реалізовано. Жодних переглядів від імені акаунтів не виконується.', related: [] },
  'AI Assistant': { text: 'AI-помічник ще не реалізовано. AI-функції доступні в коментуванні та підготовці вакансій.', related: [['Neuro Commenting', 'AI-коментування'], ['Вакансії', 'Вакансії']] },
  'Activity Monitor': { text: 'Окремий моніторинг активності ще не реалізовано. Стан акаунтів, черги й завдань показують головна сторінка та менеджер завдань.', related: [['Dashboard', 'Головна'], ['Task Manager', 'Менеджер завдань']] },
}
const parserTabs = [['groups', 'Пошук груп'], ['authors', 'Автори повідомлень']]

// Вкладки розділу «Парсер»: обидві лишаються змонтованими, тому пошук, фільтри й результати не губляться.
function ParserTabs() {
  const [tab, setTab] = useState(() => localStorage.getItem('gramgpt_parser_tab') === 'authors' ? 'authors' : 'groups')
  const [opened, setOpened] = useState(() => new Set([tab]))
  useEffect(() => { localStorage.setItem('gramgpt_parser_tab', tab) }, [tab])
  return <>
    <div role="tablist" aria-label="Розділи парсера" className="mb-4 flex flex-wrap gap-2">
      {parserTabs.map(([key, label]) => <ActionButton key={key} type="button" role="tab" aria-selected={tab === key}
        onClick={() => { setTab(key); setOpened(previous => new Set([...previous, key])) }}
        className={`rounded-lg border px-3 py-1.5 text-sm ${tab === key ? 'border-[#a3ff12]/50 bg-[#a3ff12]/10 text-[#a3ff12]' : 'border-white/15 text-white hover:bg-white/10'}`}>{label}</ActionButton>)}
    </div>
    <div role="tabpanel" hidden={tab !== 'groups'} aria-label="Пошук груп">
      <Suspense fallback={<p role="status" className="text-sm text-gray-400">Завантаження парсера…</p>}>
        <GroupSearchPage apiUrl={API_URL} />
      </Suspense>
    </div>
    {opened.has('authors') && <div role="tabpanel" hidden={tab !== 'authors'} aria-label="Автори повідомлень">
      <Suspense fallback={<p role="status" className="text-sm text-gray-400">Завантаження авторів повідомлень…</p>}>
        <MessageAuthorsPage apiUrl={API_URL} />
      </Suspense>
    </div>}
  </>
}

const legacyActivityLabels = { group_added: 'Додано групу', success: 'Успішно', error: 'Помилка', draft: 'Чернетка' }

function Sidebar({ active, setActive, mobileOpen, setMobileOpen }) {
  return (
    <>
      {mobileOpen && (
        <div
          className="fixed inset-0 z-40 bg-black/70 lg:hidden"
          onClick={() => setMobileOpen(false)}
        />
      )}

      <aside className={`fixed inset-y-0 left-0 z-50 flex w-64 flex-col border-r border-white/[0.06] bg-[#0d100e] transition-transform lg:static lg:translate-x-0 ${
        mobileOpen ? 'translate-x-0' : '-translate-x-full'
      }`}>
        <div className="flex h-[76px] items-center justify-between border-b border-white/[0.06] px-6">
          <div className="flex items-center gap-3">
            <div className="flex h-9 w-9 items-center justify-center rounded-xl bg-[#a3ff12] text-black">
              <Send size={19} />
            </div>
            <div>
              <div className="text-lg font-bold tracking-tight text-white">
                Gram<span className="text-[#a3ff12]">GPT</span>
              </div>
              <div className="text-[10px] tracking-[2px] text-gray-500">
                ЦЕНТР КЕРУВАННЯ
              </div>
            </div>
          </div>
          <ActionButton
            type="button"
            aria-label="Закрити меню"
            onClick={() => setMobileOpen(false)}
            className="text-gray-500 lg:hidden"
          >
            <X size={20}/>
          </ActionButton>
        </div>

        <div className="flex-1 overflow-y-auto px-4 py-6">
          {navigation.map(group => (
            <div key={group.title} className="mb-7">
              <div className="mb-3 px-3 text-[10px] font-bold tracking-[2px] text-gray-600">
                {group.title}
              </div>
              <div className="space-y-1">
                {group.items.map(item => {
                  const Icon = item.icon
                  const selected = active === item.name

                  return (
                    <ActionButton
                      key={item.name}
                      aria-current={selected ? 'page' : undefined}
                      aria-label={pageLabels[item.name] ?? item.name}
                      title={unavailablePages[item.name] ? 'Розділ ще не реалізовано' : undefined}
                      onClick={() => {
                        setActive(item.name)
                        setMobileOpen(false)
                      }}
                      className={`flex w-full items-center gap-3 rounded-xl px-3 py-3 text-left text-[13px] transition ${
                        selected
                          ? 'bg-[#a3ff12]/10 font-semibold text-[#a3ff12]'
                          : 'text-gray-400 hover:bg-white/[0.04] hover:text-white'
                      }`}
                    >
                      <Icon size={17} className="shrink-0"/>
                      <span className="min-w-0 break-words leading-snug">{pageLabels[item.name] ?? item.name}</span>
                      {unavailablePages[item.name] && <span className="ml-auto shrink-0 rounded border border-white/10 px-1.5 text-[9px] uppercase tracking-wide text-gray-500" title="Розділ ще не реалізовано">скоро</span>}
                      {selected && !unavailablePages[item.name] && (
                        <span className="ml-auto h-1.5 w-1.5 shrink-0 rounded-full bg-[#a3ff12]" aria-hidden="true"/>
                      )}
                    </ActionButton>
                  )
                })}
              </div>
            </div>
          ))}
        </div>

        <div className="border-t border-white/[0.06] p-4">
          <ActionButton
            aria-current={active === 'Settings' ? 'page' : undefined}
            onClick={() => setActive('Settings')}
            className={`flex w-full items-center gap-3 rounded-xl px-3 py-3 text-sm ${
              active === 'Settings'
                ? 'bg-[#a3ff12]/10 text-[#a3ff12]'
                : 'text-gray-400 hover:bg-white/[0.04]'
            }`}
          >
            <Settings size={17}/> {pageLabels.Settings}
          </ActionButton>

          <div className="mt-4 flex items-center gap-3 rounded-xl bg-white/[0.03] p-3">
            <div className="flex h-9 w-9 items-center justify-center rounded-full bg-[#a3ff12]/15 text-sm font-bold text-[#a3ff12]">
              G
            </div>
            <div className="min-w-0 flex-1">
              <div className="text-xs font-semibold text-white">Локальний простір</div>
              <div className="text-[10px] text-gray-500">Персональна версія</div>
            </div>
            <div className="h-2 w-2 rounded-full bg-[#a3ff12]"/>
          </div>
        </div>
      </aside>
    </>
  )
}

function StatCard({ title, value, change, icon: Icon, positive = true, note }) {
  return (
    <div className="rounded-2xl border border-white/[0.07] bg-[#111512] p-5 transition hover:border-[#a3ff12]/25">
      <div className="flex items-center justify-between">
        <span className="text-xs font-medium text-gray-400">{title}</span>
        <div className="rounded-xl bg-[#a3ff12]/10 p-2.5 text-[#a3ff12]">
          <Icon size={18}/>
        </div>
      </div>
      <div className="mt-5 flex items-end justify-between gap-2">
        <div className="text-3xl font-bold tracking-tight text-white">{value}</div>
        {change && (
          <span className={`flex items-center gap-1 rounded-lg px-2 py-1 text-[10px] font-semibold ${
            positive ? 'bg-[#a3ff12]/10 text-[#a3ff12]' : 'bg-red-400/10 text-red-400'
          }`}>
            {positive ? <ArrowUpRight size={12}/> : <ArrowDownRight size={12}/>}
            {change}
          </span>
        )}
      </div>
      <div className="mt-2 text-[11px] text-gray-600">{note}</div>
    </div>
  )
}

function Dashboard({ apiData, apiStatus, setActive }) {
  return (
    <div className="space-y-6">
      <AccountDashboard apiUrl={API_URL} navigate={setActive} />
      <div className="grid gap-4 sm:grid-cols-2 xl:grid-cols-4">
        <StatCard title="Акаунти Telegram" value={apiData?.accounts ?? '—'} icon={Users} note="Збережено локально" />
        <StatCard title="Активні плани публікацій" value={apiData?.active_campaigns ?? '—'} icon={Send} note="Заплановані та в роботі" />
        <StatCard title="Опубліковані оголошення" value={apiData?.messages_sent ?? '—'} icon={MessageSquare} note="Підтверджені публікації" />
        <StatCard title="Вхідні звернення" value={apiData?.leads ?? '—'} icon={Target} note="У межах строку зберігання" />
      </div>

      <div className="grid gap-5 xl:grid-cols-3">
        <div className="rounded-2xl border border-white/[0.07] bg-[#111512] p-5 xl:col-span-2">
          <div className="flex flex-wrap items-center justify-between gap-3">
            <div>
              <h3 className="font-semibold text-white">Огляд активності</h3>
              <p className="mt-1 text-xs text-gray-500">Останні 7 днів</p>
            </div>
            <div className="flex gap-4 text-[11px] text-gray-400">
              <span className="flex items-center gap-2"><i className="h-2 w-2 rounded-full bg-[#a3ff12]"/> Публікації</span>
              <span className="flex items-center gap-2"><i className="h-2 w-2 rounded-full bg-[#547a37]"/> Звернення</span>
            </div>
          </div>
          <div className="mt-6 h-[260px]">
            <Suspense fallback={null}>
              <DashboardChart data={apiData?.activity ?? []}/>
            </Suspense>
          </div>
        </div>

        <div className="rounded-2xl border border-white/[0.07] bg-[#111512] p-5">
          <h3 className="font-semibold text-white">Стан системи</h3>
          <div className="mt-6 space-y-5">
            {[
              { label: 'API', status: apiStatus ? 'Підключено' : 'Немає зв’язку', icon: Server, ok: apiStatus },
              { label: 'SQLite', status: apiStatus ? 'Доступна' : 'Очікує відповіді API', icon: Globe, ok: apiStatus },
              { label: 'Акаунти зі зв’язком (без урахування антиспам-статусу)', status: apiData?.available_accounts ?? '—', icon: Send, ok: apiData?.available_accounts > 0 },
            ].map(item => {
              const Icon = item.icon
              return (
                <div key={item.label} className="flex items-center gap-3">
                  <div className="rounded-lg bg-white/[0.04] p-2 text-gray-400"><Icon size={16}/></div>
                  <div className="flex-1">
                    <div className="text-xs font-medium text-white">{item.label}</div>
                    <div className="mt-1 text-[10px] text-gray-500">{item.status}</div>
                  </div>
                  <div className={`h-2 w-2 rounded-full ${item.ok ? 'bg-[#a3ff12]' : 'bg-gray-600'}`}/>
                </div>
              )
            })}
          </div>
          <div className="mt-7 rounded-xl border border-[#a3ff12]/10 bg-[#a3ff12]/[0.04] p-3">
            <div className="flex items-center gap-2 text-xs font-semibold text-[#a3ff12]"><ShieldCheck size={15}/> Локальне середовище</div>
            <p className="mt-2 text-[11px] leading-relaxed text-gray-500">Робочий простір працює на цьому комп’ютері.</p>
          </div>
        </div>
      </div>

      <div className="grid gap-5 lg:grid-cols-2">
        <div className="rounded-2xl border border-white/[0.07] bg-[#111512] p-5">
          <div className="flex items-center justify-between">
            <h3 className="font-semibold text-white">Швидкий доступ</h3>
            <Zap size={17} className="text-[#a3ff12]"/>
          </div>
          <div className="mt-4 grid grid-cols-2 gap-3">
            {[
              { label: 'Акаунти', icon: Plus, page: 'Accounts' },
              { label: 'Каталог чатів', icon: Search, page: 'Channels & Chats' },
              { label: 'Вакансії', icon: Target, page: 'Вакансії' },
              { label: 'Кандидати', icon: Users, page: 'Кандидати' },
            ].map(action => {
              const Icon = action.icon
              return (
                <ActionButton
                  key={action.label}
                  onClick={() => setActive(action.page)}
                  className="flex items-center gap-3 rounded-xl border border-white/[0.06] bg-white/[0.02] p-4 text-left text-xs text-gray-300 transition hover:border-[#a3ff12]/30 hover:bg-[#a3ff12]/[0.04]"
                >
                  <Icon size={17} className="text-[#a3ff12]"/>{action.label}
                </ActionButton>
              )
            })}
          </div>
        </div>
        <div className="rounded-2xl border border-white/[0.07] bg-[#111512] p-5">
          <div className="flex items-center justify-between">
            <h3 className="font-semibold text-white">Останні завдання</h3>
            <Clock size={17} className="text-gray-500"/>
          </div>
          {apiData?.recent_activity?.length > 0 ? (
            <ul className="mt-4 divide-y divide-white/10">
              {apiData.recent_activity.map(item => <li key={`${item.task_id}-${item.attempt}`} className="flex justify-between gap-3 py-2 text-xs">
                <span>{coordinatorTaskTypes[item.task_type]} · {coordinatorTaskStates[item.status]}</span>
                <time className="text-gray-400" dateTime={item.occurred_at}>{localDate(item.occurred_at)}</time>
              </li>)}
            </ul>
          ) : <p className="mt-5 text-sm text-gray-400">{apiStatus ? 'Завершених спроб поки немає.' : 'Локальна статистика недоступна.'}</p>}
        </div>
      </div>
    </div>
  )
}


const accountRoleOptions = [
  ['monitoring', 'Моніторинг'],
  ['recruiting', 'Рекрутинг'],
  ['none', 'Без ролі'],
]

function AccountRoleOptions() {
  return accountRoleOptions.map(([value, label]) => <option key={value} value={value}>{label}</option>)
}

const availabilityLabels = {
  unknown: 'Ще не перевірено',
  available: 'Сесія активна',
  unauthorized: 'Авторизацію втрачено',
  unavailable: 'Тимчасово недоступний',
}

const chatTypeLabels = {
  channel: 'Канал', supergroup: 'Супергрупа', group: 'Група', private: 'Приватний чат',
}
const chatRightLabels = {
  can_read: 'Читання', can_send_text: 'Надсилання тексту', can_post: 'Публікація',
  is_admin: 'Адміністратор', is_creator: 'Власник', can_delete_messages: 'Видалення повідомлень',
}
const localDate = value => value ? new Intl.DateTimeFormat('uk', {
  dateStyle: 'short', timeStyle: 'short',
}).format(new Date(value)) : '—'

function ChatRights({ rights }) {
  return rights && (
    <dl className="mt-1 grid grid-cols-2 gap-x-3 text-xs">
      {Object.entries(chatRightLabels).filter(([key]) => Object.hasOwn(rights, key)).map(([key, label]) => (
        <div key={key} className="contents">
          <dt>{label}</dt><dd>{rights[key] == null ? 'Невідомо' : rights[key] ? 'Так' : 'Ні'}</dd>
        </div>
      ))}
    </dl>
  )
}

function AccountSyncSchedule({ accountId, canSync }) {
  const [form, setForm] = useState(null)
  const [stored, setStored] = useState(null)
  const [nextRun, setNextRun] = useState(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const route = `${API_URL}/api/accounts/${accountId}/sync-schedule`
  const intervalError = form && !isPositiveInteger(form.interval, { max: 10080 })
    ? 'Інтервал має бути цілим числом від 1 до 10080 хвилин.' : ''
  const errors = intervalError ? { interval: intervalError } : {}

  useEffect(() => {
    const controller = new AbortController()
    async function load() {
      try {
        const response = await fetch(route, { signal: controller.signal })
        if (!response.ok) throw new Error()
        const schedule = await response.json()
        if (controller.signal.aborted) return
        const loaded = { enabled: schedule?.enabled ?? false, interval: schedule ? schedule.interval_seconds / 60 : 60 }
        setForm(loaded)
        setStored(loaded)
        setNextRun(schedule?.next_run_at ?? null)
      } catch {
        if (!controller.signal.aborted) setError('Не вдалося завантажити розклад.')
      }
    }
    load()
    return () => controller.abort()
  }, [route])

  async function persist(value) {
    const response = await fetch(route, {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ enabled: value.enabled, interval_minutes: Number(value.interval) }),
    })
    if (!response.ok) throw new Error('Не вдалося зберегти розклад.')
    const schedule = await response.json()
    setNextRun(schedule.next_run_at)
    setStored(value)
    return schedule
  }

  // Зміна інтервалу зберігається автоматично; увімкнення планової синхронізації — лише кнопкою.
  const autosave = useAutosave(form, persist, {
    enabled: Boolean(form && stored),
    blocked: intervalError || (form?.enabled && !stored?.enabled
      ? 'увімкнення розкладу запускає автоматичну синхронізацію, підтвердіть його кнопкою «Зберегти розклад».' : ''),
  })

  async function save(event) {
    event.preventDefault()
    if (intervalError) {
      focusFirstInvalid(event.currentTarget)
      return failedAction(intervalError)
    }
    setBusy(true)
    setError('')
    try {
      await persist(form)
      autosave.markSaved(form)
    } catch {
      setError('Не вдалося зберегти розклад.')
      return failedAction('Не вдалося зберегти розклад.')
    } finally {
      setBusy(false)
    }
  }

  return (
    <div className="space-y-2 border-t border-white/10 pt-4">
      <h3 className="flex flex-wrap items-center gap-2 text-sm font-medium text-white">Планова синхронізація
        <SaveState state={autosave.state} savedAt={autosave.savedAt} error={autosave.error} /></h3>
      {form && <ActionForm onSubmit={save} noValidate className="flex flex-wrap items-end gap-3 text-sm text-gray-300">
        <label className="flex items-center gap-2 py-2">
          <input type="checkbox" checked={form.enabled} disabled={busy || (!canSync && !form.enabled)}
            title={!canSync && !form.enabled ? 'Акаунт не підключено, вимкнено або він очікує повтору після обмеження Telegram.' : undefined}
            onChange={event => setForm({ ...form, enabled: event.target.checked })} className="accent-[#a3ff12]" />
          Увімкнути розклад
        </label>
        <label className="grid gap-1">
          Інтервал у хвилинах
          <input type="number" min="1" max="10080" step="1" required value={form.interval} disabled={busy}
            {...fieldProps(errors, 'interval', `sync-${accountId}`)}
            onChange={event => setForm({ ...form, interval: event.target.value })}
            className="w-40 rounded-lg border border-white/10 bg-black/20 px-3 py-2 text-white" />
          <FieldError errors={errors} field="interval" prefix={`sync-${accountId}`} />
        </label>
        <ActionButton type="submit" disabled={busy || (form.enabled && !canSync)}
          disabledReason={why([
            [busy, 'Розклад зберігається.'],
            [form.enabled && !canSync, 'Акаунт не підключено, вимкнено або він очікує повтору після обмеження Telegram.'],
          ])}
          className="rounded-lg bg-[#a3ff12] px-3 py-2 font-semibold text-black disabled:opacity-40">
          Зберегти розклад
        </ActionButton>
      </ActionForm>}
      {form?.enabled && nextRun && <p className="text-xs text-gray-400">Наступний запуск {localDate(nextRun)}</p>}
      {error && <p role="alert" className="text-sm text-red-300">{error}</p>}
    </div>
  )
}

function AccountChatsPanel({ account, onClose }) {
  const [snapshot, setSnapshot] = useState(null)
  const [syncing, setSyncing] = useState(false)
  const [error, setError] = useState('')
  const route = `${API_URL}/api/accounts/${account.id}/chats`
  const canSync = account.status === 'connected' && account.enabled !== false && !account.retry_at

  useEffect(() => {
    const controller = new AbortController()
    async function readSnapshot() {
      try {
        const response = await fetch(route, { signal: controller.signal })
        if (!response.ok) throw new Error()
        setSnapshot(await response.json())
      } catch {
        if (!controller.signal.aborted) setError('Не вдалося завантажити збережені чати.')
      }
    }
    readSnapshot()
    return () => controller.abort()
  }, [route])

  async function sync() {
    setSyncing(true)
    setError('')
    try {
      const response = await fetch(`${route}/sync`, { method: 'POST' })
      if (!response.ok) {
        const messages = {
          409: 'Перевірте активність, авторизацію й обмеження акаунта.',
          429: 'Telegram тимчасово обмежив запити.',
          504: 'Час очікування Telegram вичерпано.',
        }
        throw new Error(messages[response.status] ?? 'Не вдалося синхронізувати чати.')
      }
      setSnapshot(await response.json())
    } catch (error) {
      setError(uiError(error.message))
      return failedAction(error)
    } finally {
      setSyncing(false)
    }
  }

  return (
    <Section title={`Чати акаунта ${account.name}`} badge={
      <ActionButton type="button" aria-label="Закрити список чатів" onClick={onClose} className="text-gray-400 hover:text-white">
        <X size={18} />
      </ActionButton>
    }>
      <div className="flex flex-wrap items-center gap-3 text-sm text-gray-300">
        <ActionButton type="button" disabled={!canSync || syncing || (!snapshot && !error)} onClick={sync}
          className="rounded-xl bg-[#a3ff12] px-3 py-2 font-semibold text-black disabled:opacity-40">
          {syncing ? 'Синхронізація…' : 'Синхронізувати чати'}
        </ActionButton>
        <span>Остання синхронізація {localDate(snapshot?.last_synced_at)}</span>
      </div>
      {!canSync && <p className="text-sm text-gray-400">Синхронізація потребує підключеного акаунта без чинного обмеження.</p>}
      {!snapshot && !error && !syncing && <p role="status" className="text-sm text-gray-400">Завантаження збережених чатів…</p>}
      {error && <p role="alert" className="text-sm text-red-300">{error}</p>}
      {snapshot?.chats.length === 0 && <p className="text-sm text-gray-400">Збережених чатів поки немає.</p>}
      <ul className="divide-y divide-white/10">
        {snapshot?.chats.map(chat => (
          <li key={chat.telegram_chat_id} className="flex flex-wrap items-start justify-between gap-3 py-3 text-sm text-gray-300">
            <div>
              <p className="font-medium text-white">{chat.title}</p>
              <p className="text-xs text-gray-400">{chat.username ? `@${chat.username} · ` : ''}{chatTypeLabels[chat.chat_type] ?? chat.chat_type} · {chat.telegram_chat_id}</p>
            </div>
            <div>
              <p className={chat.active ? 'text-green-300' : 'text-gray-400'}>{chat.active ? 'Доступний' : 'Доступ втрачено'}</p>
              <p className="text-xs text-gray-400">Востаннє доступний {localDate(chat.last_seen_at)}</p>
              <ChatRights rights={chat.rights} />
            </div>
          </li>
        ))}
      </ul>
      <AccountSyncSchedule accountId={account.id} canSync={canSync} />
    </Section>
  )
}

function sourceLineErrors(input) {
  return input.replace(/\r/g, '').split('\n').map((line, index) => [line.trim(), index + 1])
    .filter(([line]) => line && (/\s/.test(line) || line.length > 200 || !/[A-Za-z0-9]/.test(line)))
    .map(([, number]) => number)
}

function SourceImportPanel({ chats, importPath = '/api/chat-sources/import', paginated = false, compact = false }) {
  const [input, setInput, inputDraft] = useDraftState(`sources.import.${importPath}`, '')
  const invalidLines = sourceLineErrors(input)
  const lineCount = input.replace(/\r/g, '').split('\n').filter(line => line.trim()).length
  const importErrors = validate([
    ['entries', lineCount > 500, `Зменште список до 500 рядків (зараз ${lineCount}).`],
    ['entries', invalidLines.length > 0, `Рядки ${invalidLines.slice(0, 10).join(', ')}${invalidLines.length > 10 ? '…' : ''} не схожі на @username, посилання t.me або Telegram ID.`],
  ])
  const [references, setReferences] = useState(null)
  const [result, setResult] = useState(null)
  const [error, setError] = useState('')
  const [saving, setSaving] = useState(false)
  const [page, setPage] = useState(0)
  const pageSize = 24
  const route = `${API_URL}/api/chat-sources${paginated ? `?limit=${pageSize + 1}&offset=${page * pageSize}` : ''}`
  const synchronized = new Set((chats ?? []).flatMap(chat => [
    String(chat.telegram_chat_id), chat.username && `@${chat.username.toLowerCase()}`,
  ]))

  useEffect(() => {
    const controller = new AbortController()
    async function load() {
      try {
        const response = await fetch(route, { signal: controller.signal })
        if (!response.ok) throw new Error()
        const data = await response.json()
        if (!controller.signal.aborted) setReferences(data)
      } catch {
        if (!controller.signal.aborted) setError('Не вдалося завантажити імпортовані джерела.')
      }
    }
    load()
    return () => controller.abort()
  }, [route])

  async function submit(event) {
    event.preventDefault()
    if (saving) return cancelledAction
    const entries = input.replace(/\r/g, '').split('\n')
    setResult(null)
    if (hasErrors(importErrors)) {
      focusFirstInvalid(event.currentTarget)
      return failedAction(summary(importErrors))
    }
    setError('')
    setSaving(true)
    try {
      const response = await fetch(`${API_URL}${importPath}`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ entries }),
      })
      if (!response.ok) throw new Error('Не вдалося імпортувати джерела.')
      setResult(await response.json())
      inputDraft.clear('')
      if (paginated && page > 0) {
        setPage(0)
        return
      }
      const refreshed = await fetch(route)
      if (!refreshed.ok) throw new Error('Не вдалося оновити список імпортованих джерел.')
      setReferences(await refreshed.json())
    } catch (error) {
      setError(uiError(error.message))
      return failedAction(error)
    } finally {
      setSaving(false)
    }
  }

  const content = <>
      <ActionForm onSubmit={submit} className={compact ? 'mailing-import' : 'space-y-3'}>
        <label htmlFor="source-import" className={compact ? 'sr-only' : 'block text-sm text-gray-300'}>
          Ім’я користувача, публічне посилання t.me або Telegram ID. По одному джерелу на рядок.
        </label>
        <textarea id="source-import" value={input} onChange={event => setInput(event.target.value)}
          {...fieldProps(importErrors, 'entries', 'source-import')}
          rows={compact ? 2 : 4} placeholder={compact ? '@username, t.me/посилання або ID · по одному на рядок' : undefined}
          className="w-full rounded-xl border border-white/10 bg-black/20 p-3 text-sm text-white" />
        <FieldError errors={importErrors} field="entries" prefix="source-import" />
        {!compact && <SaveState state={inputDraft.state} savedAt={inputDraft.savedAt} error={inputDraft.error} />}
        <ActionButton type="submit" disabled={saving || (!references && !error) || !input.trim()} disabledReason={why([[saving, 'Імпорт уже виконується.'], [!input.trim(), 'Вставте хоча б один @username, посилання t.me або Telegram ID.'], [!references && !error, 'Зачекайте: завантажується список уже імпортованих джерел.']])}
          className="rounded-xl bg-[#a3ff12] px-3 py-2 text-sm font-semibold text-black disabled:opacity-40">
          {saving ? 'Імпорт…' : compact ? 'Додати' : 'Імпортувати'}
        </ActionButton>
      </ActionForm>
      {result && <p role="status" className="text-sm text-gray-300">
        Додано {result.added}. Дублікатів {result.duplicates}.
        {result.invalid_rows.length > 0 && ` Перевірте рядки ${result.invalid_rows.join(', ')}.`}
      </p>}
      {error && <p role="alert" className="text-sm text-red-300">{error}</p>}
      {references?.length > 0 && <ul className="flex flex-wrap gap-2 text-sm text-gray-300">
        {(paginated ? references.slice(0, pageSize) : references).map(reference => <li key={reference} className="rounded-lg bg-white/5 px-2 py-1">
          {reference} · {synchronized.has(reference) ? 'Є в каталозі' : paginated ? 'Перевірте в каталозі' : 'Очікує синхронізації акаунта'}
        </li>)}
      </ul>}
      {paginated && (page > 0 || (references?.length ?? 0) > pageSize) && <div className="flex gap-3 text-sm">
        <ActionButton type="button" disabled={!page} onClick={() => setPage(value => value - 1)}>Попередня</ActionButton>
        <span>Сторінка {page + 1}</span>
        <ActionButton type="button" disabled={(references?.length ?? 0) <= pageSize} onClick={() => setPage(value => value + 1)}>
          Наступна
        </ActionButton>
      </div>}
  </>
  return compact ? content : <Section title="Імпорт джерел">{content}</Section>
}

const sourceOperations = [
  ['monitoring', 'Моніторинг'],
  ['ai_analysis', 'AI-аналіз'],
  ['recruiting_publication', 'Рекрутингова публікація'],
]

function SourcePermissions({ chat }) {
  const [permissions, setPermissions] = useState(chat.permissions)
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState(false)

  async function update(operation, allowed) {
    setSaving(true)
    setError(false)
    try {
      const response = await fetch(`${API_URL}/api/chats/${chat.telegram_chat_id}/permissions/${operation}`, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ allowed }),
      })
      if (!response.ok) throw new Error()
      setPermissions(current => ({ ...current, [operation]: allowed }))
    } catch {
      setError(true)
      return failedAction('Не вдалося зберегти дозвіл.')
    } finally {
      setSaving(false)
    }
  }

  return (
    <fieldset className="mt-3 space-y-1 text-xs font-normal text-gray-300" disabled={saving}>
      <legend className="text-gray-400">Дозволи для завдань каталогу</legend>
      {sourceOperations.map(([operation, label]) => (
        <label key={operation} className="flex items-center gap-2">
          <input type="checkbox" checked={permissions[operation]}
            onChange={event => update(operation, event.target.checked)} className="accent-[#a3ff12]" />
          {label}
        </label>
      ))}
      {error && <p role="alert" className="text-red-300">Не вдалося зберегти дозвіл.</p>}
    </fieldset>
  )
}

function ChatCatalogPage() {
  const [chats, setChats] = useState(null)
  const [error, setError] = useState(false)

  useEffect(() => {
    const controller = new AbortController()
    async function load() {
      try {
        const response = await fetch(`${API_URL}/api/chats`, { signal: controller.signal })
        if (!response.ok) throw new Error()
        const catalog = await response.json()
        if (!controller.signal.aborted) setChats(catalog)
      } catch {
        if (!controller.signal.aborted) setError(true)
      }
    }
    load()
    return () => controller.abort()
  }, [])

  return (
    <div className="space-y-4">
    <Section title="Каталог чатів">
      {error && <p role="alert" className="text-sm text-red-300">Не вдалося завантажити каталог чатів.</p>}
      {!error && chats === null && <p role="status" className="text-sm text-gray-400">Завантаження каталогу…</p>}
      {chats?.length === 0 && <p className="text-sm text-gray-400">Каталог порожній. Синхронізуйте чати на сторінці акаунтів.</p>}
      {chats?.length > 0 && (
        <div className="overflow-x-auto">
          <table className="w-full text-left text-sm text-gray-300">
            <thead className="border-b border-white/10 text-xs text-gray-400">
              <tr>
                {['Чат', 'Тип джерела', 'Акаунт', 'Доступ', 'Права Telegram', 'Остання синхронізація'].map(label => (
                  <th key={label} scope="col" className="px-3 py-2">{label}</th>
                ))}
              </tr>
            </thead>
            {chats.map(chat => (
              <tbody key={chat.telegram_chat_id} className="border-b border-white/10">
                <tr>
                  <th scope="rowgroup" rowSpan={chat.accounts.length + 1} className="px-3 py-2 align-top text-white">
                    {chat.title}
                    <span className="block text-xs font-normal text-gray-400">
                      {chat.username ? `@${chat.username} · ` : ''}{chat.telegram_chat_id}
                    </span>
                    <SourcePermissions chat={chat} />
                  </th>
                  <td rowSpan={chat.accounts.length + 1} className="px-3 py-2 align-top">{chatTypeLabels[chat.chat_type] ?? chat.chat_type}</td>
                  {chat.accounts.length === 0 && <td colSpan={4} className="px-3 py-2">Немає пов’язаних акаунтів</td>}
                </tr>
                {chat.accounts.map(account => (
                  <tr key={account.account_id}>
                    <td className="px-3 py-2">
                      {account.name}
                      <span className="block text-xs text-gray-400">
                        {accountRoleOptions.find(([role]) => role === (account.role ?? 'none'))?.[1]}
                        {account.enabled ? '' : ' · Вимкнено'}
                        {account.status === 'connected' ? '' : ' · Не підключено'}
                      </span>
                    </td>
                    <td className={`px-3 py-2 ${account.available ? 'text-green-300' : 'text-gray-400'}`}>
                      {account.available ? 'Доступний' : account.active ? 'Недоступний для акаунта' : 'Доступ втрачено'}
                    </td>
                    <td className="px-3 py-2">{account.rights ? <ChatRights rights={account.rights} /> : '—'}</td>
                    <td className="px-3 py-2">{localDate(account.last_synced_at)}</td>
                  </tr>
                ))}
              </tbody>
            ))}
          </table>
        </div>
      )}
    </Section>
    <SourceImportPanel chats={chats} />
    </div>
  )
}

// Фільтри списку акаунтів живуть лише до перезавантаження сторінки: після перезапуску GramGPT
// список завжди відкривається з усіма акаунтами, а збережений раніше фільтр не приховує нові записи.
const accountFilters = { role: 'all', activity: 'all', antispam: 'all', folder: 'all' }

function useAccountFilter(key) {
  const [value, setValue] = useState(accountFilters[key])
  const update = next => { accountFilters[key] = next; setValue(next) }
  return [value, update]
}

function AccountsPage() {
  const [accounts, setAccounts] = useState([])
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState('')
  const [modalOpen, setModalOpen] = useState(false)
  const [newAccount, setNewAccount, accountDraft] = useDraftState('accounts.new', { name: '', phone: '' })
  const { name, phone } = newAccount
  const setName = value => setNewAccount(current => ({ ...current, name: value }))
  const setPhone = value => setNewAccount(current => ({ ...current, phone: value }))
  const [accountErrors, setAccountErrors] = useState({})
  const [saving, setSaving] = useState(false)
  const [selectedIds, setSelectedIds] = useState([])
  const [roleFilter, setRoleFilter] = useAccountFilter('role')
  const [activityFilter, setActivityFilter] = useAccountFilter('activity')
  const [statusFilter, setStatusFilter] = useAccountFilter('antispam')
  const [folder, setFolder] = useAccountFilter('folder')
  // Акаунти, видалення яких ще можна скасувати: їх не повертає звірка зі станом бази.
  const pendingDeletes = useRef(new Set())
  const syncedDirectory = useRef('')
  // Масове оформлення має власний вибір акаунтів і не змінює вибір таблиці нижче.
  const [profilesOpen, setProfilesOpen] = useState(false)
  const [statusAccountId, setStatusAccountId] = useState(null)
  const directory = useAccountDirectory()
  const [bulkRole, setBulkRole] = useState('')
  const [editingAccounts, setEditingAccounts] = useState(false)
  const [chatAccountId, setChatAccountId] = useState(null)

  // Telegram authorization
  const [authAccount, setAuthAccount] = useState(null)
  const [authStep, setAuthStep] = useState('')
  const [authCode, setAuthCode] = useState('')
  const [authPassword, setAuthPassword] = useState('')
  const [authLoading, setAuthLoading] = useState(false)
  const [authError, setAuthError] = useState('')

  async function loadAccounts() {
    setLoading(true)
    setError('')

    try {
      const response = await fetch(`${API_URL}/api/accounts`)
      if (!response.ok) throw new Error('Не вдалося завантажити акаунти')

      const data = await response.json()
      setAccounts(data)
      setSelectedIds(current => current.filter(id => data.some(account => account.id === id)))
      return true
    } catch (err) {
      setError(uiError(err.message, 'Помилка з’єднання з API'))
      return false
    } finally {
      setLoading(false)
    }
  }

  useEffect(() => {
    queueMicrotask(loadAccounts)
  }, [])

  // Потік статусів відстежує таблицю акаунтів: якщо акаунт додано, видалено або вимкнено поза цією
  // сторінкою (інша вкладка, інший модуль), список перечитується з бази без ручного оновлення.
  const directoryKey = directory.loaded
    ? [...directory.statuses.values()].map(row => `${row.id}:${row.enabled}`).sort().join(',') : ''
  useEffect(() => {
    if (!directoryKey || loading || syncedDirectory.current === directoryKey) return
    const skip = pendingDeletes.current
    const listed = new Map(accounts.filter(account => !skip.has(account.id)).map(account => [account.id, account]))
    const rows = [...directory.statuses.values()].filter(row => !skip.has(row.id))
    const stale = rows.length !== listed.size
      || rows.some(row => !listed.has(row.id) || (listed.get(row.id).enabled !== false) !== (row.enabled !== false))
    syncedDirectory.current = directoryKey
    if (stale) queueMicrotask(loadAccounts)
  }, [directoryKey, loading, accounts, directory.statuses])

  function resetFilters() {
    setRoleFilter('all')
    setActivityFilter('all')
    setStatusFilter('all')
    setFolder('all')
    setSelectedIds([])
  }

  async function updateAccounts(path, body) {
    setEditingAccounts(true)
    setError('')
    try {
      const response = await fetch(`${API_URL}/api/accounts${path}`, {
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
      })
      const result = await response.json().catch(() => null)
      if (response.status === 409) {
        const refreshed = await loadAccounts()
        setError(refreshed
          ? 'Конфлікт призначення: роль уже змінилася. Список оновлено.'
          : 'Конфлікт призначення: не вдалося оновити список. Спробуйте оновити його вручну.')
        return false
      }
      if (!response.ok) {
        const detail = result?.detail
        const message = typeof detail === 'string' ? uiError(detail)
          : detail?.missing_account_ids ? `Акаунти не знайдено: ${detail.missing_account_ids.join(', ')}`
          : Array.isArray(detail) ? uiError(detail) : ''
        throw new Error(message || `Не вдалося змінити акаунти (HTTP ${response.status}).`)
      }
      const changed = new Map((Array.isArray(result) ? result : [result]).map(account => [account.id, account]))
      setAccounts(current => current.map(account => ({ ...account, ...changed.get(account.id) })))
      return true
    } catch (err) {
      setError(uiError(err.message, 'Помилка з’єднання з API.'))
      return false
    } finally {
      setEditingAccounts(false)
    }
  }

  async function checkAvailability(id) {
    setEditingAccounts(true)
    setError('')
    try {
      const response = await fetch(`${API_URL}/api/accounts/${id}/check`, { method: 'POST' })
      if (!response.ok) throw new Error()
      const availability = await response.json()
      setAccounts(current => current.map(account => account.id === id ? { ...account, availability } : account))
    } catch {
      setError('Не вдалося перевірити доступність акаунта.')
      return failedAction('Не вдалося перевірити доступність акаунта.')
    } finally {
      setEditingAccounts(false)
    }
  }

  async function applyBulkRole() {
    const roles = new Set(accounts.filter(account => selectedIds.includes(account.id)).map(account => account.role ?? null))
    const body = { account_ids: selectedIds, role: bulkRole === 'none' ? null : bulkRole }
    if (roles.size === 1) body.expected_role = roles.values().next().value
    if (await updateAccounts('/roles', body)) setBulkRole('')
    else return failedAction('Не вдалося призначити роль вибраним акаунтам.')
  }

  async function addAccount(event) {
    event.preventDefault()
    const errors = validate([
      ['name', !name.trim(), 'Вкажіть назву акаунта.'],
      ['name', name.trim().length > 100, 'Назва має містити не більше 100 символів.'],
      ['phone', !phone.trim(), 'Вкажіть номер телефону.'],
      ['phone', phone.trim() && !isPhone(phone), 'Номер має містити від 8 до 20 цифр, наприклад +48123456789.'],
    ])
    setAccountErrors(errors)
    if (hasErrors(errors)) {
      focusFirstInvalid(event.currentTarget)
      return failedAction(summary(errors))
    }
    setSaving(true)
    setError('')

    try {
      const response = await fetch(`${API_URL}/api/accounts`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          name: name.trim(),
          phone: phone.trim()
        })
      })

      const data = await response.json()

      if (!response.ok) {
        throw new Error(uiError(data.detail, 'Не вдалося додати акаунт'))
      }

      accountDraft.clear({ name: '', phone: '' })
      setModalOpen(false)
      // Новий акаунт ще не має папки й перевіреного статусу: активні фільтри не повинні його приховати.
      resetFilters()
      await loadAccounts()
      revealCreated(`[data-account-id="${data.id}"]`)
    } catch (err) {
      setError(uiError(err.message, 'Сталася помилка'))
      return failedAction(err)
    } finally {
      setSaving(false)
    }
  }

  function deleteAccount(id) {
    const account = accounts.find(item => item.id === id)
    if (!window.confirm('Видалити цей акаунт із GramGPT? Протягом 7 секунд видалення можна скасувати.')) return cancelledAction
    setError('')
    undoableDelete({
      title: `Акаунт «${account?.name ?? id}» видалено`,
      apply: () => {
        pendingDeletes.current.add(id)
        setAccounts(current => current.filter(item => item.id !== id))
      },
      restore: () => { pendingDeletes.current.delete(id); return loadAccounts() },
      commit: async () => {
        const response = await fetch(`${API_URL}/api/accounts/${id}`, { method: 'DELETE' })
        const data = await response.json().catch(() => ({}))
        if (!response.ok) throw new Error(uiError(data.detail, 'Не вдалося видалити акаунт'))
      },
      done: () => { pendingDeletes.current.delete(id); return loadAccounts() },
    })
  }

  // Request a Telegram login code
  async function connectAccount(account) {
    setAuthAccount(account)
    setAuthStep('connecting')
    setAuthCode('')
    setAuthPassword('')
    setAuthError('')
    setAuthLoading(true)

    try {
      const response = await fetch(
        `${API_URL}/api/accounts/${account.id}/connect`,
        { method: 'POST' }
      )

      const data = await response.json()

      if (!response.ok) {
        throw new Error(uiError(data.detail, 'Не вдалося підключити Telegram'))
      }

      if (data.status === 'code_sent') {
        setAuthStep('code')
      } else if (data.status === 'already_authorized') {
        setAuthStep('success')
        await loadAccounts()
      } else {
        throw new Error('Неочікувана відповідь Telegram')
      }
    } catch (err) {
      setAuthStep('error')
      setAuthError(uiError(err.message, 'Не вдалося підключити Telegram'))
      return failedAction(err)
    } finally {
      setAuthLoading(false)
    }
  }

  // Verify the code received from Telegram
  async function verifyCode(event) {
    event.preventDefault()
    if (!authAccount) return cancelledAction

    setAuthLoading(true)
    setAuthError('')

    try {
      const response = await fetch(
        `${API_URL}/api/accounts/${authAccount.id}/verify`,
        {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ code: authCode.trim() })
        }
      )

      const data = await response.json()

      if (!response.ok) {
        throw new Error(uiError(data.detail, 'Не вдалося перевірити код'))
      }

      if (data.status === 'password_required') {
        setAuthStep('password')
      } else if (data.status === 'authorized') {
        setAuthStep('success')
        setAuthCode('')
        await loadAccounts()
      } else {
        throw new Error('Неочікувана відповідь Telegram')
      }
    } catch (err) {
      setAuthError(uiError(err.message, 'Неправильний код'))
      return failedAction(err)
    } finally {
      setAuthLoading(false)
    }
  }

  // Verify Telegram two-step verification password
  async function verifyPassword(event) {
    event.preventDefault()
    if (!authAccount) return cancelledAction

    setAuthLoading(true)
    setAuthError('')

    try {
      const response = await fetch(
        `${API_URL}/api/accounts/${authAccount.id}/password`,
        {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ password: authPassword })
        }
      )

      const data = await response.json()

      if (!response.ok) {
        throw new Error(uiError(data.detail, 'Не вдалося перевірити пароль'))
      }

      if (data.status === 'authorized') {
        setAuthStep('success')
        setAuthCode('')
        setAuthPassword('')
        await loadAccounts()
      } else {
        throw new Error('Неочікувана відповідь Telegram')
      }
    } catch (err) {
      setAuthError(uiError(err.message, 'Неправильний пароль'))
      return failedAction(err)
    } finally {
      setAuthLoading(false)
    }
  }

  function closeAuthModal() {
    if (authLoading) return

    setAuthAccount(null)
    setAuthStep('')
    setAuthCode('')
    setAuthPassword('')
    setAuthError('')
  }

  const connected = accounts.filter(
    account => account.status === 'connected'
  ).length
  // Папку могли видалити: тоді фільтр за нею не діє і показуються всі акаунти.
  const activeFolder = folder === 'all' || folder === 'none' || !directory.loaded
    || directory.folders.some(item => String(item.id) === String(folder)) ? folder : 'all'
  const activeFilters = [
    activeFolder !== 'all' && ['Папка', activeFolder === 'none' ? 'Без папки'
      : directory.folders.find(item => String(item.id) === String(activeFolder))?.name ?? activeFolder],
    statusFilter !== 'all' && ['Антиспам-статус', accountStatusLabels[statusFilter] ?? statusFilter],
    roleFilter !== 'all' && ['Роль', accountRoleOptions.find(([role]) => role === roleFilter)?.[1] ?? roleFilter],
    activityFilter !== 'all' && ['Активність', activityFilter === 'enabled' ? 'Увімкнені' : 'Вимкнені'],
  ].filter(Boolean)
  const visibleAccounts = accounts.filter(account =>
    (roleFilter === 'all' || (account.role ?? 'none') === roleFilter) &&
    (activityFilter === 'all' || (account.enabled !== false) === (activityFilter === 'enabled')) &&
    inFolder(directory.statuses.get(account.id), activeFolder) &&
    (statusFilter === 'all' || (directory.statuses.get(account.id)?.status ?? 'unchecked') === statusFilter),
  )
  const statusAccount = accounts.find(account => account.id === statusAccountId)
  // Лічильники рахуються за тим самим списком із бази, що й таблиця; акаунт без статусу — «Не перевірено».
  const statusCounts = accounts.map(account => directory.statuses.get(account.id) ?? {}).reduce((counts, row) => {
    const key = ['spam_block', 'spam_block_until', 'banned'].includes(row.status) ? 'red'
      : row.tone === 'orange' ? 'orange' : row.status === 'clear' ? 'green' : 'grey'
    counts[key] += 1
    return counts
  }, { green: 0, red: 0, orange: 0, grey: 0 })
  const controlsDisabled = loading || editingAccounts
  const chatAccount = accounts.find(account => account.id === chatAccountId)
  const filterClass = 'rounded-xl border border-white/10 bg-[#111512] px-3 py-2 text-xs text-gray-200 disabled:opacity-50'
  const activeFilterClass = 'rounded-xl border border-[#a3ff12]/60 bg-[#a3ff12]/[0.06] px-3 py-2 text-xs text-[#a3ff12] disabled:opacity-50'
  const selectionButton = 'rounded-xl border border-white/10 px-3 py-2 text-xs text-gray-200 hover:bg-white/5 disabled:opacity-40'

  return (
    <div className="space-y-6">
      <div className="grid gap-4 sm:grid-cols-3">
        <StatCard
          title="Усього акаунтів"
          value={accounts.length}
          icon={Users}
          note="Збережено в локальній базі"
        />
        <StatCard
          title="Підключено"
          value={connected}
          icon={ShieldCheck}
          note="Авторизовані акаунти Telegram"
        />
        <StatCard
          title="Не підключено"
          value={accounts.length - connected}
          icon={Smartphone}
          note="Очікують авторизації"
        />
      </div>

      <dl className="grid grid-cols-2 gap-3 sm:grid-cols-4">
        {[
          ...accountRoleOptions.map(([role, label]) => [label, accounts.filter(account => (account.role ?? 'none') === role).length]),
          ['Вимкнені', accounts.filter(account => account.enabled === false).length],
          ['SpamBlock або блокування', statusCounts.red],
          ['Тимчасові обмеження', statusCounts.orange],
          ['Без обмежень (підтверджено)', statusCounts.green],
          ['Не перевірено або невідомо', statusCounts.grey],
        ].map(([label, count]) => (
          <div key={label} className="rounded-2xl border border-white/[0.07] bg-[#111512] px-4 py-3">
            <dt className="text-xs text-gray-400">{label}</dt>
            <dd className="mt-1 text-xl font-semibold text-white">{count}</dd>
          </div>
        ))}
      </dl>

      <div className="rounded-2xl border border-white/[0.07] bg-[#111512] p-5">
        <div className="flex flex-wrap items-center justify-between gap-4">
          <div>
            <h2 className="text-lg font-semibold text-white">
              Акаунти Telegram
            </h2>
            <p className="mt-1 text-xs text-gray-500">
              Керуйте акаунтами, збереженими в локальному робочому просторі.
            </p>
          </div>

          <div className="flex gap-2">
            <ActionButton type="button" aria-expanded={profilesOpen} onClick={() => setProfilesOpen(!profilesOpen)}
              className="flex items-center gap-2 rounded-xl border border-white/[0.08] px-4 py-2.5 text-xs text-gray-300 hover:bg-white/[0.04]">
              Оформити профілі
            </ActionButton>
            <ActionButton
              onClick={async () => {
                if (!await loadAccounts()) return failedAction('Не вдалося оновити список акаунтів.')
              }}
              disabled={controlsDisabled}
              className="flex items-center gap-2 rounded-xl border border-white/[0.08] px-4 py-2.5 text-xs text-gray-300 hover:bg-white/[0.04]"
            >
              <RefreshCw size={15} /> Оновити
            </ActionButton>

            <ActionButton
              onClick={() => {
                setError('')
                setModalOpen(true)
              }}
              className="flex items-center gap-2 rounded-xl bg-[#a3ff12] px-4 py-2.5 text-xs font-bold text-black hover:bg-[#b5ff45]"
            >
              <Plus size={16} /> Додати акаунт
            </ActionButton>
          </div>
        </div>

        {error && (
          <div role="alert" className="mt-5 flex items-center gap-2 rounded-xl border border-red-400/20 bg-red-400/5 p-3 text-xs text-red-300">
            <AlertCircle size={16} /> {error}
          </div>
        )}

        {profilesOpen && <div className="mt-5"><Suspense fallback={<p role="status" className="text-xs text-gray-400">Завантаження оформлення…</p>}>
          <AccountProfileBulk apiUrl={API_URL} onClose={() => setProfilesOpen(false)} />
        </Suspense></div>}

        <div className="mt-5 space-y-3 rounded-xl border border-white/[0.07] p-3">
          <FolderTabs directory={directory} folder={activeFolder} setFolder={value => { setFolder(value); setSelectedIds([]) }} />
          <FolderManager directory={directory} folder={activeFolder} setFolder={setFolder} busy={controlsDisabled} />
          {directory.error && <p role="alert" className="text-xs text-red-300">{directory.error}</p>}
        </div>

        <div className="mt-5 flex flex-wrap items-end gap-3">
          <label className="grid gap-1 text-xs text-gray-400">
            Антиспам-статус
            <select className={statusFilter === 'all' ? filterClass : activeFilterClass} data-active={statusFilter !== 'all'}
              value={statusFilter} onChange={event => setStatusFilter(event.target.value)}>
              <option value="all">Усі статуси</option>
              {Object.entries(accountStatusLabels).map(([key, label]) => <option key={key} value={key}>{label}</option>)}
            </select>
          </label>
          <label className="grid gap-1 text-xs text-gray-400">
            Роль
            <select className={roleFilter === 'all' ? filterClass : activeFilterClass} data-active={roleFilter !== 'all'}
              value={roleFilter} onChange={event => setRoleFilter(event.target.value)}>
              <option value="all">Усі ролі</option>
              <AccountRoleOptions />
            </select>
          </label>
          <label className="grid gap-1 text-xs text-gray-400">
            Активність
            <select className={activityFilter === 'all' ? filterClass : activeFilterClass} data-active={activityFilter !== 'all'}
              value={activityFilter} onChange={event => setActivityFilter(event.target.value)}>
              <option value="all">Усі акаунти</option>
              <option value="enabled">Увімкнені</option>
              <option value="disabled">Вимкнені</option>
            </select>
          </label>
          <ActionButton type="button" className={selectionButton} disabled={!activeFilters.length}
            disabledReason={why([[!activeFilters.length, 'Фільтри не застосовано: показано всі акаунти.']])}
            onClick={resetFilters}>Скинути всі фільтри</ActionButton>
        </div>
        {activeFilters.length > 0 && (
          <p role="status" data-active-filters className="mt-3 rounded-xl border border-[#a3ff12]/30 bg-[#a3ff12]/[0.05] px-3 py-2 text-xs text-[#a3ff12]">
            Діють фільтри: {activeFilters.map(([label, value]) => `${label} — ${value}`).join('; ')}.
            {' '}Показано {visibleAccounts.length} із {accounts.length} акаунтів.
          </p>
        )}

        <div className="mt-4 flex flex-wrap items-center gap-2 rounded-xl border border-white/[0.07] p-3">
          <ActionButton type="button" className={selectionButton} disabled={controlsDisabled || !accounts.length}
            onClick={() => setSelectedIds(visibleAccounts.map(account => account.id))}>
            {activeFolder === 'all' ? 'Вибрати всі показані' : 'Вибрати всю папку'}</ActionButton>
          <ActionButton type="button" className={selectionButton} disabled={controlsDisabled || !selectedIds.length}
            onClick={() => setSelectedIds([])}>Скасувати вибір</ActionButton>
          <span className="mr-auto text-xs text-gray-400" aria-live="polite">Вибрано: {selectedIds.length}</span>
          <select aria-label="Роль для вибраних акаунтів" className={filterClass}
            value={bulkRole} disabled={controlsDisabled || !selectedIds.length} onChange={event => setBulkRole(event.target.value)}>
            <option value="" disabled>Роль для вибраних</option>
            <AccountRoleOptions />
          </select>
          <ActionButton type="button" className={selectionButton}
            disabled={controlsDisabled || !selectedIds.length || !bulkRole} disabledReason={why([[controlsDisabled, 'Недоступно: виконується інша операція, зачекайте.'], [!selectedIds.length, 'Недоступно: спочатку виберіть акаунти.'], [!bulkRole, 'Недоступно: виберіть роль для призначення.']])} onClick={applyBulkRole}>Застосувати роль</ActionButton>
        </div>
        <div className="mt-2 flex flex-wrap items-start justify-between gap-3 rounded-xl border border-white/[0.07] p-3">
          <FolderMove directory={directory} selectedIds={selectedIds} busy={controlsDisabled} />
          <StatusChecks directory={directory} selectedIds={selectedIds} busy={controlsDisabled}
            names={new Map(accounts.map(account => [account.id, account.name]))} />
        </div>

        <div className="mt-4 overflow-x-auto">
          <table className="w-full min-w-[850px] text-left">
            <thead>
              <tr className="border-b border-white/[0.07] text-[10px] uppercase tracking-wider text-gray-500">
                <th className="px-3 py-4 font-medium"><span className="sr-only">Вибір акаунта</span></th>
                <th className="px-3 py-4 font-medium">Акаунт</th>
                <th className="px-3 py-4 font-medium">Телефон</th>
                <th className="px-3 py-4 font-medium">Стан</th>
                <th className="px-3 py-4 font-medium">Антиспам-статус</th>
                <th className="px-3 py-4 font-medium">Роль</th>
                <th className="px-3 py-4 font-medium">Активність</th>
                <th className="px-3 py-4 text-right font-medium">Дії</th>
              </tr>
            </thead>

            <tbody>
              {loading ? (
                <tr>
                  <td colSpan="8" className="py-12 text-center text-sm text-gray-500">
                    Завантаження акаунтів…
                  </td>
                </tr>
              ) : visibleAccounts.length === 0 ? (
                <tr>
                  <td colSpan="8" className="py-12 text-center text-sm text-gray-500">
                    {accounts.length ? <>Немає акаунтів за цими фільтрами.{' '}
                      <button type="button" className="text-[#a3ff12] underline" onClick={resetFilters}>Показати всі акаунти</button></>
                      : 'Акаунтів поки немає. Додайте перший акаунт.'}
                  </td>
                </tr>
              ) : (
                visibleAccounts.map(account => (
                  <tr
                    key={account.id} data-account-id={account.id}
                    className="border-b border-white/[0.04] last:border-0 hover:bg-white/[0.02]"
                  >
                    <td className="px-3 py-4">
                      <input type="checkbox" className="accent-[#a3ff12]" aria-label={`Вибрати ${account.name}`}
                        checked={selectedIds.includes(account.id)} disabled={controlsDisabled}
                        onChange={event => {
                          const checked = event.target.checked
                          setSelectedIds(ids => checked ? [...ids, account.id] : ids.filter(id => id !== account.id))
                        }} />
                    </td>
                    <td className="px-3 py-4">
                      <div className="flex items-center gap-3">
                        <div className="flex h-9 w-9 items-center justify-center rounded-xl bg-[#a3ff12]/10 text-[#a3ff12]">
                          <Send size={16} />
                        </div>
                        <div>
                          <div className="text-sm font-medium text-white">
                            {account.name}
                          </div>
                          <div className="text-[10px] text-gray-600">
                            ID: {account.id}
                          </div>
                        </div>
                      </div>
                    </td>

                    <td className="px-3 py-4 text-xs text-gray-300">
                      {account.phone}
                    </td>

                    <td className="px-3 py-4">
                      <span
                        className={`rounded-lg px-2.5 py-1 text-[10px] font-medium ${
                          account.status === 'connected'
                            ? 'bg-[#a3ff12]/10 text-[#a3ff12]'
                            : 'bg-yellow-400/10 text-yellow-300'
                        }`}
                      >
                        {account.status === 'connected'
                          ? 'Підключено'
                          : 'Не підключено'}
                      </span>
                      <p className="mt-2 text-xs text-gray-400">
                        {availabilityLabels[account.availability?.state ?? 'unknown']}
                      </p>
                      {account.availability?.last_success_at && <p className="mt-1 text-xs text-gray-400">
                        Остання успішна перевірка {localDate(account.availability.last_success_at)}
                      </p>}
                    </td>

                    <td className="px-3 py-4">
                      <AccountStatusBadge status={directory.statuses.get(account.id)} details />
                      {directory.statuses.get(account.id)?.folder_id && <p className="mt-1 text-[10px] text-gray-500">
                        Папка: {directory.folders.find(item => item.id === directory.statuses.get(account.id).folder_id)?.name}</p>}
                    </td>
                    <td className="px-3 py-4">
                      <select className={filterClass} aria-label={`Роль: ${account.name}`}
                        value={account.role ?? 'none'} disabled={controlsDisabled}
                        onChange={event => updateAccounts(`/${account.id}/role`, {
                          role: event.target.value === 'none' ? null : event.target.value,
                          expected_role: account.role ?? null,
                        })}>
                        <AccountRoleOptions />
                      </select>
                    </td>
                    <td className="px-3 py-4">
                      <label className="inline-flex items-center gap-2 text-xs text-gray-300">
                        <input type="checkbox" role="switch" className="accent-[#a3ff12]"
                          aria-label={`Активність: ${account.name}`} checked={account.enabled !== false}
                          disabled={controlsDisabled}
                          onChange={event => updateAccounts(`/${account.id}/enabled`, { enabled: event.target.checked })} />
                        {account.enabled === false ? 'Вимкнено' : 'Увімкнено'}
                      </label>
                    </td>
                    <td className="px-3 py-4">
                      <div className="flex items-center justify-end gap-2">
                        <ActionButton type="button" onClick={() => setChatAccountId(account.id)}
                          className="rounded-lg px-2 py-1 text-xs text-gray-300 hover:bg-white/10">
                          Чати
                        </ActionButton>
                        <ActionButton type="button" onClick={() => setStatusAccountId(account.id)}
                          aria-label={`Статус Telegram: ${account.name}`}
                          className="rounded-lg px-2 py-1 text-xs text-gray-300 hover:bg-white/10">
                          Статус
                        </ActionButton>
                        <ActionButton type="button" onClick={() => checkAvailability(account.id)}
                          disabled={controlsDisabled || account.enabled === false}
                          aria-label={`Перевірити доступність ${account.name}`}
                          className="rounded-lg px-2 py-1 text-xs text-gray-300 hover:bg-white/10 disabled:opacity-40">
                          Перевірити
                        </ActionButton>
                        {(account.status !== 'connected' || account.availability?.state === 'unauthorized') && (
                          <ActionButton
                            onClick={() => connectAccount(account)}
                            disabled={controlsDisabled || account.enabled === false}
                            className="rounded-lg bg-[#a3ff12] px-3 py-2 text-[10px] font-bold text-black hover:bg-[#b5ff45] disabled:opacity-40"
                          >
                            <span className="flex items-center gap-1.5">
                              <Smartphone size={13} />
                              Підключити
                            </span>
                          </ActionButton>
                        )}

                        <ActionButton
                          onClick={() => deleteAccount(account.id)}
                          disabled={controlsDisabled}
                          className="rounded-lg p-2 text-gray-500 hover:bg-red-400/10 hover:text-red-400"
                          title="Видалити акаунт"
                        >
                          <Trash2 size={16} />
                        </ActionButton>
                      </div>
                    </td>
                  </tr>
                ))
              )}
            </tbody>
          </table>
        </div>

        <div className="mt-4 text-[10px] text-gray-600">
          Показано {visibleAccounts.length} із {accounts.length} акаунтів
        </div>
      </div>

      {chatAccount && <AccountChatsPanel account={chatAccount} key={chatAccount.id} onClose={() => setChatAccountId(null)} />}
      {statusAccount && <StatusDialog account={statusAccount} key={statusAccount.id}
        status={directory.statuses.get(statusAccount.id)} onClose={() => setStatusAccountId(null)} />}

      {/* Add account modal */}
      {modalOpen && (
        <div
          className="fixed inset-0 z-[100] flex items-center justify-center bg-black/75 p-4 backdrop-blur-sm"
          onMouseDown={event => {
            if (event.target === event.currentTarget) {
              setModalOpen(false)
            }
          }}
        >
          <div className="w-full max-w-md rounded-2xl border border-white/10 bg-[#111512] p-6 shadow-2xl">
            <div className="flex items-center justify-between">
              <div>
                <h2 className="text-lg font-semibold text-white">
                  Додати акаунт Telegram
                </h2>
                <p className="mt-1 text-xs text-gray-500">
                  Збережіть акаунт у робочому просторі.
                </p>
              </div>

              <ActionButton
                onClick={() => setModalOpen(false)}
                className="text-gray-500 hover:text-white"
              >
                <X size={20} />
              </ActionButton>
            </div>

            <ActionForm onSubmit={addAccount} noValidate className="mt-6 space-y-4">
              <SaveState state={accountDraft.state} savedAt={accountDraft.savedAt} error={accountDraft.error} />
              <div>
                <label htmlFor="accounts-name" className="mb-2 block text-xs text-gray-400">
                  Назва акаунта
                </label>
                <input
                  required maxLength={100} {...fieldProps(accountErrors, 'name', 'accounts')}
                  id="accounts-name" value={name}
                  onChange={event => { setName(event.target.value); setAccountErrors(({ name: _name, ...rest }) => rest) }}
                  placeholder="Наприклад, основний акаунт"
                  className="w-full rounded-xl border border-white/10 bg-[#090b0a] px-4 py-3 text-sm text-white outline-none placeholder:text-gray-600 focus:border-[#a3ff12]/50"
                />
                <FieldError errors={accountErrors} field="name" prefix="accounts" />
              </div>

              <div>
                <label htmlFor="accounts-phone" className="mb-2 block text-xs text-gray-400">
                  Номер телефону
                </label>
                <input
                  required {...fieldProps(accountErrors, 'phone', 'accounts')}
                  type="tel" inputMode="tel" autoComplete="off"
                  id="accounts-phone" value={phone}
                  onChange={event => { setPhone(event.target.value); setAccountErrors(({ phone: _phone, ...rest }) => rest) }}
                  placeholder="+48123456789"
                  className="w-full rounded-xl border border-white/10 bg-[#090b0a] px-4 py-3 text-sm text-white outline-none placeholder:text-gray-600 focus:border-[#a3ff12]/50"
                />
                <FieldError errors={accountErrors} field="phone" prefix="accounts" />
              </div>

              <p className="text-[11px] leading-relaxed text-gray-500">
                Дані акаунта буде збережено. Підключіть його до Telegram
                після додавання.
              </p>

              {error && (
                <p className="text-xs text-red-400">{error}</p>
              )}

              <div className="flex gap-3 pt-2">
                <ActionButton
                  type="button"
                  onClick={() => setModalOpen(false)}
                  className="flex-1 rounded-xl border border-white/10 px-4 py-3 text-xs text-gray-300 hover:bg-white/[0.04]"
                >
                  Скасувати
                </ActionButton>

                <ActionButton
                  type="submit"
                  disabled={saving}
                  className="flex-1 rounded-xl bg-[#a3ff12] px-4 py-3 text-xs font-bold text-black disabled:opacity-50"
                >
                  {saving ? 'Збереження…' : 'Зберегти акаунт'}
                </ActionButton>
              </div>
            </ActionForm>
          </div>
        </div>
      )}

      {/* Telegram authorization modal */}
      {authAccount && (
        <div className="fixed inset-0 z-[110] flex items-center justify-center bg-black/75 p-4 backdrop-blur-sm">
          <div className="w-full max-w-md rounded-2xl border border-white/10 bg-[#111512] p-6 shadow-2xl">
            <div className="flex items-center justify-between">
              <div>
                <h2 className="text-lg font-semibold text-white">
                  Авторизація в Telegram
                </h2>
                <p className="mt-1 text-xs text-gray-500">
                  {authAccount.name} · {authAccount.phone}
                </p>
              </div>

              <ActionButton
                onClick={closeAuthModal}
                disabled={authLoading}
                className="text-gray-500 hover:text-white disabled:opacity-40"
              >
                <X size={20} />
              </ActionButton>
            </div>

            {authStep === 'connecting' && (
              <div className="py-10 text-center">
                <RefreshCw size={28} className="mx-auto animate-spin text-[#a3ff12]" />
                <p className="mt-4 text-sm text-white">
                  Запит коду входу в Telegram…
                </p>
                <p className="mt-2 text-xs text-gray-500">
                  Зачекайте.
                </p>
              </div>
            )}

            {authStep === 'code' && (
              <ActionForm onSubmit={verifyCode} className="mt-6 space-y-4">
                <div className="rounded-xl border border-[#a3ff12]/10 bg-[#a3ff12]/[0.04] p-3">
                  <p className="text-xs leading-relaxed text-gray-300">
                    Telegram надіслав код входу. Відкрийте застосунок Telegram
                    і введіть код нижче.
                  </p>
                </div>

                <div>
                  <label htmlFor="accounts-authCode" className="mb-2 block text-xs text-gray-400">
                    Код входу
                  </label>
                  <input
                    required
                    autoFocus
                    autoComplete="one-time-code"
                    id="accounts-authCode" value={authCode}
                    onChange={event => setAuthCode(event.target.value)}
                    placeholder="Введіть код із Telegram"
                    className="w-full rounded-xl border border-white/10 bg-[#090b0a] px-4 py-3 text-sm text-white outline-none placeholder:text-gray-600 focus:border-[#a3ff12]/50"
                  />
                </div>

                {authError && (
                  <p className="text-xs text-red-400">{authError}</p>
                )}

                <ActionButton
                  type="submit"
                  disabled={authLoading || !authCode.trim()}
                  className="w-full rounded-xl bg-[#a3ff12] px-4 py-3 text-xs font-bold text-black disabled:opacity-50"
                >
                  {authLoading ? 'Перевірка…' : 'Перевірити код'}
                </ActionButton>
              </ActionForm>
            )}

            {authStep === 'password' && (
              <ActionForm onSubmit={verifyPassword} className="mt-6 space-y-4">
                <div className="rounded-xl border border-[#a3ff12]/10 bg-[#a3ff12]/[0.04] p-3">
                  <p className="text-xs leading-relaxed text-gray-300">
                    Для цього акаунта Telegram увімкнено двоетапну перевірку.
                    Введіть пароль двоетапної перевірки Telegram.
                  </p>
                </div>

                <div>
                  <label htmlFor="accounts-authPassword" className="mb-2 block text-xs text-gray-400">
                    Пароль двоетапної перевірки
                  </label>
                  <input
                    required
                    autoFocus
                    type="password"
                    autoComplete="current-password"
                    id="accounts-authPassword" value={authPassword}
                    onChange={event => setAuthPassword(event.target.value)}
                    placeholder="Введіть пароль двоетапної перевірки"
                    className="w-full rounded-xl border border-white/10 bg-[#090b0a] px-4 py-3 text-sm text-white outline-none placeholder:text-gray-600 focus:border-[#a3ff12]/50"
                  />
                </div>

                {authError && (
                  <p className="text-xs text-red-400">{authError}</p>
                )}

                <ActionButton
                  type="submit"
                  disabled={authLoading || !authPassword}
                  className="w-full rounded-xl bg-[#a3ff12] px-4 py-3 text-xs font-bold text-black disabled:opacity-50"
                >
                  {authLoading ? 'Перевірка…' : 'Перевірити пароль'}
                </ActionButton>
              </ActionForm>
            )}

            {authStep === 'success' && (
              <div className="py-8 text-center">
                <div className="mx-auto flex h-14 w-14 items-center justify-center rounded-full bg-[#a3ff12]/10 text-[#a3ff12]">
                  <ShieldCheck size={30} />
                </div>
                <h3 className="mt-4 text-lg font-semibold text-white">
                  Telegram підключено
                </h3>
                <p className="mt-2 text-xs text-gray-400">
                  Акаунт успішно авторизовано.
                </p>
                <ActionButton
                  onClick={closeAuthModal}
                  className="mt-6 w-full rounded-xl bg-[#a3ff12] px-4 py-3 text-xs font-bold text-black"
                >
                  Готово
                </ActionButton>
              </div>
            )}

            {authStep === 'error' && (
              <div className="mt-6 space-y-4">
                <div className="rounded-xl border border-red-400/20 bg-red-400/5 p-3">
                  <p className="text-xs text-red-300">
                    {authError || 'Не вдалося підключити Telegram.'}
                  </p>
                </div>
                <ActionButton
                  onClick={closeAuthModal}
                  className="w-full rounded-xl border border-white/10 px-4 py-3 text-xs text-gray-300 hover:bg-white/[0.04]"
                >
                  Закрити
                </ActionButton>
              </div>
            )}

            <p className="mt-5 text-[10px] leading-relaxed text-gray-600">
              Нікому не повідомляйте код входу або пароль двоетапної перевірки Telegram.
              Вони надсилаються до локального сервера для авторизації.
            </p>
          </div>
        </div>
      )}
    </div>
  )
}

function Section({ title, description, children, badge }) {
  return (
    <section className="rounded-2xl border border-white/10 bg-[#111827] p-5 space-y-4">
      <div className="flex items-start justify-between gap-3">
        <div>
          <h2 className="text-lg font-semibold text-white">{title}</h2>
          {description && (
            <p className="text-sm text-gray-400 mt-1">{description}</p>
          )}
        </div>
        {badge}
      </div>
      {children}
    </section>
  )
}

function Field({ label, children, hint }) {
  return (
    <div className="space-y-2">
      <label className="text-sm font-medium text-gray-300">{label}</label>
      {children}
      {hint && <p className="text-xs text-gray-500">{hint}</p>}
    </div>
  )
}

function Toggle({ label, checked, onChange, description }) {
  return (
    <label className="flex items-center justify-between gap-4 cursor-pointer">
      <div>
        <div className="text-sm text-gray-200">{label}</div>
        {description && (
          <p className="text-xs text-gray-500 mt-1">{description}</p>
        )}
      </div>
      <span className="flex shrink-0 items-center gap-2">
        <span className={`text-xs ${checked ? 'text-[#a3ff12]' : 'text-gray-500'}`} aria-hidden="true">{checked ? 'Увімкнено' : 'Вимкнено'}</span>
        <input
          type="checkbox"
          role="switch"
          checked={checked}
          onChange={(e) => onChange(e.target.checked)}
          className="h-4 w-4 accent-[#a3ff12]"
        />
      </span>
    </label>
  )
}

async function queueRequest(route, options) {
  const response = await fetch(`${API_URL}/api/classification-queue/${route}`, options)
  if (route === 'neuro-settings' && !options?.method && response.status === 404) return null
  if (!response.ok) throw new Error(`HTTP ${response.status}`)
  return response.json()
}

const aiQueueErrors = {
  authorization: 'Помилка авторизації Gemini', empty_response: 'Порожня відповідь Gemini',
  invalid_classification: 'Некоректний результат класифікації', invalid_json: 'Некоректний JSON',
  rate_limit: 'Обмеження Gemini', request_failed: 'Запит Gemini завершився помилкою',
  timeout: 'Вичерпано час очікування', unavailable: 'Gemini тимчасово недоступний',
  unexpected_error: 'Неочікувана помилка AI',
}

function AIAnalysisPanel({ focusedSource, clearFocus }) {
  const [queue, setQueue] = useState(null)
  const [settings, setSettings] = useState(null)
  const [neuroForm, setNeuroForm] = useState(null)
  const [catalog, setCatalog] = useState(null)
  const [busy, setBusy] = useState(false)
  const [pollError, setPollError] = useState(false)
  const [actionError, setActionError] = useState(false)
  const revision = useRef(0)
  const focusRef = useRef(null)

  useEffect(() => {
    if (focusedSource) focusRef.current?.scrollIntoView({ block: 'start' })
  }, [focusedSource])

  useEffect(() => {
    const controller = new AbortController()
    vacancyRequest('chats', { signal: controller.signal }).then(chats => {
      if (!controller.signal.aborted) setCatalog(chats)
    }).catch(() => { if (!controller.signal.aborted) setCatalog(false) })
    return () => controller.abort()
  }, [])

  useEffect(() => {
    const controller = new AbortController()
    async function poll() {
      const started = revision.current
      try {
        const options = { signal: controller.signal }
        const [status, counts, auto, errors, neuro] = await Promise.all(
          ['status', 'counts', 'auto-analysis', 'errors', 'neuro-settings'].map(route => queueRequest(route, options)),
        )
        if (controller.signal.aborted || revision.current !== started) return
        setQueue({ status, counts, auto, errors, neuro })
        setPollError(false)
      } catch {
        if (!controller.signal.aborted && revision.current === started) setPollError(true)
      }
    }
    poll()
    const timer = setInterval(poll, 5000)
    return () => {
      controller.abort()
      clearInterval(timer)
    }
  }, [])

  async function change(route, data) {
    revision.current += 1
    setBusy(true)
    setActionError(false)
    try {
      const result = await queueRequest(route, data === undefined ? { method: 'POST' } : {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(data),
      })
      setQueue(current => {
        if (route === 'auto-analysis') return { ...current, auto: result }
        if (route === 'neuro-settings') return { ...current, neuro: result }
        if (route === 'settings') return { ...current, status: { ...current.status, settings: result } }
        return { ...current, status: result }
      })
      if (route === 'settings') setSettings(null)
      if (route === 'neuro-settings') setNeuroForm(null)
    } catch {
      setActionError(true)
      return failedAction('Не вдалося виконати команду черги.')
    } finally {
      revision.current += 1
      setBusy(false)
    }
  }

  const { status, counts, auto, errors, neuro } = queue ?? {}
  const channels = (catalog || []).filter(chat => ['group', 'supergroup', 'channel'].includes(chat.chat_type))
  const focusedId = focusedSource?.telegram_chat_id
  const focusIndex = channels.findIndex(chat => chat.telegram_chat_id === focusedId)
  if (focusIndex > 0) channels.unshift(...channels.splice(focusIndex, 1))
  const selectedIds = auto?.allowed_chat_ids ?? []
  const missingIds = selectedIds.filter(id => !channels.some(channel => channel.telegram_chat_id === id))
  const disabled = busy || pollError || !queue
  const queueReason = [[busy, 'Недоступно: виконується інша операція, зачекайте.'], [pollError, 'Стан AI-черги не оновлюється: перевірте з’єднання з backend.'],
    [!queue, 'Зачекайте: завантажується стан AI-черги.']]
  const values = settings ?? status?.settings
  const neuroValues = neuroForm ?? neuro
  const button = 'rounded-xl border border-white/15 px-3 py-2 text-sm text-white hover:bg-white/10 disabled:opacity-40'

  function selectSource(id, checked) {
    const allowed_chat_ids = checked ? [...selectedIds, id] : selectedIds.filter(item => item !== id)
    change('auto-analysis', { ...auto, allowed_chat_ids })
  }

  return (
    <div ref={focusRef} className="scroll-mt-6">
    <Section title="Автоматичний AI-аналіз" badge={
      <span role="status" className={status?.running && !status.paused ? 'text-sm text-green-400' : 'text-sm text-gray-400'}>
        {!status ? 'Невідомо' : status.running ? (status.paused ? 'На паузі' : 'Працює') :
          (status.paused ? 'Зупинено · на паузі' : 'Зупинено')}
      </span>
    }>
      {focusedSource && <div className="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-[#a3ff12]/30 p-3 text-sm">
        <span>Джерело з Parsers <strong>{focusedSource.title}</strong></span>
        <ActionButton type="button" className="text-[#a3ff12] underline" onClick={clearFocus}>Прибрати виділення</ActionButton>
      </div>}
      <fieldset disabled={disabled} className="space-y-3 disabled:opacity-60">
        <Toggle label="Аналізувати нові повідомлення" checked={auto?.enabled ?? false}
          onChange={enabled => change('auto-analysis', { ...auto, enabled })} />
        <fieldset className="space-y-2">
          <legend className="text-sm font-medium text-gray-300">Дозволені джерела</legend>
          {catalog === false && <p role="alert" className="text-sm text-red-300">Не вдалося завантажити каталог.</p>}
          {catalog && channels.length === 0 && <p className="text-sm text-gray-400">У каталозі ще немає джерел.</p>}
          <div className="grid gap-2 sm:grid-cols-2">
            {channels.map(channel => (
              <label key={channel.telegram_chat_id} className={`flex items-center gap-2 text-sm ${channel.telegram_chat_id === focusedId ? 'font-semibold text-[#a3ff12]' : 'text-gray-300'}`}>
                <input type="checkbox" className="accent-violet-500"
                  disabled={!channel.permissions.ai_analysis && !selectedIds.includes(channel.telegram_chat_id)}
                  checked={selectedIds.includes(channel.telegram_chat_id)}
                  onChange={event => selectSource(channel.telegram_chat_id, event.target.checked)} />
                <span>{channel.title}</span>
                {!channel.permissions.ai_analysis && <span className="text-xs text-gray-400">Дозвіл AI вимкнено в каталозі</span>}
              </label>
            ))}
            {missingIds.map(id => (
              <label key={`external-${id}`} className="flex items-center gap-2 text-sm text-gray-400">
                <input type="checkbox" checked className="accent-violet-500" onChange={() => selectSource(id, false)} />
                Ідентифікатор чату {id} · поза списком
              </label>
            ))}
          </div>
        </fieldset>
      </fieldset>
      <div className="flex flex-wrap gap-2">
        <ActionButton type="button" className={button} disabled={disabled || status.running}
          disabledReason={why([...queueReason, [status?.running, 'AI-черга вже працює.']])}
          onClick={() => change('start')}>Запустити чергу</ActionButton>
        <ActionButton type="button" className={button} disabled={disabled || !status.running}
          disabledReason={why([...queueReason, [!status?.running, 'AI-черга зараз не працює.']])}
          onClick={() => change('stop')}>Зупинити чергу</ActionButton>
        <ActionButton type="button" className={button} disabled={disabled || !status.paused}
          disabledReason={why([...queueReason, [!status?.paused, 'Обробку не призупинено: відновлювати нічого.']])}
          onClick={() => change('resume')}>Відновити обробку</ActionButton>
      </div>
      <dl className="grid grid-cols-2 gap-2 sm:grid-cols-4">
        {Object.entries({ pending: 'У черзі', processing: 'В обробці', completed: 'Проаналізовано', failed: 'Помилки' })
          .map(([key, label]) => (
            <div key={key} className="rounded-xl bg-white/5 p-3">
              <dt className="text-xs text-gray-400">{label}</dt>
              <dd className="text-lg font-semibold text-white">{counts?.[key] ?? '—'}</dd>
            </div>
          ))}
      </dl>
      {values && (
        <ActionForm className="flex flex-wrap items-end gap-3" onSubmit={event => {
          event.preventDefault()
          return change('settings', Object.fromEntries(Object.entries(values).map(([key, value]) => [key, Number(value)])))
        }}>
          {[
            ['concurrency', 'Паралельність', 1, 32, 1],
            ['timeout', 'Тайм-аут, с', Number.MIN_VALUE, 300, 'any'],
            ['max_retries', 'Повторні спроби', 0, 20, 1],
          ].map(([key, label, min, max, step]) => (
            <label key={key} className="space-y-1 text-sm text-gray-300">
              <span className="block">{label}</span>
              <input type="number" required min={min} max={max} step={step} value={values[key]} disabled={disabled}
                className="w-32 rounded-xl border border-white/10 bg-black/20 px-3 py-2 text-white"
                onChange={event => setSettings({ ...values, [key]: event.target.value })} />
            </label>
          ))}
          <ActionButton type="submit" className={button} disabled={disabled || !settings}
            disabledReason={why([...queueReason, [!settings, 'Змін немає: налаштування AI вже збережено.']])}>Зберегти налаштування AI</ActionButton>
        </ActionForm>
      )}
      {neuroValues && <ActionForm className="space-y-3" onSubmit={event => {
        event.preventDefault()
        return change('neuro-settings', neuroValues)
      }}>
        <fieldset disabled={disabled} className="space-y-3">
          <label className="grid gap-1 text-sm">Уточнення промпта Gemini для нових класифікацій
            <textarea className="rounded-xl border border-white/10 bg-black/20 p-2" maxLength={1000}
              value={neuroValues.analysis_instruction} onChange={event =>
                setNeuroForm({ ...neuroValues, analysis_instruction: event.target.value })} />
          </label>
          <Toggle label="Створювати локальні чернетки для дописів про пошук роботи" checked={neuroValues.draft_enabled}
            onChange={draft_enabled => setNeuroForm({ ...neuroValues, draft_enabled })} />
          {neuroValues.draft_enabled && <Toggle label="Генерувати текст чернетки через Gemini"
            checked={neuroValues.draft_use_gemini ?? false}
            onChange={draft_use_gemini => setNeuroForm({ ...neuroValues, draft_use_gemini })} />}
          <label className="grid gap-1 text-sm">
            {neuroValues.draft_use_gemini ? 'Інструкція для автоматичної Gemini-чернетки' : 'Текст автоматичної чернетки'}
            <textarea className="rounded-xl border border-white/10 bg-black/20 p-2" required maxLength={1000}
              value={neuroValues.draft_text} onChange={event => setNeuroForm({ ...neuroValues, draft_text: event.target.value })} />
          </label>
          <ActionButton type="submit" className={button} disabled={!neuroForm}
            disabledReason="Змін немає: промпт і чернетки вже збережено.">Зберегти промпт і чернетки</ActionButton>
          {neuroForm && <SaveState state="manual" error="промпт і чернетки впливають на автоматичну AI-обробку, тому зберігаються кнопкою." />}
        </fieldset>
      </ActionForm>}
      {queue && !neuro && <p role="status" className="text-sm text-gray-400">
        Налаштування промпта й автоматичних чернеток з’являться після оновлення backend.
      </p>}
      <details>
        <summary className="cursor-pointer text-sm">Журнал помилок AI</summary>
        {errors?.length === 0 && <p className="text-sm text-gray-400">Помилок немає.</p>}
        <ul className="space-y-1 text-sm">{errors?.map((error, index) => (
          <li key={index}>{localDate(error.occurred_at)} · {aiQueueErrors[error.category] ?? 'Помилка AI'}
            {' · '}спроба {error.attempt}</li>
        ))}</ul>
      </details>
      {pollError && <p role="status" className="text-sm text-red-300">Не вдалося оновити стан AI-черги.</p>}
      {actionError && <p role="alert" className="text-sm text-red-300">Не вдалося застосувати зміни до AI-черги.</p>}
    </Section>
    </div>
  )
}

function PostClassification({ result }) {
  if (!result) return null
  return (
    <dl className="mt-3 grid grid-cols-2 gap-2 rounded-xl border border-white/10 bg-white/5 p-3 text-sm sm:grid-cols-4">
      <div><dt className="text-gray-400">Шукає роботу</dt><dd>{result.is_job_seeker ? 'Так' : 'Ні'}</dd></div>
      <div><dt className="text-gray-400">Професія</dt><dd>{result.occupation ?? '—'}</dd></div>
      <div><dt className="text-gray-400">Країна</dt><dd>{result.country ?? '—'}</dd></div>
      <div><dt className="text-gray-400">Впевненість AI</dt><dd>{new Intl.NumberFormat('uk', { style: 'percent' }).format(result.confidence)}</dd></div>
      <div className="col-span-full"><dt className="text-gray-400">Пояснення наміру</dt><dd>{result.reason}</dd></div>
    </dl>
  )
}

function AccountRoleSelector({ accounts, publisherAccountId, setPublisherAccountId,
  recruiterAccountId, setRecruiterAccountId }) {
  const [picker, setPicker] = useState(null)
  const choices = [
    { key: 'publisher', title: 'Акаунт для публікацій', value: publisherAccountId, set: setPublisherAccountId },
    { key: 'monitor', title: 'Акаунт для моніторингу', value: recruiterAccountId, set: setRecruiterAccountId },
  ]
  const current = choices.find(item => item.key === picker)
  return <div className="account-bar">
    {choices.map(item => <ActionButton key={item.key} type="button" onClick={() => setPicker(item.key)}>
      {item.title} · {accounts.find(account => String(account.id) === item.value)?.name ?? 'Не вибрано'}
    </ActionButton>)}
    {current && <AccountPicker accounts={accounts} single title={current.title}
      selected={current.value ? [Number(current.value)] : []}
      onConfirm={ids => current.set(String(ids[0] ?? ''))} onClose={() => setPicker(null)} />}
  </div>
}
function NeuroCommentingPage({ setActive, focusedSource, clearFocus }) {
  const directory = useAccountDirectory()
  const accountState = id => statusText(directory.statuses.get(id))
  const [monitorRunning, setMonitorRunning] = useState(false)
  const [monitorLastError, setMonitorLastError] = useState(null)
  const [monitoredPosts, setMonitoredPosts] = useState([])
  const [generatedComments, setGeneratedComments] = useState({})
  const [generatingCommentId, setGeneratingCommentId] = useState(null)
  const [accounts, setAccounts] = useState([])
  const [selectedAccounts, setSelectedAccounts] = useState([])
const [publisherAccountId, setPublisherAccountId] = useState(
  () => localStorage.getItem('gramgpt_publisher_account') || ''
)

const [newCoordinatorGroup, setNewCoordinatorGroup] = useState('')
const [coordinatorGroupErrors, setCoordinatorGroupErrors] = useState({})
const [coordinatorGroups, setCoordinatorGroups] = useState([])

const [coordinatorActivity, setCoordinatorActivity] = useState([])

async function loadCoordinatorActivity() {
  try {
    const response = await fetch(
      `${API_URL}/api/coordinator/activity`
    )

    if (!response.ok) {
      throw new Error('Не вдалося завантажити журнал')
    }

    const data = await response.json()
    setCoordinatorActivity(data)
  } catch (error) {
    console.error('Coordinator activity:', error)
    return failedAction(error)
  }
}

const [addingCoordinatorGroup, setAddingCoordinatorGroup] = useState(false)

const [coordinatorSettings, setCoordinatorSettings] = useState(() => {
  try {
    const saved = localStorage.getItem('gramgpt_coordinator_settings')

    return saved
      ? JSON.parse(saved)
      : {
          enabled: false,
          maxPostsPerGroupPerDay: 2,
          preventDuplicates: true,
          requireApproval: true
        }
  } catch {
    return {
      enabled: false,
      maxPostsPerGroupPerDay: 2,
      preventDuplicates: true,
      requireApproval: true
    }
  }
})

useEffect(() => {
  localStorage.setItem(
    'gramgpt_coordinator_settings',
    JSON.stringify(coordinatorSettings)
  )
}, [coordinatorSettings])


useEffect(() => {
  async function loadCoordinatorSettings() {
    try {
      const response = await fetch(
        `${API_URL}/api/coordinator/settings`
      )

      if (!response.ok) {
        throw new Error('Не вдалося завантажити налаштування')
      }

      const settings = await response.json()
      setCoordinatorSettings(settings)
    } catch (error) {
      console.error(
        'Помилка завантаження Account Coordinator:',
        error
      )
    }
  }

  loadCoordinatorSettings()
}, [])



useEffect(() => {
  async function loadCoordinatorGroups() {
    try {
      const response = await fetch(
        `${API_URL}/api/coordinator/groups`
      )

      if (!response.ok) {
        throw new Error('Не вдалося завантажити Telegram-групи')
      }

      const groups = await response.json()
      setCoordinatorGroups(groups)
    } catch (error) {
      console.error(
        'Помилка завантаження Telegram-груп:',
        error
      )
    }
  }

  loadCoordinatorGroups()
}, [])


async function toggleCoordinatorGroup(groupId, enabled) {
  try {
    const response = await fetch(
      `${API_URL}/api/coordinator/groups/${groupId}/status`,
      {
        method: 'PATCH',
        headers: {
          'Content-Type': 'application/json'
        },
        body: JSON.stringify({ enabled })
      }
    )

    const result = await response.json()

    if (!response.ok) {
      throw new Error(
        typeof result.detail === 'string'
          ? uiError(result.detail)
          : 'Не вдалося змінити статус групи'
      )
    }

    setCoordinatorGroups(previous =>
      previous.map(group =>
        group.id === groupId
          ? { ...group, enabled: result.enabled }
          : group
      )
    )
  } catch (error) {
    return failedAction(error)
  }
}

async function assignCoordinatorGroup(groupId, accountId) {
  try {
    const response = await fetch(
      `${API_URL}/api/coordinator/groups/${groupId}/assign`,
      {
        method: 'PATCH',
        headers: {
          'Content-Type': 'application/json'
        },
        body: JSON.stringify({
          account_id: accountId ? Number(accountId) : null
        })
      }
    )

    const result = await response.json()

    if (!response.ok) {
      throw new Error(
        typeof result.detail === 'string'
          ? uiError(result.detail)
          : 'Не вдалося призначити акаунт'
      )
    }

    setCoordinatorGroups(previous =>
      previous.map(group =>
        group.id === groupId
          ? {
              ...group,
              assigned_account_id: result.assigned_account_id
            }
          : group
      )
    )
  } catch (error) {
    return failedAction(error)
  }
}

async function addCoordinatorGroup() {
  const username = newCoordinatorGroup.trim()

  const errors = validate([
    ['group', !username, 'Введіть @username або посилання на Telegram-групу.'],
    ['group', username && !isTelegramName(username), 'Вкажіть @username (5–32 символи: латиниця, цифри, _) або посилання https://t.me/назва.'],
  ])
  setCoordinatorGroupErrors(errors)
  if (hasErrors(errors)) {
    focusFirstInvalid()
    return failedAction(summary(errors))
  }

  setAddingCoordinatorGroup(true)

  try {
    const response = await fetch(
      `${API_URL}/api/coordinator/groups`,
      {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json'
        },
        body: JSON.stringify({ username })
      }
    )

    const result = await response.json()

    if (!response.ok) {
      throw new Error(
        typeof result.detail === 'string'
          ? uiError(result.detail)
          : 'Не вдалося додати групу'
      )
    }

    setCoordinatorGroups(previous => [result, ...previous])
    setNewCoordinatorGroup('')
  } catch (error) {
    return failedAction(error)
  } finally {
    setAddingCoordinatorGroup(false)
  }
}

async function saveCoordinatorSettings() {
  try {
    const response = await fetch(
      `${API_URL}/api/coordinator/settings`,
      {
        method: 'PUT',
        headers: {
          'Content-Type': 'application/json'
        },
        body: JSON.stringify(coordinatorSettings)
      }
    )

    if (!response.ok) {
      throw new Error('Не вдалося зберегти налаштування')
    }
  } catch (error) {
    return failedAction(error)
  }
}

const [recruiterScenario, setRecruiterScenario] = useState(
  () => localStorage.getItem('gramgpt_recruiter_scenario') || 'monitor'
)

useEffect(() => {
  localStorage.setItem('gramgpt_recruiter_scenario', recruiterScenario)
}, [recruiterScenario])

const [recruiterAccountId, setRecruiterAccountId] = useState(
  () => localStorage.getItem('gramgpt_recruiter_account') || ''
)

useEffect(() => {
  localStorage.setItem(
    'gramgpt_publisher_account',
    publisherAccountId
  )
}, [publisherAccountId])

useEffect(() => {
  localStorage.setItem(
    'gramgpt_recruiter_account',
    recruiterAccountId
  )
}, [recruiterAccountId])
  // Незбережені налаштування форми коментування відновлюються з локальної чернетки браузера.
  const [neuroDraft] = useState(() => readDraft('neuro.form')?.value ?? {})
  const neuroDraftValue = (name, fallback) => Object.hasOwn(neuroDraft, name) ? neuroDraft[name] : fallback
  const [channelsText, setChannelsText] = useState(() => neuroDraftValue('channelsText', ''))
  const [channelValidation, setChannelValidation] = useState('')
  const [validatedChannels, setValidatedChannels] = useState([]) 
  const [databaseChannels, setDatabaseChannels] = useState([])
  const [channelsLoading, setChannelsLoading] = useState(false)
  const [channelPosts, setChannelPosts] = useState([])
  const [postsLoading, setPostsLoading] = useState(false)
  const [selectedChannelId, setSelectedChannelId] = useState(null)
  const [keywordsText, setKeywordsText] = useState(() => neuroDraftValue('keywordsText', ''))
  const [channelSource, setChannelSource] = useState(() => neuroDraftValue('channelSource', 'manual'))
  const [commentMode, setCommentMode] = useState(() => neuroDraftValue('commentMode', 'random'))
  const [probability, setProbability] = useState(() => neuroDraftValue('probability', 30))
  const [workMode, setWorkMode] = useState(() => neuroDraftValue('workMode', 'quantity'))
  const [maxComments, setMaxComments] = useState(() => neuroDraftValue('maxComments', 100))
  const [maxPerAccount, setMaxPerAccount] = useState(() => neuroDraftValue('maxPerAccount', 0))
  const [maxPerChannel, setMaxPerChannel] = useState(() => neuroDraftValue('maxPerChannel', 0))
  const [minWords, setMinWords] = useState(() => neuroDraftValue('minWords', 0))
  const [postMode, setPostMode] = useState(() => neuroDraftValue('postMode', 'new'))
  const [promptMode, setPromptMode] = useState(() => neuroDraftValue('promptMode', 'ai'))
  const [promptType, setPromptType] = useState(() => neuroDraftValue('promptType', 'positive'))
  const [commentLength, setCommentLength] = useState(() => neuroDraftValue('commentLength', 'short'))
  const [customPrompt, setCustomPrompt] = useState(() => neuroDraftValue('customPrompt', ''))
  const [myPrompts, setMyPrompts] = useState([])
  const [languageMode, setLanguageMode] = useState(() => neuroDraftValue('languageMode', 'manual'))
  const [manualLanguage, setManualLanguage] = useState(() => neuroDraftValue('manualLanguage', 'ru'))
  const [workingHours, setWorkingHours] = useState(() => neuroDraftValue('workingHours', 'always'))
  const [autoResponder, setAutoResponder] = useState(() => neuroDraftValue('autoResponder', false))
  const [autoResponderText, setAutoResponderText] = useState(() => neuroDraftValue('autoResponderText', ''))
  const [neuroDialogues, setNeuroDialogues] = useState(() => neuroDraftValue('neuroDialogues', false))
  const [minDelay, setMinDelay] = useState(() => neuroDraftValue('minDelay', 30))
  const [recommendedDelay, setRecommendedDelay] = useState(() => neuroDraftValue('recommendedDelay', 120))
  const [maxDelay, setMaxDelay] = useState(() => neuroDraftValue('maxDelay', 156))
  const [floodWait, setFloodWait] = useState(() => neuroDraftValue('floodWait', 120))
  const [floodCount, setFloodCount] = useState(() => neuroDraftValue('floodCount', 3))
  const [stickers, setStickers] = useState(() => neuroDraftValue('stickers', false))
  const [imageComment, setImageComment] = useState(() => neuroDraftValue('imageComment', false))
  const [writeAsChannel, setWriteAsChannel] = useState(() => neuroDraftValue('writeAsChannel', false))
  const [deleteControl, setDeleteControl] = useState(() => neuroDraftValue('deleteControl', false))
  const [specialSettings, setSpecialSettings] = useState(() => neuroDraftValue('specialSettings', false))
  const [presetName, setPresetName] = useState(() => neuroDraftValue('presetName', ''))
  const [editingPresetId, setEditingPresetId] = useState(() => neuroDraftValue('editingPresetId', null))
  const [presets, setPresets] = useState([])
  const [presetErrors, setPresetErrors] = useState({})
  const neuroForm = useDraftSnapshot('neuro.form', { channelsText, keywordsText, channelSource, commentMode, probability, workMode, maxComments, maxPerAccount, maxPerChannel, minWords, postMode, promptMode, promptType, commentLength, customPrompt, languageMode, manualLanguage, workingHours, autoResponder, autoResponderText, neuroDialogues, minDelay, recommendedDelay, maxDelay, floodWait, floodCount, stickers, imageComment, writeAsChannel, deleteControl, specialSettings, presetName, editingPresetId })
  const [selectedPresetIds, setSelectedPresetIds] = useState([])
  const [presetSearch, setPresetSearch] = useState('')
  const [presetSort, setPresetSort] = useState('newest')
  const [presetListOpen, setPresetListOpen] = useState(true)
  const [importPreview, setImportPreview] = useState(null)
  const [runs, setRuns] = useState([])
  const [searchAccount, setSearchAccount] = useState('')
  const [countryFilter, setCountryFilter] = useState('all')
  const [roleFilter, setRoleFilter] = useState('all')
  const [accountId, setAccountId] = useState('')
  const [postLink, setPostLink] = useState('')
  const [comments, setComments] = useState([])
  const [loadingComments, setLoadingComments] = useState(false)
  const [error, setError] = useState('')
  const [importMessage, setImportMessage] = useState('')
  const [applySuccessMessage, setApplySuccessMessage] = useState('')

  const promptOptions = [
    { value: 'positive', label: 'Позитивний коментар' },
    { value: 'intimate', label: 'Довірливий тон' },
    { value: 'emotional', label: 'Емоційна відповідь' },
    { value: 'question', label: 'Запитання до автора' },
    { value: 'review', label: 'Короткий відгук' },
    { value: 'analytical', label: 'Аналітичний підхід' },
  ]

  useEffect(() => {
    async function loadAccounts() {
      try {
        const response = await fetch(`${API_URL}/api/accounts`)
        if (!response.ok) throw new Error('Не вдалося завантажити акаунти')

        const data = await response.json()
        setAccounts(data)

        const connected = data.filter(
          account => account.status === 'connected'
        )

        if (connected.length > 0) {
          setAccountId(String(connected[0].id))
        }
      } catch (err) {
        setError(uiError(err.message))
      }
    }

    loadAccounts()

    async function loadPresets() {
      try {
        const response = await fetch(`${API_URL}/api/neuro-presets`)

        if (!response.ok) {
          throw new Error('Не вдалося завантажити пресети')
        }

        const data = await response.json()
        setPresets(data)
      } catch (err) {
        setError(uiError(err.message))
      }
    }

    loadPresets()
  }, [])

  const connectedAccounts = accounts.filter(
    account => account.status === 'connected'
  )

  const filteredAccounts = connectedAccounts.filter(account => {
    const search = searchAccount.toLowerCase()
    const matchesSearch =
      String(account.id).includes(search) ||
      (account.phone || '').toLowerCase().includes(search) ||
      (account.name || '').toLowerCase().includes(search)

    return matchesSearch
  })

  const channels = channelsText
    .split('\n')
    .map(channel => channel.trim())
    .filter(Boolean)

  function toggleAccount(id) {
    setSelectedAccounts(previous =>
      previous.includes(id)
        ? previous.filter(item => item !== id)
        : [...previous, id]
    )
  }

const publisherAccount = connectedAccounts.find(
  account => String(account.id) === publisherAccountId
)

const recruiterAccount = connectedAccounts.find(
  account => String(account.id) === recruiterAccountId
)

const accountsReady =
  Boolean(publisherAccount) &&
  Boolean(recruiterAccount) &&
  publisherAccountId !== recruiterAccountId


  function selectAllAccounts() {
    setSelectedAccounts(filteredAccounts.map(account => account.id))
  }

  function removeAllAccounts() {
    setSelectedAccounts([])
  }

  function handleImport(event) {
    const file = event.target.files?.[0]
    if (!file) return

    const reader = new FileReader()

    reader.onload = () => {
      try {
        const data = JSON.parse(reader.result)
        const importedAccounts = Array.isArray(data)
          ? data
          : data.accounts || []

        const matched = importedAccounts
          .map(item => {
            const found = accounts.find(
              account =>
                String(account.id) === String(item.id) ||
                account.phone === item.phone
            )
            return found?.id
          })
          .filter(Boolean)

        setSelectedAccounts(matched)
        setImportMessage(
          `Імпортовано. Знайдено акаунтів у базі: ${matched.length}`
        )
      } catch {
        setImportMessage('Помилка: файл має бути коректним JSON')
      }
    }

    reader.readAsText(file)
    event.target.value = ''
  }

async function savePreset(nameOverride, forceCreate = false) {
  const nameToSave =
    typeof nameOverride === 'string'
      ? nameOverride.trim()
      : presetName.trim()

  const errors = validate([
    ['presetName', !nameToSave, 'Введіть назву набору налаштувань.'],
    ['presetName', nameToSave.length > 100, 'Назва має містити не більше 100 символів.'],
    ['minDelay', Number(minDelay) > Number(maxDelay), 'Мінімальна затримка не може перевищувати максимальну.'],
  ])
  setPresetErrors(errors)
  if (hasErrors(errors)) {
    focusFirstInvalid()
    return failedAction(summary(errors))
  }

  const settings = {
    selectedAccounts,
    channelsText,
    keywordsText,
    channelSource,
    commentMode,
    probability,
    workMode,
    maxComments,
    maxPerAccount,
    maxPerChannel,
    minWords,
    postMode,
    promptMode,
    promptType,
    customPrompt,
    myPrompts,
    languageMode,
    manualLanguage,
    workingHours,
    autoResponder,
    autoResponderText,
    neuroDialogues,
    minDelay,
    recommendedDelay,
    maxDelay,
    floodWait,
    floodCount,
    stickers,
    imageComment,
    writeAsChannel,
    deleteControl,
    specialSettings
  }

  try {
    const isEditing = !forceCreate && editingPresetId !== null

    const url = isEditing
      ? `${API_URL}/api/neuro-presets/${editingPresetId}`
      : `${API_URL}/api/neuro-presets`

    const response = await fetch(url, {
      method: isEditing ? 'PUT' : 'POST',
      headers: {
        'Content-Type': 'application/json'
      },
      body: JSON.stringify({
        name: nameToSave,
        settings
      })
    })

    if (!response.ok) {
      throw new Error('Не вдалося зберегти пресет')
    }

    const savedPreset = await response.json()

    if (isEditing) {
      setPresets(prev =>
        prev.map(p =>
          p.id === savedPreset.id ? savedPreset : p
        )
      )
    } else {
      setPresets(prev => [...prev, savedPreset])
    }

    setPresetName('')
    setEditingPresetId(null)
    setError('')
    neuroForm.clear()
    revealCreated(`[data-preset-id="${savedPreset.id}"]`)
    setImportMessage(
      isEditing
        ? 'Пресет успішно оновлено'
        : 'Новий пресет успішно створено'
    )
  } catch (err) {
    setError(uiError(err.message))
    return failedAction(err)
  }
}
function exportPresets() {
  const data = JSON.stringify(presets, null, 2)

  const blob = new Blob([data], {
    type: 'application/json'
  })

  const url = URL.createObjectURL(blob)
  const link = document.createElement('a')

  link.href = url
  link.download = 'gramgpt-presets.json'
  link.click()

  URL.revokeObjectURL(url)

  setImportMessage('Пресети успішно експортовано')
}
function exportSelectedPresets() {
  if (selectedPresetIds.length === 0) {
    setError('Спочатку виберіть пресети для експорту.')
    return
  }

  const selectedPresets = presets.filter(preset =>
    selectedPresetIds.includes(preset.id)
  )

  const data = JSON.stringify(selectedPresets, null, 2)

  const blob = new Blob([data], {
    type: 'application/json'
  })

  const url = URL.createObjectURL(blob)
  const link = document.createElement('a')

  link.href = url
  link.download = 'gramgpt-selected-presets.json'
  link.click()

  URL.revokeObjectURL(url)

  setImportMessage(
    `Експортовано пресетів: ${selectedPresets.length}`
  )
  setError('')
}
function toggleAllPresets() {
  if (selectedPresetIds.length === presets.length) {
    setSelectedPresetIds([])
  } else {
    setSelectedPresetIds(presets.map(preset => preset.id))
  }
}
async function importPresets(event) {
  const file = event.target.files?.[0]

  if (!file) return

  try {
    const text = await file.text()
    const importedPresets = JSON.parse(text)

    if (!Array.isArray(importedPresets)) {
      throw new Error('Некоректний формат файлу')
    }

    const existingNames = new Set(
      presets.map(preset => preset.name.trim().toLowerCase())
    )

    const validPresets = []
    let skippedCount = 0

    for (const preset of importedPresets) {
      if (
        typeof preset.name !== 'string' ||
        !preset.name.trim() ||
        typeof preset.settings !== 'object' ||
        preset.settings === null ||
        Array.isArray(preset.settings)
      ) {
        skippedCount++
        continue
      }

      const normalizedName = preset.name.trim().toLowerCase()

      if (existingNames.has(normalizedName)) {
        skippedCount++
        continue
      }

      existingNames.add(normalizedName)

      validPresets.push({
        name: preset.name.trim(),
        settings: preset.settings
      })
    }

    setImportPreview({
      presets: validPresets,
      skippedCount
    })

    setError('')
    setImportMessage('')

  } catch (err) {
    setError(uiError(err.message, 'Не вдалося прочитати файл'))
    setImportPreview(null)
  } finally {
    event.target.value = ''
  }
}
async function confirmImportPresets() {
  if (!importPreview || importPreview.presets.length === 0) {
    setImportPreview(null)
    return cancelledAction
  }

  try {
    let importedCount = 0

    for (const preset of importPreview.presets) {
      const response = await fetch(`${API_URL}/api/neuro-presets`, {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json'
        },
        body: JSON.stringify(preset)
      })

      if (!response.ok) {
        throw new Error('Помилка імпорту пресета')
      }

      const savedPreset = await response.json()

      setPresets(prev => [...prev, savedPreset])
      importedCount++
    }

    setImportMessage(
      `Імпортовано: ${importedCount}. Пропущено: ${importPreview.skippedCount}.`
    )

    setError('')
    setImportPreview(null)

  } catch (err) {
    setError(uiError(err.message, 'Не вдалося імпортувати пресети'))
    return failedAction(err)
  }
}
async function duplicatePreset(preset) {
  const newName = `${preset.name} (copy)`

  try {
    const response = await fetch(`${API_URL}/api/neuro-presets`, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json'
      },
      body: JSON.stringify({
        name: newName,
        settings: preset.settings
      })
    })

    if (!response.ok) {
      throw new Error('Не вдалося скопіювати пресет')
    }

    const savedPreset = await response.json()

    setPresets(prev => [...prev, savedPreset])
    setImportMessage(`Створено копію: ${newName}`)
    setError('')
  } catch (err) {
    setError(uiError(err.message))
    return failedAction(err)
  }
}
function editPreset(preset) {
  applyPreset(preset)
  setPresetName(preset.name)
  setEditingPresetId(preset.id)
  setImportMessage(`Редагуєш пресет "${preset.name}"`)
}

async function loadChannelPosts(channel) {
  const account = accounts.find(
    item => item.status === 'connected'
  )

  if (!account) {
    return failedAction('Спочатку підключіть Telegram-акаунт у розділі «Акаунти».')
  }

  setSelectedChannelId(channel.id)
  setChannelPosts([])
  setPostsLoading(true)

  try {
    const response = await fetch(
      `${API_URL}/api/channels/${channel.id}/posts?account_id=${account.id}&limit=10`
    )

    if (!response.ok) {
      const data = await response.json().catch(() => ({}))
      throw new Error(uiError(data.detail, 'Не вдалося отримати дописи'))
    }

    const data = await response.json()
    setChannelPosts(data.posts)
  } catch (error) {
    return failedAction(error)
  } finally {
    setPostsLoading(false)
  }
}

function deleteDatabaseChannel(channel) {
  undoableDelete({
    title: `Канал @${channel.username} видалено з бази`,
    apply: () => setDatabaseChannels(current => current.filter(item => item.id !== channel.id)),
    restore: () => loadDatabaseChannels(true),
    commit: async () => {
      const response = await fetch(`${API_URL}/api/channels/${channel.id}`, { method: 'DELETE' })
      if (!response.ok) throw new Error('Не вдалося видалити канал.')
    },
    done: () => loadDatabaseChannels(true),
  })
}

async function loadDatabaseChannels(quiet = false) {
  if (!quiet) setChannelsLoading(true)

  try {
    const response = await fetch(`${API_URL}/api/channels`)

    if (!response.ok) {
      throw new Error('Не вдалося завантажити канали')
    }

    const data = await response.json()
    setDatabaseChannels(data)
  } catch (error) {
    if (quiet) return
    console.error('Помилка завантаження каналів:', error)
    setError(uiError(error.message))
  } finally {
    if (!quiet) setChannelsLoading(false)
  }
}

async function saveChannelsToDatabase() {
  if (validatedChannels.length === 0) {
    setChannelValidation('Спочатку натисніть «Перевірити канали».')
    return failedAction('Спочатку натисніть «Перевірити канали».')
  }

  setChannelsLoading(true)

  let saved = 0
  let existing = 0
  let failed = 0

  try {
    for (const channel of validatedChannels) {
      try {
        const response = await fetch(`${API_URL}/api/channels`, {
          method: 'POST',
          headers: {
            'Content-Type': 'application/json'
          },
          body: JSON.stringify({
            username: channel.replace(/^@/, '')
          })
        })

        if (response.ok) {
          saved++
        } else {
          const data = await response.json().catch(() => ({}))

          if (data.detail === 'Channel already exists') {
            existing++
          } else {
            failed++
          }
        }
      } catch {
        failed++
      }
    }

    setChannelValidation(
      `Збережено: ${saved}. Уже в базі: ${existing}. Помилок: ${failed}.`
    )

    await loadDatabaseChannels()
    if (failed) return failedAction(`Не вдалося зберегти канали. Помилок: ${failed}.`)
  } finally {
    setChannelsLoading(false)
  }
}

function validateChannels() {
  const lines = channelsText
    .split(/\r?\n/)
    .map(line => line.trim())
    .filter(Boolean)

  const valid = []
  const invalid = []
  const seen = new Set()

  lines.forEach(line => {
    const match =
      line.match(/^(?:https?:\/\/)?(?:www\.)?t\.me\/([A-Za-z][A-Za-z0-9_]{4,31})\/?$/i) ||
      line.match(/^@?([A-Za-z][A-Za-z0-9_]{4,31})$/)

    if (!match) {
      invalid.push(line)
      return
    }

    const username = match[1].toLowerCase()

    if (!seen.has(username)) {
      seen.add(username)
      valid.push(`@${match[1]}`)
    }
  })
  setValidatedChannels(valid)

  setChannelValidation(
    `Розпізнано каналів: ${valid.length}. Некоректних рядків: ${invalid.length}.`
  )
}
function applyPreset(preset) {
  const settings = preset.settings || preset

  setSelectedAccounts(settings.selectedAccounts || [])
  setChannelsText(settings.channelsText || '')
  setKeywordsText(settings.keywordsText || '')
  setChannelSource(settings.channelSource || 'manual')
  setCommentMode(settings.commentMode || 'random')
  setProbability(settings.probability ?? 30)
  setWorkMode(settings.workMode || 'quantity')
  setMaxComments(settings.maxComments ?? 100)
  setMaxPerAccount(settings.maxPerAccount ?? 0)
  setMaxPerChannel(settings.maxPerChannel ?? 0)
  setMinWords(settings.minWords ?? 0)
  setPostMode(settings.postMode || 'new')
  setPromptMode(settings.promptMode || 'system')
  setPromptType(settings.promptType || 'positive')
  setCustomPrompt(settings.customPrompt || '')
  setMyPrompts(settings.myPrompts || [])
  setLanguageMode(settings.languageMode || 'auto')
  setManualLanguage(settings.manualLanguage || '')
  setWorkingHours(settings.workingHours || 'always')
  setAutoResponder(settings.autoResponder ?? false)
  setAutoResponderText(settings.autoResponderText || '')
  setNeuroDialogues(settings.neuroDialogues ?? false)
  setMinDelay(settings.minDelay ?? 30)
  setRecommendedDelay(settings.recommendedDelay ?? 120)
  setMaxDelay(settings.maxDelay ?? 120)
  setFloodWait(settings.floodWait ?? 120)
  setFloodCount(settings.floodCount ?? 3)
  setStickers(settings.stickers ?? false)
  setImageComment(settings.imageComment ?? false)
  setWriteAsChannel(settings.writeAsChannel ?? false)
  setDeleteControl(settings.deleteControl ?? false)
  setSpecialSettings(settings.specialSettings ?? false)

  setPresetListOpen(false)
  setError('')
  setApplySuccessMessage(`Налаштування пресету «${preset.name}» успішно застосовано`)
}

function deletePresetsWithUndo(ids, title) {
  const removed = presets.filter(preset => ids.includes(preset.id))
  setError('')
  undoableDelete({
    title,
    apply: () => {
      setPresets(prev => prev.filter(preset => !ids.includes(preset.id)))
      setSelectedPresetIds(prev => prev.filter(id => !ids.includes(id)))
    },
    restore: () => setPresets(prev => [...prev.filter(preset => !ids.includes(preset.id)), ...removed]),
    commit: async () => {
      for (const id of ids) {
        const response = await fetch(`${API_URL}/api/neuro-presets/${id}`, { method: 'DELETE' })
        if (!response.ok && response.status !== 404) throw new Error(`Не вдалося видалити пресет ID ${id}.`)
      }
    },
  })
}

function deletePreset(id) {
  const preset = presets.find(item => item.id === id)
  deletePresetsWithUndo([id], `Пресет «${preset?.name ?? id}» видалено`)
}

function deleteSelectedPresets() {
  if (selectedPresetIds.length === 0) {
    return failedAction('Спочатку виберіть пресети для видалення.')
  }
  const confirmed = window.confirm(
    `Видалити вибрані пресети (${selectedPresetIds.length})? Протягом 7 секунд видалення можна скасувати.`
  )
  if (!confirmed) return cancelledAction
  deletePresetsWithUndo([...selectedPresetIds], `Видалено пресетів: ${selectedPresetIds.length}`)
}
  function addPrompt() {
    if (!customPrompt.trim()) return

    setMyPrompts(previous => [
      ...previous,
      {
        id: Date.now(),
        text: customPrompt.trim(),
      },
    ])
    setCustomPrompt('')
  }

  function parsePostLink(link) {
    const match = link.trim().match(
      /(?:https?:\/\/)?t\.me\/(?:s\/)?([^/?#]+)\/(\d+)/
    )

    if (!match) {
      throw new Error('Встав правильне посилання на допис Telegram')
    }

    return {
      channel: match[1],
      postId: Number(match[2]),
    }
  }

  async function loadComments(event) {
    event.preventDefault()
    setError('')
    setComments([])

    if (!accountId) {
      setError('Спочатку виберіть підключений акаунт.')
      return failedAction('Спочатку виберіть підключений акаунт.')
    }

    setLoadingComments(true)

    try {
      const { channel, postId } = parsePostLink(postLink)

      const response = await fetch(
        `${API_URL}/api/accounts/${accountId}/comments`,
        {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            channel,
            post_id: postId,
          }),
        }
      )

      const data = await response.json()

      if (!response.ok) {
        throw new Error(uiError(data.detail, 'Не вдалося отримати коментарі'))
      }

      setComments(data.comments || [])
    } catch (err) {
      setError(uiError(err.message, 'Помилка завантаження'))
      return failedAction(err)
    } finally {
      setLoadingComments(false)
    }
  }

useEffect(() => {
  async function loadCommentDrafts() {
    try {
      const response = await fetch(
        `${API_URL}/api/comment-drafts`
      )

      if (!response.ok) {
        throw new Error('Не вдалося завантажити чернетки')
      }

      const drafts = await response.json()

      const restoredComments = {}

      drafts.forEach(draft => {
        const postKey = `${draft.channel}:${draft.post_id}`
        restoredComments[postKey] = draft.text
      })

      setGeneratedComments(previous => ({
        ...restoredComments,
        ...previous
      }))
    } catch (error) {
      console.error('Помилка завантаження чернеток:', error)
    }
  }

  loadCommentDrafts()
}, [])
  async function loadMonitoredPosts() {
    try {
      const response = await fetch(`${API_URL}/api/monitor/posts`)

      if (!response.ok) {
        throw new Error('Не вдалося завантажити дописи')
      }

      const data = await response.json()
      setMonitoredPosts(data)
    } catch (err) {
      console.error('Помилка завантаження дописів:', err)
    }
  }

  async function checkMonitorStatus() {
    try {
      const response = await fetch(`${API_URL}/api/monitor/status`)

      if (!response.ok) {
        throw new Error('Не вдалося отримати статус моніторингу')
      }

      const data = await response.json()
      setMonitorRunning(data.running)
      setMonitorLastError(data.last_error)
      if (data.comment_mode) {
      setCommentMode(data.comment_mode)
}
    } catch (err) {
      console.error('Помилка перевірки статусу:', err)
      setMonitorRunning(false)
    }
  }

  useEffect(() => {
    function refresh() {
      checkMonitorStatus()
      loadMonitoredPosts()
      loadDatabaseChannels(true)
    }
    refresh()
    const interval = setInterval(refresh, 5000)
    return () => clearInterval(interval)
  }, [])

  async function stopMonitoring() {
    try {
      const response = await fetch(`${API_URL}/api/monitor/stop`, {
        method: 'POST'
      })

      const data = await response.json()

      if (!response.ok) {
        throw new Error(uiError(data.detail, 'Не вдалося зупинити моніторинг'))
      }

      setError('')
      setApplySuccessMessage(data.message)
    } catch (err) {
      setError(uiError(err.message))
      return failedAction(err)
    }
  }

  async function startMonitoring() {
      if (recruiterScenario === 'manual') {
    const message = 'Зараз вибрано ручний режим. Для запуску моніторингу змініть сценарій роботи.'
    return failedAction(message)
  }
      if (!recruiterAccountId || !recruiterAccount) {
              const message = 'Спочатку виберіть підключений акаунт із роллю рекрутингу або моніторингу'
              return failedAction(message)
            }
    try {
            const keywords = keywordsText
        .split('\n')
        .map(word => word.trim())
        .filter(Boolean)

      const settingsResponse = await fetch(`${API_URL}/api/monitor/settings`, {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json'
        },
        body: JSON.stringify({
          comment_mode: commentMode,
          keywords
        })
      })

      if (!settingsResponse.ok) {
        throw new Error('Не вдалося застосувати налаштування моніторингу')
      }
      const response = await fetch(`${API_URL}/api/monitor/start`, {
        method: 'POST', headers: {
            'Content-Type': 'application/json'
          },
          body: JSON.stringify({
            account_id: Number(recruiterAccountId),
            channel_ids: channelSource === 'manual'
              ? databaseChannels
                  .filter(channel =>
                    validatedChannels.some(name =>
                      name.replace(/^@/, '').toLowerCase() ===
                      channel.username.toLowerCase()
                    )
                  )
                  .map(channel => channel.id)
              : channelSource === 'database' && selectedChannelId !== null
                ? [selectedChannelId]
                : []
          }),
      })

      const data = await response.json()

      if (!response.ok) {
        throw new Error(uiError(data.detail, 'Не вдалося запустити моніторинг'))
      }

      setError('')
      setApplySuccessMessage(data.message)
    } catch (err) {
      setError(uiError(err.message))
      return failedAction(err)
    }
  }

  async function saveMonitorSettings() {
    try {
      const keywords = keywordsText
        .split('\n')
        .map(word => word.trim())
        .filter(Boolean)

      const response = await fetch(`${API_URL}/api/monitor/settings`, {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json'
        },
        body: JSON.stringify({
          comment_mode: commentMode,
          keywords
        })
      })

      if (!response.ok) {
        throw new Error('Не вдалося зберегти налаштування моніторингу')
      }

      setApplySuccessMessage(
        'Налаштування моніторингу успішно передано на сервер'
      )
    } catch (err) {
      setError(uiError(err.message))
      return failedAction(err)
    }
  }

  function createDraftRun() {
    setError('')

    if (selectedAccounts.length === 0) {
      setError('Вибери хоча б один підключений акаунт')
      return
    }

    if (channels.length === 0) {
      setError('Додай хоча б один цільовий канал')
      return
    }

    const run = {
      id: Date.now(),
      date: new Date().toLocaleString('uk-UA'),
      accounts: selectedAccounts.length,
      channels: channels.length,
      status: 'Чернетка',
      comments: maxComments,
    }

    setRuns(previous => [run, ...previous])
  }

  const keywords = keywordsText
    .split('\n')
    .map(word => word.trim().toLowerCase())
    .filter(Boolean)

  const filteredMonitoredPosts =
    commentMode === 'keywords' && keywords.length > 0
      ? monitoredPosts.filter(post =>
          keywords.some(word =>
            (post.text || '').toLowerCase().includes(word)
          )
        )
      : monitoredPosts

const commentLengthSelector = (
  <div className="rounded-xl border border-white/10 bg-[#111827] p-4">
    <p className="mb-3 text-sm font-medium text-white">
      Довжина AI-коментаря
    </p>

    <div className="grid grid-cols-3 gap-2">
      {[
        ['short', 'Короткий'],
        ['medium', 'Середній'],
        ['long', 'Довгий']
      ].map(([value, label]) => (
        <ActionButton
          key={value}
          type="button"
          onClick={() => setCommentLength(value)}
          className={`rounded-lg px-3 py-2 text-sm transition ${
            commentLength === value
              ? 'bg-[#a3ff12] font-semibold text-black'
              : 'border border-white/10 bg-white/5 text-gray-300 hover:bg-white/10'
          }`}
        >
          {label}
        </ActionButton>
      ))}
    </div>
  </div>
)



async function generateAIComment(post) {
    if (recruiterScenario !== 'ai_drafts') {
    return failedAction('Для генерації AI-чернеток виберіть сценарій «Моніторинг + AI-чернетки відповідей».')
  }
  const postKey = `${post.channel}:${post.post_id}`

  setGeneratingCommentId(postKey)

  try {
    const response = await fetch(
      `${API_URL}/api/ai/generate-comment`,
      {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json'
        },
        body: JSON.stringify({
          post_text: post.text || '',
          prompt_type: promptMode === 'custom' ? 'natural' : promptType,
          language: languageMode === 'auto' ? 'auto' : manualLanguage,
          custom_prompt: promptMode === 'ai' ? '' : customPrompt,
          comment_length: commentLength
        })
      }
    )

    if (!response.ok) {
      throw new Error('Не вдалося згенерувати коментар')
    }

    const data = await response.json()
    const comment = String(data.comment || '').trim()

    const shouldSkip =
      /^(ПРОПУСТИТЬ|Допис пропущено)[.!]?\s*$/i.test(comment)

if (!shouldSkip && comment) {
  const saveResponse = await fetch(
    `${API_URL}/api/comment-drafts`,
    {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json'
      },
      body: JSON.stringify({
        channel: post.channel,
        post_id: post.post_id,
        text: comment
      })
    }
  )

  if (!saveResponse.ok) {
    throw new Error('Не вдалося зберегти чернетку')
  }
}

setGeneratedComments(previous => ({
  ...previous,
  [postKey]: shouldSkip ? '' : comment
}))

  } catch (error) {
    console.error('Gemini error:', error)
    return failedAction(error)
  } finally {
    setGeneratingCommentId(null)
  }
}


  const inputClass =
    'w-full rounded-xl border border-white/10 bg-[#090b0a] px-3.5 py-3 text-sm text-white outline-none focus:border-[#a3ff12]/50'
  const selectClass =
    'w-full rounded-xl border border-white/10 bg-[#090b0a] px-3.5 py-3 text-sm text-white outline-none focus:border-[#a3ff12]/50'
  const buttonClass =
    'rounded-xl border border-white/10 bg-white/[0.04] px-3.5 py-2.5 text-xs font-medium text-gray-300 transition hover:bg-white/[0.08]'
  const greenButton =
    'rounded-xl bg-[#a3ff12] px-4 py-3 text-xs font-bold text-black transition hover:bg-[#b5ff45] disabled:opacity-40'


  return (
    <div className="space-y-5 pb-10">
      <div className="flex flex-wrap items-center justify-between gap-4">
        <div className="flex items-center gap-3">
          <div className="rounded-xl bg-[#a3ff12]/10 p-3 text-[#a3ff12]">
            <MessageSquare size={22} />
          </div>
          <div>
            <h2 className="text-xl font-bold text-white">AI-коментування</h2>
            <p className="mt-1 text-xs text-gray-500">
              Налаштування моніторингу каналів та AI-чернеток коментарів
            </p>
          </div>
        </div>
        <nav className="flex flex-wrap gap-3 text-sm text-[#a3ff12]">
          {[['Accounts', 'Акаунти й ролі'], ['Channels & Chats', 'Каталог і дозволи'],
            ['Task Manager', 'Розклади та зупинка'], ['Analytics', 'Статистика']].map(([page, label]) =>
            <ActionButton key={page} type="button" onClick={() => setActive(page)}>{label}</ActionButton>)}
        </nav>
      </div>
      {applySuccessMessage && (
        <div className="fixed inset-0 z-[10000] flex items-center justify-center bg-black/70 p-4 backdrop-blur-sm">
          <div className="w-full max-w-md rounded-2xl border border-white/10 bg-[#172033] p-6 text-center shadow-2xl">
            <div className="mx-auto mb-4 flex h-12 w-12 items-center justify-center rounded-full bg-[#a3ff12]/10 text-2xl text-[#a3ff12]">
              ✓
            </div>

            <h3 className="text-lg font-semibold text-white">
              Готово!
            </h3>

            <p className="mt-2 text-sm text-gray-300">
              {applySuccessMessage}
            </p>

            <ActionButton
              onClick={() => setApplySuccessMessage('')}
              className="mt-6 rounded-xl bg-[#a3ff12] px-8 py-2.5 text-sm font-semibold text-black hover:bg-[#b7ff45]"
            >
              ОК
            </ActionButton>
          </div>
        </div>
      )}
      {importPreview && (
        <div className="fixed inset-0 z-[9999] flex items-center justify-center bg-black/70 p-4 backdrop-blur-sm">
          <div className="w-full max-w-md rounded-2xl border border-white/10 bg-[#172033] p-5 shadow-2xl space-y-4">
            <div className="flex items-center justify-between">
              <h3 className="text-lg font-semibold text-white">
                Попередній перегляд імпорту
              </h3>

              <ActionButton
                onClick={() => setImportPreview(null)}
                className="text-gray-400 hover:text-white text-xl"
              >
                ×
              </ActionButton>
            </div>

            <div className="flex gap-3">
              <div className="flex-1 rounded-xl bg-white/5 p-3">
                <p className="text-xs text-gray-400">Буде імпортовано</p>
                <p className="text-2xl font-semibold text-green-400">
                  {importPreview.presets.length}
                </p>
              </div>

              <div className="flex-1 rounded-xl bg-white/5 p-3">
                <p className="text-xs text-gray-400">Буде пропущено</p>
                <p className="text-2xl font-semibold text-yellow-400">
                  {importPreview.skippedCount}
                </p>
              </div>
            </div>

            <div className="max-h-60 overflow-y-auto space-y-2">
              {importPreview.presets.map((preset, index) => (
                <div
                  key={`${preset.name}-${index}`}
                  className="rounded-lg border border-white/10 bg-white/5 px-3 py-2 text-sm text-white"
                >
                  {preset.name}
                </div>
              ))}

              {importPreview.presets.length === 0 && (
                <p className="py-4 text-center text-sm text-yellow-400">
                  Немає нових пресетів для імпорту.
                </p>
              )}
            </div>

            <div className="flex gap-2">
              <ActionButton
                onClick={confirmImportPresets}
                disabled={importPreview.presets.length === 0}
                className="flex-1 rounded-xl bg-blue-600 px-4 py-3 text-sm font-medium text-white hover:bg-blue-500 disabled:opacity-40"
              >
                Підтвердити імпорт
              </ActionButton>

              <ActionButton
                onClick={() => setImportPreview(null)}
                className="flex-1 rounded-xl border border-white/10 px-4 py-3 text-sm text-gray-300 hover:bg-white/5"
              >
                Скасувати
              </ActionButton>
            </div>
          </div>
        </div>
      )}
      {error && (
        <div className="rounded-xl border border-red-400/20 bg-red-400/5 p-3 text-xs text-red-300">
          {error}
          <ActionButton
            onClick={() => setError('')}
            className="ml-3 underline"
          >
            Закрити
          </ActionButton>
        </div>
      )}
      {importMessage && (
      <div className="rounded-xl border border-green-400/20 bg-green-400/5 p-3 text-xs text-green-300">
      {importMessage}
      <ActionButton
            onClick={() => setImportMessage('')}
            className="ml-3 underline"
          >
            Закрити
          </ActionButton>
        </div>
      )}

      <div className="mb-6 rounded-2xl border border-white/10 bg-[#111827] p-5">
        <h3 className="mb-2 text-lg font-semibold text-white">
          Ролі акаунтів Telegram
        </h3>

        <p className="mb-4 text-sm text-gray-400">
          Вибери акаунти для тестування та моніторингу.
        </p>

        <div
          className={`mt-4 rounded-xl border p-3 text-sm ${
            accountsReady
              ? 'border-green-400/20 bg-green-400/10 text-green-300'
              : 'border-yellow-400/20 bg-yellow-400/10 text-yellow-300'
          }`}
        >
          {accountsReady
            ? '✓ Обидва Telegram-акаунти підключені та вибрані'
            : '⚠ Вибери два різні підключені Telegram-акаунти'}
        </div>
<div className="mb-5 rounded-xl border border-white/10 bg-[#0b1220] p-4">
  <div className="mb-4 flex items-center justify-between">
    <div>
      <h4 className="font-semibold text-white">
        Координатор акаунтів
      </h4>
      <p className="text-xs text-gray-400">
        Координація груп, лімітів та підтвердження публікацій
      </p>
    </div>

    <input
      type="checkbox"
      checked={coordinatorSettings.enabled}
      onChange={event =>
        setCoordinatorSettings(previous => ({
          ...previous,
          enabled: event.target.checked
        }))
      }
      className="h-5 w-5 accent-lime-400"
    />
  </div>

  <label className="mb-2 block text-sm text-gray-300">
    Максимум публікацій на групу за добу
  </label>

  <input
    type="number"
    min="1"
    max="2"
    value={coordinatorSettings.maxPostsPerGroupPerDay}
    onChange={event =>
      setCoordinatorSettings(previous => ({
        ...previous,
        maxPostsPerGroupPerDay: Math.max(
          1,
          Math.min(2, Number(event.target.value) || 1)
        )
      }))
    }
    className="mb-4 w-full rounded-xl border border-white/10 bg-[#111827] p-3 text-white"
  />

  <label className="mb-3 flex items-center gap-3 text-sm text-gray-300">
    <input
      type="checkbox"
      checked={coordinatorSettings.preventDuplicates}
      onChange={event =>
        setCoordinatorSettings(previous => ({
          ...previous,
          preventDuplicates: event.target.checked
        }))
      }
      className="h-4 w-4 accent-lime-400"
    />
    Не допускати дублювання публікацій
  </label>

  <label className="flex items-center gap-3 text-sm text-gray-300">
    <input
      type="checkbox"
      checked={coordinatorSettings.requireApproval}
      onChange={event =>
        setCoordinatorSettings(previous => ({
          ...previous,
          requireApproval: event.target.checked
        }))
      }
      className="h-4 w-4 accent-lime-400"
    />
    Вимагати підтвердження перед публікацією
  </label>
  
  
<div className="mt-5 border-t border-white/10 pt-5">
  <h4 className="mb-2 font-semibold text-white">
    Групи Telegram
  </h4>

  <p className="mb-3 text-xs text-gray-400">
    Додай групу для моніторингу та керування завданнями
  </p>

  <div className="flex flex-col gap-3 sm:flex-row">
    <input
      type="text"
      value={newCoordinatorGroup} aria-label="Група для координатора"
      {...fieldProps(coordinatorGroupErrors, 'group', 'coordinator')}
      onChange={event => { setNewCoordinatorGroup(event.target.value); setCoordinatorGroupErrors({}) }}
      placeholder="@group або https://t.me/group"
      className="min-w-0 flex-1 rounded-xl border border-white/10 bg-[#111827] p-3 text-white outline-none focus:border-[#a3ff12]"
    />
    <FieldError errors={coordinatorGroupErrors} field="group" prefix="coordinator" />

    <ActionButton
      type="button"
      onClick={addCoordinatorGroup}
      disabled={addingCoordinatorGroup}
      className="rounded-xl border border-[#a3ff12]/40 px-5 py-3 font-medium text-[#a3ff12] transition hover:bg-[#a3ff12]/10 disabled:opacity-50"
    >
      {addingCoordinatorGroup ? 'Додавання…' : 'Додати групу'}
    </ActionButton>
  </div>

  <p className="mt-3 text-xs text-gray-400">
    Груп у поточному списку: {coordinatorGroups.length}
  </p>

<div className="mt-4 flex items-center gap-3">
  <ActionButton
    type="button"
    onClick={loadCoordinatorActivity}
    className="rounded-xl border border-white/20 bg-white/10 px-4 py-2 text-sm text-white transition hover:bg-white/20"
  >
    Журнал активності
  </ActionButton>

  <span className="text-xs text-gray-400">
    Записів завантажено: {coordinatorActivity.length}
  </span>
</div>

<div className="mt-4 space-y-2">
  {coordinatorActivity.length === 0 ? (
    <p className="text-sm text-gray-300">
      Журнал дій поки порожній
    </p>
  ) : (
    coordinatorActivity.map(activity => (
      <div
        key={activity.id}
        className="rounded-xl border border-white/10 bg-white/5 p-3"
      >
        <div className="flex items-center justify-between gap-3">
          <span className="text-sm font-medium text-white">
            {coordinatorTaskTypes[activity.action_type] ?? legacyActivityLabels[activity.action_type] ?? 'Дія координатора'}
          </span>

          <span className="text-xs text-gray-400">
            {coordinatorTaskStates[activity.status] ?? legacyActivityLabels[activity.status] ?? 'Невідомий стан'}
          </span>
        </div>

        <p className="mt-2 text-xs text-gray-400">
          Акаунт: {activity.account_id ?? '—'}
          {' | '}
          Група: {activity.group_id ?? '—'}
        </p>

        <p className="mt-1 text-xs text-gray-500">
          {new Date(activity.created_at).toLocaleString('uk-UA')}
        </p>

        {activity.details && (
          <p className="mt-2 text-xs text-gray-300">
            {activity.details}
          </p>
        )}
      </div>
    ))
  )}
</div>

<div className="mt-4 max-h-64 space-y-2 overflow-y-auto">
  {coordinatorGroups.length === 0 ? (
    <p className="rounded-xl border border-white/10 p-4 text-center text-sm text-gray-400">
      Telegram-групи ще не додані
    </p>
  ) : (
    coordinatorGroups.map(group => (
      <div
        key={group.id}
        className="flex items-center justify-between gap-3 rounded-xl border border-white/10 bg-[#111827] p-3"
      >
        <div className="min-w-0">
          <p className="truncate text-sm font-medium text-white">
            @{group.username}
          </p>

          <p className="mt-1 text-xs text-gray-400">
            Акаунт: {group.assigned_account_id ?? 'Не призначено'}
          </p>

<select
  value={group.assigned_account_id ?? ''}
  onChange={event =>
    assignCoordinatorGroup(group.id, event.target.value)
  }
  className="mt-2 w-full rounded-lg border border-white/10 bg-[#111827] px-3 py-2 text-sm text-white"
>
  <option value="">Не призначено</option>

  {connectedAccounts.map(account => (
    <option key={account.id} value={account.id}>
      {account.name || account.phone} · {accountState(account.id)}
    </option>
  ))}
</select>

        </div>


<ActionButton
  type="button"
  onClick={() =>
    toggleCoordinatorGroup(group.id, !group.enabled)
  }
  className={`shrink-0 rounded-lg border px-3 py-2 text-xs font-medium transition ${
    group.enabled
      ? 'border-green-400/30 bg-green-400/10 text-green-400 hover:bg-green-400/20'
      : 'border-gray-400/30 bg-gray-400/10 text-gray-400 hover:bg-gray-400/20'
  }`}
>
  {group.enabled ? '● Активна' : '○ Вимкнена'}
</ActionButton>

      </div>
    ))
  )}
</div>

</div>


  <ActionButton
  type="button"
  onClick={saveCoordinatorSettings}
  className="mt-5 w-full rounded-xl bg-[#a3ff12] px-4 py-3 font-semibold text-black transition hover:bg-[#baff40]"
>
  Зберегти налаштування координатора
</ActionButton>
</div>
        <AccountRoleSelector accounts={accounts} publisherAccountId={publisherAccountId}
          setPublisherAccountId={setPublisherAccountId} recruiterAccountId={recruiterAccountId}
          setRecruiterAccountId={setRecruiterAccountId}/>

      <div className="mt-4">
        <label className="mb-2 block text-sm text-white">
          Account 2 — Сценарій роботи
        </label>

        <select
          value={recruiterScenario}
          onChange={event => setRecruiterScenario(event.target.value)}
          className="w-full rounded-xl border border-white/10 bg-[#111827] p-3 text-white"
        >
          <option value="monitor">
            Моніторинг Telegram-груп
          </option>

          <option value="ai_drafts">
            Моніторинг + AI-чернетки відповідей
          </option>

          <option value="manual">
            Ручний режим
          </option>
        </select>

        <p className="mt-2 text-xs text-gray-400">
          Обраний сценарій зберігається після оновлення сторінки.
        </p>
      </div>

      </div>
      <Section
        title="Режим коментування"
        description="Вибери принцип відбору дописів для аналізу"
      >
        <div className="grid gap-3 sm:grid-cols-3">
          {[
            ['random', 'Випадково', 'Випадковий відбір'],
            ['keywords', 'За ключовими словами', 'За ключовими словами'],
            ['all', 'Усі дописи', 'Усі відповідні дописи'],
          ].map(([value, label, description]) => (
            <ActionButton
              key={value}
              onClick={() => setCommentMode(value)}
              className={`rounded-xl border p-4 text-left transition ${
                commentMode === value
                  ? 'border-[#a3ff12]/50 bg-[#a3ff12]/[0.06]'
                  : 'border-white/[0.07] bg-white/[0.02]'
              }`}
            >
              <span className="block text-sm font-semibold text-white">
                {label}
              </span>
              <span className="mt-1 block text-[11px] text-gray-500">
                {description}
              </span>
            </ActionButton>
          ))}
        </div>

          {commentMode === 'keywords' && (
            <Field label="Ключові слова">
              <textarea
                className={inputClass}
                rows={3}
                value={keywordsText}
                onChange={event => setKeywordsText(event.target.value)}
                placeholder="Введіть ключові слова, кожне з нового рядка"
              />
            </Field>
          )}

        <Field label={`Ймовірність відбору: ${probability}%`}>
          <input
            type="range"
            min="0"
            max="100"
            value={probability}
            onChange={event => setProbability(Number(event.target.value))}
            className="w-full accent-[#a3ff12]"
          />
          <div className="flex justify-between text-[10px] text-gray-600">
            <span>0%</span>
            <span>100%</span>
          </div>
        </Field>

        <ActionButton
          onClick={() => {
            const name = window.prompt('Введіть назву пресету')
            if (name && name.trim()) {
              return savePreset(name, true)
            }
          }}
          className={greenButton}
        >
          Зберегти пресет
        </ActionButton>
        
        <ActionButton
          type="button"
          onClick={saveMonitorSettings}
          className={greenButton}
        >
          Застосувати налаштування
        </ActionButton>

        <ActionButton
          type="button"
          onClick={startMonitoring}
          className={greenButton}
        >
          Запустити моніторинг
        </ActionButton>

        <div className="mt-4 flex items-center gap-3 rounded-xl border border-white/10 bg-white/[0.03] p-4">
          <span
            className={`h-3 w-3 rounded-full ${
              monitorRunning ? 'bg-green-400' : 'bg-gray-500'
            }`}
          />

          <span className="text-sm font-medium text-white">
            Статус прямого циклу моніторингу:
          </span>

          <span
            className={`text-sm font-semibold ${
              monitorRunning ? 'text-green-400' : 'text-gray-400'
            }`}
          >
            {monitorRunning ? 'Працює' : 'Зупинено'}
          </span>
        </div>
        {monitorLastError && <p role="status" className="text-sm text-amber-300">
          {coordinatorErrors[monitorLastError] ?? 'Помилка прямого циклу моніторингу'}
        </p>}

          <AIAnalysisPanel focusedSource={focusedSource} clearFocus={clearFocus} />

          <details className="mt-6 rounded-2xl border border-white/10 bg-white/[0.03] p-5">
            <summary className="cursor-pointer text-lg font-semibold text-white">
              Знайдені дописи ({filteredMonitoredPosts.length})
            </summary>

          {filteredMonitoredPosts.length === 0 ? (
            <p className="text-sm text-gray-400">
              Поки що дописів немає
            </p>
          ) : (
              <div className="max-h-[400px] overflow-y-auto space-y-3 pr-2">
                {commentLengthSelector}
              {filteredMonitoredPosts.map(post => (
                <div
                  key={post.id}
                  className="rounded-xl border border-white/10 bg-[#151515] p-4"
                >
                  <div className="mb-3 flex items-center justify-between gap-3">
                    <span className="text-sm font-medium text-[#a3ff12]">
                      @{post.channel}
                    </span>

                    <a
                      href={`https://t.me/${post.channel}/${post.post_id}`}
                      target="_blank"
                      rel="noopener noreferrer"
                      className="text-xs text-gray-400 hover:text-white"
                    >
                      Відкрити в Telegram ↗
                    </a>
                  </div>

                  <p className="whitespace-pre-wrap break-words text-sm leading-6 text-gray-200">
                    {post.text}
                  </p>
                  <PostClassification result={post.classification} />

                    <div className="mt-4 space-y-3">
                      <ActionButton
                        type="button"
                        onClick={() => generateAIComment(post)}
                        disabled={
                          generatingCommentId === `${post.channel}:${post.post_id}` ||
                          !post.text
                        }
                        className="rounded-xl bg-[#a3ff12] px-4 py-2 text-sm font-semibold text-black disabled:opacity-50"
                      >
                        {generatingCommentId === `${post.channel}:${post.post_id}`
                          ? 'Gemini генерує...'
                          : 'Згенерувати AI-коментар'}
                      </ActionButton>

                      {generatedComments[`${post.channel}:${post.post_id}`] === '' &&
                        Object.prototype.hasOwnProperty.call(
                          generatedComments,
                          `${post.channel}:${post.post_id}`
                        ) && (
                          <div className="rounded-xl border border-yellow-400/20 bg-yellow-400/5 p-4 text-sm text-yellow-300">
                            Допис пропущено — не відповідає тематиці рекрутингу
                          </div>
                        )}

                      {(generatedComments[`${post.channel}:${post.post_id}`] ?? post.comment_draft?.text) && (
                        <div className="rounded-xl border border-[#a3ff12]/20 bg-[#a3ff12]/5 p-4">
                          <p className="mb-2 text-xs text-[#a3ff12]">
                            Чернетка коментаря
                          </p>

                          <textarea
                            value={
                              generatedComments[`${post.channel}:${post.post_id}`] ?? post.comment_draft?.text
                            }
                            onChange={event =>
                              setGeneratedComments(previous => ({
                                ...previous,
                                [`${post.channel}:${post.post_id}`]: event.target.value
                              }))
                            }
                            onBlur={async event => {
                              const text = event.target.value

                              try {
                                const response = await fetch(
                                  `${API_URL}/api/comment-drafts`,
                                  {
                                    method: 'POST',
                                    headers: {
                                      'Content-Type': 'application/json'
                                    },
                                    body: JSON.stringify({
                                      channel: post.channel,
                                      post_id: post.post_id,
                                      text: text
                                    })
                                  }
                                )

                                if (!response.ok) {
                                  throw new Error('Не вдалося зберегти зміни')
                                }
                              } catch (error) {
                                notify({ type: 'error', title: 'Чернетку коментаря не збережено',
                                  message: `${uiError(error.message)} Текст лишився в полі — змініть його або повторіть пізніше.` })
                              }
                            }}
                            rows={3}
                            className="w-full resize-y rounded-lg border border-white/10 bg-[#111827] p-3 text-sm text-white outline-none"
                          />
                        </div>
                      )}
                    </div>

                </div>
                            ))}
            </div>
          )}
        </details>

        <ActionButton
          type="button"
          onClick={stopMonitoring}
          className="rounded-xl border border-red-400/30 bg-red-400/10 px-4 py-3 text-xs font-bold text-red-400 transition hover:bg-red-400/20"
        >
          Зупинити моніторинг
        </ActionButton>

      </Section>

      <Section
        title="Режим роботи та ліміти"
        description="Параметри обробки дописів"
      >
        <div className="grid gap-3 sm:grid-cols-2">
          <ActionButton
            onClick={() => setWorkMode('quantity')}
            className={`rounded-xl border p-4 text-left ${
              workMode === 'quantity'
                ? 'border-[#a3ff12]/50 bg-[#a3ff12]/[0.06]'
                : 'border-white/10'
            }`}
          >
            <span className="text-sm font-semibold text-white">За кількістю</span>
            <span className="mt-1 block text-[11px] text-gray-500">
              За кількістю дописів
            </span>
          </ActionButton>
          <ActionButton
            onClick={() => setWorkMode('time')}
            className={`rounded-xl border p-4 text-left ${
              workMode === 'time'
                ? 'border-[#a3ff12]/50 bg-[#a3ff12]/[0.06]'
                : 'border-white/10'
            }`}
          >
            <span className="text-sm font-semibold text-white">За часом</span>
            <span className="mt-1 block text-[11px] text-gray-500">
              За часовим проміжком
            </span>
          </ActionButton>
        </div>

        <div className="grid gap-4 sm:grid-cols-2 lg:grid-cols-4">
          <Field label="Максимум коментарів">
            <input
              type="number"
              min="1"
              value={maxComments}
              onChange={event => setMaxComments(Number(event.target.value))}
              className={inputClass}
            />
          </Field>
          <Field label="Максимум коментарів на акаунт (0 = ∞)">
            <input
              type="number"
              min="0"
              value={maxPerAccount}
              onChange={event => setMaxPerAccount(Number(event.target.value))}
              className={inputClass}
            />
          </Field>
          <Field label="Максимум коментарів на канал (0 = ∞)">
            <input
              type="number"
              min="0"
              value={maxPerChannel}
              onChange={event => setMaxPerChannel(Number(event.target.value))}
              className={inputClass}
            />
          </Field>
          <Field label="Мінімум слів у дописі">
            <input
              type="number"
              min="0"
              value={minWords}
              onChange={event => setMinWords(Number(event.target.value))}
              className={inputClass}
            />
          </Field>
        </div>
      </Section>

      <Section title="Які дописи обробляти">
        <div className="grid gap-3 sm:grid-cols-3">
          {[
            ['new', 'Нові дописи'],
            ['existing', 'Наявні дописи'],
            ['both', 'Спочатку наявні, потім нові'],
          ].map(([value, label]) => (
            <ActionButton
              key={value}
              onClick={() => setPostMode(value)}
              className={`rounded-xl border p-3 text-xs font-medium ${
                postMode === value
                  ? 'border-[#a3ff12]/50 bg-[#a3ff12]/[0.06] text-[#a3ff12]'
                  : 'border-white/10 text-gray-400'
              }`}
            >
              {label}
            </ActionButton>
          ))}
        </div>
      </Section>

      <Section
        title="Імпорт схеми"
        description="Завантаження JSON-конфігурації з вибором доступних акаунтів"
      >
        <div className="flex flex-wrap items-center gap-3">
          <label className={`${buttonClass} cursor-pointer`}>
            <input
              type="file"
              accept=".json,application/json"
              onChange={handleImport}
              className="hidden"
            />
            <span className="flex items-center gap-2">
              <Plus size={14} />
              Завантажити схему JSON
            </span>
          </label>
          {importMessage && (
            <span className="text-xs text-gray-400">{importMessage}</span>
          )}
        </div>
      </Section>

      <Section
        title="Цільові канали"
        description="Канали, публічні дописи яких потрібно моніторити"
        badge={`${channels.length} channels`}
      >
        <div className="flex flex-wrap gap-2">
          <ActionButton
            onClick={() => setChannelSource('manual')}
            className={channelSource === 'manual' ? greenButton : buttonClass}
          >
            Ручне введення
          </ActionButton>
          <ActionButton
            onClick={() => setChannelSource('subscriptions')}
            className={
              channelSource === 'subscriptions' ? greenButton : buttonClass
            }
          >
            За підписками акаунта
          </ActionButton>
          <ActionButton
            
            onClick={() => {
              setChannelSource('database')
              return loadDatabaseChannels()
            }}

            className={
              channelSource === 'database' ? greenButton : buttonClass
            }
          >
            З бази даних
          </ActionButton>
        </div>

        {channelSource === 'database' && selectedChannelId !== null && (
            <details className="mt-4 rounded-xl border border-white/10 bg-white/[0.03] p-4">
            <summary className="cursor-pointer text-sm font-semibold text-white">
              Дописи каналу ({channelPosts.length})
            </summary>

            {postsLoading ? (
              <p className="text-sm text-gray-400">
                Завантаження дописів...
              </p>
            ) : channelPosts.length === 0 ? (
              <p className="text-sm text-gray-400">
                Дописів не знайдено.
              </p>
            ) : (
                <div className="mt-3 max-h-[400px] overflow-y-auto space-y-3 pr-2">
                {channelPosts.map(post => (
                  <div
                    key={post.id}
                    className="rounded-xl border border-white/10 bg-black/20 p-4"
                  >
                    <p className="whitespace-pre-wrap break-words text-sm text-white">
                      {post.text}
                    </p>

                    <div className="mt-3 flex flex-wrap gap-4 text-xs text-gray-400">
                      <span>
                        {new Date(post.date).toLocaleString('uk-UA')}
                      </span>
                      <span>Перегляди: {post.views}</span>
                      <span>Коментарі: {post.replies}</span>
                    </div>
                  </div>
                ))}
              </div>
            )}
          </details>
        )}

        {channelSource === 'manual' ? (
          <Field
            label="@username або https://t.me/channel_name"
            hint={`Кількість доданих каналів: ${channels.length}. Кожен канал — з нового рядка.`}
          >
            <textarea
              rows={5}
              value={channelsText}
              onChange={event => setChannelsText(event.target.value)}
              className={inputClass}
              placeholder={'@channel_one\nhttps://t.me/channel_two'}
            />
              <ActionButton type="button"
              onClick={validateChannels}
              className={greenButton}
              >
              Перевірити канали
            </ActionButton>

            <ActionButton
              type="button"
              onClick={saveChannelsToDatabase}
              disabled={channelsLoading}
              className={greenButton}
            >
              {channelsLoading ? 'Збереження...' : 'Зберегти канали в базу'}
            </ActionButton>

            {channelValidation && (
              <p className="mt-2 text-xs text-gray-400">
                {channelValidation}
              </p>
            )}
            {validatedChannels.length > 0 && (
              <div className="mt-3 rounded-xl border border-white/10 bg-white/[0.03] p-3">
                <p className="mb-2 text-xs font-semibold text-white">
                  Перевірені канали:
                </p>

                {validatedChannels.map(channel => (
                  <p key={channel} className="text-xs text-gray-400">
                    {channel}
                  </p>
                ))}
              </div>
            )}
          </Field>
        ) : (
          <div className="rounded-xl border border-white/[0.06] bg-white/[0.02] p-4 text-xs text-gray-400">
            {channelSource === 'subscriptions'
              ? 'Отримання підписок з Telegram-акаунтів потребує окремого підключення до Telegram API.'
              
            : channelsLoading
              ? 'Завантаження каналів...'
              : databaseChannels.length === 0
                ? 'У базі даних поки немає каналів.'
                : databaseChannels.map(channel => (
                    <div
                      key={channel.id}
                      className="mb-2 rounded-lg border border-white/10 p-3 text-white"
                    >

                    <div className="flex items-center justify-between gap-3">
                      <span>@{channel.username}</span>

                      <ActionButton
                        type="button"
                        onClick={() => loadChannelPosts(channel)}
                        disabled={postsLoading}
                        className="rounded-lg border border-[#a3ff12]/30 px-3 py-1.5 text-xs text-[#a3ff12] hover:bg-[#a3ff12]/10 disabled:opacity-50"
                      >
                        {postsLoading && selectedChannelId === channel.id
                          ? 'Завантаження...'
                          : 'Переглянути дописи'}
                      </ActionButton>

                      <ActionButton
                        type="button"
                        onClick={() => deleteDatabaseChannel(channel)}
                        className="rounded-lg border border-red-400/30 px-3 py-1.5 text-xs text-red-400 hover:bg-red-400/10"
                      >
                        Видалити
                      </ActionButton>
                    </div>

                    </div>
                  ))}

          </div>
        )}
      </Section>

      <Section
        title="Налаштування повідомлень"
        description="Формат та стиль AI-чернеток"
      >
        <div className="grid gap-3 sm:grid-cols-2">
          <ActionButton
            onClick={() => setPromptMode('ai')}
            className={`rounded-xl border p-4 text-left ${
              promptMode === 'ai'
                ? 'border-[#a3ff12]/50 bg-[#a3ff12]/[0.06]'
                : 'border-white/10'
            }`}
          >
            <span className="text-sm font-semibold text-white">Використати AI-промпт</span>
            <span className="mt-1 block text-[11px] text-gray-500">
              Генерація чернеток за промптом
            </span>
          </ActionButton>
          <ActionButton
            onClick={() => setPromptMode('custom')}
            className={`rounded-xl border p-4 text-left ${
              promptMode === 'custom'
                ? 'border-[#a3ff12]/50 bg-[#a3ff12]/[0.06]'
                : 'border-white/10'
            }`}
          >
            <span className="text-sm font-semibold text-white">Мій промпт</span>
            <span className="mt-1 block text-[11px] text-gray-500">
              Власний текст інструкції
            </span>
          </ActionButton>
        </div>

        {promptMode === 'ai' ? (
          <Field label="Системні промпти">
            <select
              value={promptType}
              onChange={event => setPromptType(event.target.value)}
              className={selectClass}
            >
              {promptOptions.map(option => (
                <option key={option.value} value={option.value}>
                  {option.label}
                </option>
              ))}
            </select>
          </Field>
        ) : (
          <Field label="Власний промпт">
            <textarea
              rows={4}
              value={customPrompt}
              onChange={event => setCustomPrompt(event.target.value)}
              className={inputClass}
              placeholder="Опиши стиль та правила створення чернеток..."
            />
          </Field>
        )}

        <div className="flex flex-wrap items-center justify-between gap-3">
          <span className="text-xs text-gray-400">
            Мої промпти: {myPrompts.length}
          </span>
          <ActionButton onClick={addPrompt} className={buttonClass}>
            <span className="flex items-center gap-2">
              <Plus size={14} />
              Зберегти мій промпт
            </span>
          </ActionButton>
        </div>

        {myPrompts.map(prompt => (
          <div
            key={prompt.id}
            className="rounded-xl border border-white/[0.06] p-3 text-xs text-gray-300"
          >
            {prompt.text}
            <ActionButton
              onClick={() =>
                setMyPrompts(previous =>
                  previous.filter(item => item.id !== prompt.id)
                )
              }
              className="ml-3 text-red-400"
            >
              Прибрати
            </ActionButton>
          </div>
        ))}

        <div className="grid gap-3 sm:grid-cols-2">
          <Toggle
            label="Коментарі зі стікерами"
            checked={stickers}
            onChange={setStickers}
            description="Додатковий формат чернеток зі стікерами"
          />
          <Toggle
            label="Зображення в коментарі"
            checked={imageComment}
            onChange={setImageComment}
            description="Фото з текстовим підписом"
          />
          <Toggle
            label="Писати від імені каналу"
            checked={writeAsChannel}
            onChange={setWriteAsChannel}
          />
          <Toggle
            label="Контроль видалення коментарів"
            checked={deleteControl}
            onChange={setDeleteControl}
          />
        </div>
      </Section>

      <Section title="Мова та робочий час">
        <div className="grid gap-4 sm:grid-cols-2">
          <Field label="Визначення мови">
            <select
              value={languageMode}
              onChange={event => setLanguageMode(event.target.value)}
              className={selectClass}
            >
              <option value="auto">Автоматично</option>
              <option value="manual">Вручну</option>
            </select>
          </Field>

          {languageMode === 'manual' && (
            <Field label="Вибір мови вручну">
              <select
                value={manualLanguage}
                onChange={event => setManualLanguage(event.target.value)}
                className={selectClass}
              >
                <option value="uk">Українська</option>
                <option value="ru">Російська</option>
                <option value="en">Англійська</option>
                <option value="de">Німецька</option>
                <option value="pl">Польська</option>
              </select>
            </Field>
          )}

          <Field label="Робочі години">
            <select
              value={workingHours}
              onChange={event => setWorkingHours(event.target.value)}
              className={selectClass}
            >
              <option value="always">Без обмеження часу</option>
              <option value="schedule">За графіком</option>
            </select>
          </Field>
        </div>

        <Toggle
          label="Автовідповідач"
          checked={autoResponder}
          onChange={setAutoResponder}
          description="Налаштування тексту автоматичної відповіді"
        />

        {autoResponder && (
          <Field label="Текст автоматичної відповіді">
            <textarea
              rows={3}
              value={autoResponderText}
              onChange={event => setAutoResponderText(event.target.value)}
              className={inputClass}
              placeholder="Текст відповіді..."
            />
          </Field>
        )}

        <Toggle
          label="AI-діалоги"
          checked={neuroDialogues}
          onChange={setNeuroDialogues}
          description="Окремий режим роботи з діалогами"
        />
      </Section>

      <Section
        title="Налаштування затримок"
        description="Параметри інтервалів та обробки помилок API"
      >
        <div className="grid gap-4 sm:grid-cols-3">
          <Field label="Мінімальна затримка, с">
            <input
              type="number"
              min="0"
              value={minDelay}
              onChange={event => setMinDelay(Number(event.target.value))}
              className={inputClass}
            />
          </Field>
          <Field label="Рекомендована затримка, с">
            <input
              type="number"
              min="0"
              value={recommendedDelay}
              onChange={event =>
                setRecommendedDelay(Number(event.target.value))
              }
              className={inputClass}
            />
          </Field>
          <Field label="Максимальна затримка, с">
            <input
              type="number"
              min="0"
              value={maxDelay}
              onChange={event => setMaxDelay(Number(event.target.value))}
              className={inputClass}
            />
          </Field>
          <Field label="Пауза за FloodWait, с">
            <input
              type="number"
              min="0"
              value={floodWait}
              onChange={event => setFloodWait(Number(event.target.value))}
              className={inputClass}
            />
          </Field>
          <Field label="Кількість помилок до карантину">
            <input
              type="number"
              min="1"
              value={floodCount}
              onChange={event => setFloodCount(Number(event.target.value))}
              className={inputClass}
            />
          </Field>
        </div>

        <div className="rounded-xl border border-yellow-400/20 bg-yellow-400/[0.04] p-3 text-xs text-yellow-200/80">
          При отриманні FloodWait або інших обмежень Telegram операції мають
          призупинятися. Обхід обмежень не виконується.
        </div>

        <Toggle
          label="Спеціальні налаштування"
          checked={specialSettings}
          onChange={setSpecialSettings}
          description="Додаткові параметри конфігурації"
        />

        {specialSettings && (
          <div className="rounded-xl border border-white/[0.06] bg-white/[0.02] p-4 text-xs text-gray-400">
            Додаткові параметри будуть підключені після реалізації серверної
            логіки.
          </div>
        )}
      </Section>

      <Section title="Пресети налаштувань">
        <div className="flex flex-wrap gap-3">
          <div className="grid flex-1 gap-1">
            <input
              value={presetName} maxLength={100} aria-label="Назва набору налаштувань"
              {...fieldProps(presetErrors, 'presetName', 'neuro')}
              onChange={event => { setPresetName(event.target.value); setPresetErrors({}) }}
              placeholder="Назва шаблону"
              className={inputClass}
            />
            <FieldError errors={presetErrors} field="presetName" prefix="neuro" />
            <FieldError errors={presetErrors} field="minDelay" prefix="neuro" />
            <SaveState state={neuroForm.state} savedAt={neuroForm.savedAt} error={neuroForm.error} />
          </div>
          <div className="flex flex-wrap gap-2">
            <ActionButton onClick={savePreset} className={greenButton}>
              {editingPresetId !== null ? 'Оновити набір налаштувань' : 'Зберегти набір налаштувань'}
            </ActionButton>

            <ActionButton
              onClick={exportPresets}
              className={buttonClass}
            >
              Експортувати JSON
            </ActionButton>
            <ActionButton
                onClick={exportSelectedPresets}
                className={buttonClass}
              >
                Експортувати вибране
            </ActionButton>
            <ActionButton
              onClick={toggleAllPresets}
              className={buttonClass}
              disabled={presets.length === 0}
              disabledReason="Недоступно: пресетів ще немає."
            >
              {presets.length > 0 && selectedPresetIds.length === presets.length
                ? 'Зняти весь вибір'
                : 'Вибрати все'}
            </ActionButton>
            <ActionButton
              onClick={deleteSelectedPresets}
              className="rounded-xl border border-red-400/20 px-3 py-2 text-xs text-red-400"
              disabled={selectedPresetIds.length === 0}
              disabledReason="Недоступно: спочатку виберіть пресети для видалення."
            >
              Видалити вибрані ({selectedPresetIds.length})
            </ActionButton>
            <label className={`${buttonClass} cursor-pointer`}>
              Імпортувати JSON
              <input
                type="file"
                accept=".json,application/json"
                onChange={importPresets}
                className="hidden"
              />
            </label>
          </div>
        </div>

        <ActionButton
          type="button"
          onClick={() => setPresetListOpen(prev => !prev)}
          className={buttonClass}
        >
          {presetListOpen ? 'Згорнути список пресетів' : 'Відкрити список пресетів'}
        </ActionButton>

        {presetListOpen && (presets.length === 0 ? (
          <p className="text-xs text-gray-500">Збережених шаблонів поки немає</p>
        ) : (
          <div className="space-y-2">
            <input
              type="text"
              value={presetSearch}
              onChange={(e) => setPresetSearch(e.target.value)}
              placeholder="Пошук наборів налаштувань…"
              className="w-full rounded-xl border border-white/10 bg-white/5 px-3 py-2 text-sm text-white outline-none"
            />
            <select
              value={presetSort}
              onChange={(e) => setPresetSort(e.target.value)}
              className="w-full rounded-xl border border-white/10 bg-[#1e293b] px-3 py-2 text-sm text-white outline-none"
              style={{ colorScheme: 'dark' }}
            >
              <option value="newest" className="bg-slate-800 text-white">
                Спочатку нові
              </option>
              <option value="oldest" className="bg-slate-800 text-white">
                Спочатку старі
              </option>
              <option value="name" className="bg-slate-800 text-white">
                Name A–Z
              </option>
            </select>
            {presets
              .filter(preset =>
                preset.name.toLowerCase().includes(presetSearch.trim().toLowerCase())
              )
              .sort((a, b) => {
                if (presetSort === 'name') {
                  return a.name.localeCompare(b.name)
                }

                if (presetSort === 'oldest') {
                  return new Date(a.created_at) - new Date(b.created_at)
                }

                return new Date(b.created_at) - new Date(a.created_at)
              })
              .map(preset => (
              <div
                key={preset.id} data-preset-id={preset.id}
                className="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-white/[0.06] p-3"
              >
                <span className="text-xs font-medium text-white">
                  {preset.name}
                </span>
                <div className="flex gap-2">
                  <label className="flex items-center gap-2 text-xs text-gray-400">
                    <input
                      type="checkbox"
                      checked={selectedPresetIds.includes(preset.id)}
                      onChange={(e) => {
                        setSelectedPresetIds(prev =>
                          e.target.checked
                            ? [...prev, preset.id]
                            : prev.filter(id => id !== preset.id)
                        )
                      }}
                    />
                    Вибрати
                  </label>
                  <ActionButton
                    onClick={() => applyPreset(preset)}
                    className={buttonClass}
                  >
                    Застосувати
                  </ActionButton>

                  <ActionButton
                    onClick={() => editPreset(preset)}
                    className={buttonClass}
                  >
                    Редагувати
                  </ActionButton>
                  <ActionButton
                    onClick={() => duplicatePreset(preset)}
                    className={buttonClass}
                  >
                    Копіювати
                  </ActionButton>
                  <ActionButton
                    onClick={() => deletePreset(preset.id)}
                    className="rounded-xl border border-red-400/20 px-3 py-2 text-xs text-red-400"
                  >
                    Видалити
                  </ActionButton>
              </div>
              </div>
            ))}
          </div>
        ))}
      </Section>

      <Section
        title="Попередній перегляд"
        description="Параметри поточної конфігурації перед збереженням чернетки"
      >
        <div className="grid grid-cols-2 gap-3 sm:grid-cols-4">
          {[
            ['Акаунти', selectedAccounts.length],
            ['Канали', channels.length],
            ['Максимум коментарів', maxComments],
            ['Імовірність', `${probability}%`],
          ].map(([label, value]) => (
            <div
              key={label}
              className="rounded-xl border border-white/[0.06] bg-white/[0.02] p-4"
            >
              <p className="text-[10px] text-gray-500">{label}</p>
              <p className="mt-2 text-xl font-bold text-white">{value}</p>
            </div>
          ))}
        </div>

        <ActionButton onClick={createDraftRun} className={greenButton}>
          <span className="flex items-center gap-2">
            <Plus size={15} />
            Створити чернетку запуску
          </span>
        </ActionButton>
        <p className="text-[11px] text-gray-600">
          Створюється лише локальна чернетка конфігурації. Публікація коментарів
          не запускається.
        </p>
      </Section>

      <Section
        title="Запуски"
        description="Історія створених конфігурацій"
        badge={`${runs.length} total`}
      >
        {runs.length === 0 ? (
          <div className="py-6 text-center text-xs text-gray-500">
            Запусків поки немає
          </div>
        ) : (
          <div className="space-y-2">
            {runs.map(run => (
              <div
                key={run.id}
                className="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-white/[0.06] p-4"
              >
                <div>
                  <p className="text-xs font-semibold text-white">
                    Configuration #{run.id}
                  </p>
                  <p className="mt-1 text-[10px] text-gray-500">{run.date}</p>
                </div>
                <div className="flex flex-wrap gap-3 text-[11px] text-gray-400">
                  <span>Акаунти: {run.accounts}</span>
                  <span>Канали: {run.channels}</span>
                  <span>Ліміт: {run.comments}</span>
                  <span className="text-yellow-400">{legacyActivityLabels[run.status] ?? 'Невідомий стан'}</span>
                </div>
              </div>
            ))}
          </div>
        )}
      </Section>

      <Section
        title="Доступні акаунти"
        description="Підключені Telegram-акаунти"
        badge={`${filteredAccounts.length} / ${connectedAccounts.length}`}
      >
        <div className="grid gap-3 sm:grid-cols-3">
          <Field label="Пошук за ID, номером телефону чи іменем користувача">
            <input
              value={searchAccount}
              onChange={event => setSearchAccount(event.target.value)}
              className={inputClass}
              placeholder="Пошук..."
            />
          </Field>
          <Field label="Країна">
            <select
              value={countryFilter}
              onChange={event => setCountryFilter(event.target.value)}
              className={selectClass}
            >
              <option value="all">Усі країни</option>
            </select>
          </Field>
          <Field label="Роль">
            <select
              value={roleFilter}
              onChange={event => setRoleFilter(event.target.value)}
              className={selectClass}
            >
              <option value="all">Усі ролі</option>
            </select>
          </Field>
        </div>

        <div className="flex flex-wrap gap-2">
          <ActionButton onClick={selectAllAccounts} className={buttonClass}>
            Додати всі
          </ActionButton>
          <ActionButton onClick={removeAllAccounts} className={buttonClass}>
            Прибрати всі
          </ActionButton>
        </div>

        {filteredAccounts.length === 0 ? (
          <div className="py-8 text-center text-xs text-gray-500">
            Немає підключених акаунтів
          </div>
        ) : (
          <div className="max-h-72 space-y-2 overflow-y-auto">
            {filteredAccounts.map(account => (
              <label
                key={account.id}
                className="flex cursor-pointer items-center gap-3 rounded-xl border border-white/[0.06] bg-white/[0.02] p-3"
              >
                <input
                  type="checkbox"
                  checked={selectedAccounts.includes(account.id)}
                  onChange={() => toggleAccount(account.id)}
                  className="h-4 w-4 accent-[#a3ff12]"
                />
                <div className="min-w-0 flex-1">
                  <p className="truncate text-xs font-medium text-white">
                    {account.name || 'Акаунт Telegram'}
                  </p>
                  <p className="mt-1 text-[10px] text-gray-500">
                    ID: {account.id} · {account.phone}
                  </p>
                  <AccountStatusBadge status={directory.statuses.get(account.id)} details />
                </div>
                <span className="text-[10px] text-[#a3ff12]">Підключено</span>
              </label>
            ))}
          </div>
        )}
      </Section>

      <Section
        title="Вибрані акаунти"
        description="Акаунти, включені до поточної конфігурації"
        badge={`Вибрано ${selectedAccounts.length}`}
      >
        <div className="flex flex-wrap items-center justify-between gap-3">
          <p className="text-xs text-gray-400">
            Вибрано акаунтів: {selectedAccounts.length}
          </p>
          <ActionButton onClick={removeAllAccounts} className={buttonClass}>
            Прибрати всі
          </ActionButton>
        </div>

        {selectedAccounts.length > 0 && (
          <div className="flex flex-wrap gap-2">
            {selectedAccounts.map(id => {
              const account = accounts.find(item => item.id === id)
              return (
                <span
                  key={id}
                  className="rounded-lg bg-[#a3ff12]/10 px-3 py-2 text-[11px] text-[#a3ff12]"
                >
                  {account?.name || account?.phone || `Account ${id}`}
                </span>
              )
            })}
          </div>
        )}
      </Section>

      <Section
        title="Перевірка коментарів"
        description="Завантаження коментарів до конкретного публічного допису"
      >
        <ActionForm onSubmit={loadComments} className="space-y-4">
          <Field label="Акаунт Telegram">
            <select
              value={accountId}
              onChange={event => setAccountId(event.target.value)}
              className={selectClass}
            >
              <option value="">Вибрати підключений акаунт</option>
              {connectedAccounts.map(account => (
                <option key={account.id} value={account.id}>
                  {account.name} · {account.phone} · {accountState(account.id)}
                </option>
              ))}
            </select>
          </Field>

          <Field label="Посилання на допис у Telegram">
            <input
              value={postLink}
              onChange={event => setPostLink(event.target.value)}
              placeholder="https://t.me/channel_name/123"
              className={inputClass}
            />
          </Field>

          <ActionButton
            type="submit"
            disabled={loadingComments || !accountId || !postLink.trim()} disabledReason={why([[loadingComments, 'Недоступно: коментарі вже завантажуються.'], [!accountId, 'Недоступно: виберіть акаунт.'], [!postLink.trim(), 'Недоступно: вставте посилання на допис.']])}
            className={greenButton}
          >
            {loadingComments ? 'Завантаження...' : 'Завантажити коментарі'}
          </ActionButton>
        </ActionForm>

        {comments.length > 0 && (
          <div className="space-y-2">
            <p className="text-xs text-gray-400">
              Завантажено коментарів: {comments.length}
            </p>
            {comments.map(comment => (
              <div
                key={comment.id}
                className="rounded-xl border border-white/[0.06] p-3"
              >
                <p className="text-[10px] text-gray-500">
                  ID: {comment.id} ·{' '}
                  {comment.date
                    ? new Date(comment.date).toLocaleString('uk-UA')
                    : ''}
                </p>
                <p className="mt-2 whitespace-pre-wrap text-xs text-gray-200">
                  {comment.text || '[Повідомлення без тексту]'}
                </p>
              </div>
            ))}
          </div>
        )}
      </Section>

      <Section
        title="AI-захист акаунтів"
        description="Діагностика стану Telegram-акаунтів"
        badge="НОВЕ"
      >
        <div className="rounded-xl border border-white/[0.06] bg-white/[0.02] p-4">
          <div className="flex items-center gap-3">
            <ShieldCheck size={22} className="text-[#a3ff12]" />
            <div>
              <p className="text-sm font-semibold text-white">
                Моніторинг стану акаунтів
              </p>
              <p className="mt-1 text-[11px] text-gray-500">
                Контроль помилок авторизації, FloodWait та доступності акаунтів
              </p>
            </div>
          </div>
          <p className="mt-4 text-[11px] text-gray-500">
            Діагностика буде підключена до реальних відповідей Telegram API.
            Автоматичне обходження обмежень імітацією людської активності не
            використовується.
          </p>
        </div>
      </Section>
    </div>
  )
}


const coordinatorTaskTypes = {
  sync: 'Синхронізація чатів', monitoring: 'Моніторинг', inbound: 'Вхідне звернення',
  publication: 'Погоджена публікація', ai_analysis: 'AI-аналіз',
  parser_read: 'Читання історії (попередній парсер)', group_search: 'Пошук публічних груп',
}
const coordinatorTaskStates = {
  pending: 'У черзі', running: 'Виконується', completed: 'Завершено', failed: 'Помилка', retry: 'Очікує повтору',
}
const coordinatorErrors = {
  rate_limit: 'Обмеження Telegram', unauthorized: 'Авторизацію втрачено', timeout: 'Перевищено час очікування',
  unavailable: 'Тимчасова недоступність', permanent: 'Постійна помилка',
}

const scheduleGroups = {
  sync: 'Моніторинг або рекрутинг', monitoring: 'Моніторинг', ai_analysis: 'Моніторинг',
  publication: 'Рекрутинг',
}
const agendaDate = new Intl.DateTimeFormat('uk', { weekday: 'long', year: 'numeric', month: 'long', day: 'numeric' })
const agendaTime = new Intl.DateTimeFormat('uk', { hour: '2-digit', minute: '2-digit' })
const calendarPageSize = 100

function TaskCalendar({ schedules, accountNames, offset, loading, changeOffset, onChangeEnabled }) {
  const days = new Map()
  const entries = schedules.map(schedule => ({ ...schedule, date: schedule.next_run_at ?? schedule.last_run_at }))
    .filter(schedule => schedule.date)
    .sort((left, right) => Date.parse(left.date) - Date.parse(right.date))
  for (const schedule of entries) {
    const day = agendaDate.format(new Date(schedule.date))
    if (!days.has(day)) days.set(day, [])
    days.get(day).push(schedule)
  }

  return (
    <Section title="Календар завдань">
      {entries.length === 0 && <p className="text-sm text-gray-400">Запланованих операцій поки немає.</p>}
      {Array.from(days, ([day, items]) => (
        <div key={day} className="border-t border-white/10 pt-3">
          <h3 className="text-sm font-medium text-gray-300">{day}</h3>
          <ul className="mt-2 divide-y divide-white/10">
            {items.map(schedule => (
              <li key={schedule.id} className="grid grid-cols-[auto_1fr] gap-x-4 gap-y-1 py-3 text-sm sm:grid-cols-[5rem_1fr_1fr_10rem]">
                <time className="font-mono text-gray-300" dateTime={schedule.date}>{agendaTime.format(new Date(schedule.date))}</time>
                <span>{coordinatorTaskTypes[schedule.task_type]}</span>
                <span className="col-start-2 text-gray-400 sm:col-start-auto">
                  {accountNames.get(schedule.account_id) ?? scheduleGroups[schedule.task_type] ?? '—'}
                </span>
                <span className={`col-start-2 sm:col-start-auto ${schedule.enabled ? 'text-[#a3ff12]' : 'text-gray-400'}`}>
                  {schedule.enabled ? 'Заплановано' : schedule.next_run_at ? 'Вимкнено' : 'Додано до черги'}
                  {schedule.next_run_at && <ActionButton type="button" disabled={loading}
                    className="ml-2 underline disabled:opacity-40" onClick={() => onChangeEnabled(schedule)}>
                    {schedule.enabled ? 'Вимкнути' : 'Увімкнути'}
                  </ActionButton>}
                </span>
              </li>
            ))}
          </ul>
        </div>
      ))}
      {(offset > 0 || schedules.length === calendarPageSize) && (
        <div className="flex gap-3 text-sm">
          <ActionButton type="button" onClick={() => changeOffset(offset - calendarPageSize)}
            disabled={loading || offset === 0} className="text-[#a3ff12] disabled:opacity-40">Попередня сторінка</ActionButton>
          <ActionButton type="button" onClick={() => changeOffset(offset + calendarPageSize)}
            disabled={loading || schedules.length < calendarPageSize} className="text-[#a3ff12] disabled:opacity-40">Наступна сторінка</ActionButton>
        </div>
      )}
    </Section>
  )
}

function CoordinatorPage() {
  const directory = useAccountDirectory()
  const [snapshot, setSnapshot] = useState(null)
  const [scheduleOffset, setScheduleOffset] = useState(0)
  const [busy, setBusy] = useState(false)
  const [loadError, setLoadError] = useState(false)
  const [commandError, setCommandError] = useState('')
  const [configurationVersion, setConfigurationVersion] = useState(0)
  const route = `${API_URL}/api/coordinator`

  useEffect(() => {
    if (busy) return
    const controller = new AbortController()
    const poll = { pending: false }
    async function refresh() {
      if (poll.pending) return
      poll.pending = true
      try {
        const scheduleUrl = `${route}/schedules?limit=${calendarPageSize}&offset=${scheduleOffset}`
        const [status, tasks, activity, accounts, schedules] = await Promise.all(
          [`${route}/status`, `${route}/tasks`, `${route}/task-activity`, `${API_URL}/api/accounts`, scheduleUrl].map(async url => {
            const response = await fetch(url, { signal: controller.signal })
            if (!response.ok) throw new Error()
            return response.json()
          }),
        )
        if (!controller.signal.aborted) {
          setSnapshot({ status, tasks, activity, accounts, schedules, scheduleOffset, receivedAt: Date.now() })
          setLoadError(false)
        }
      } catch {
        if (!controller.signal.aborted) setLoadError(true)
      } finally {
        poll.pending = false
      }
    }
    refresh()
    const timer = setInterval(refresh, 3000)
    return () => {
      controller.abort()
      clearInterval(timer)
    }
  }, [busy, route, scheduleOffset, configurationVersion])

  async function command(operation, payload) {
    setBusy(true)
    setCommandError('')
    try {
      const options = payload ? {
        method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload),
      } : { method: 'POST' }
      const response = await fetch(`${route}/${operation}`, options)
      if (response.status === 409 && operation === 'resume') throw new Error('Ще триває обмеження Telegram.')
      if (!response.ok) throw new Error('Не вдалося виконати команду.')
      const status = await response.json()
      const receivedAt = Date.now()
      setSnapshot(current => ({ ...current, status, receivedAt }))
    } catch (error) {
      setCommandError(uiError(error.message))
      return failedAction(error)
    } finally {
      setBusy(false)
    }
  }

  async function changeSchedule(schedule) {
    setBusy(true)
    setCommandError('')
    try {
      await vacancyRequest(`coordinator/schedules/${schedule.id}`, {
        method: 'PATCH', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ enabled: !schedule.enabled }),
      })
    } catch (error) {
      setCommandError(uiError(error.message))
      return failedAction(error)
    } finally {
      setBusy(false)
    }
  }

  const status = snapshot?.status
  const automation = status?.automation
  const cooldown = status?.paused_until && Date.parse(status.paused_until) > snapshot.receivedAt
  const errors = snapshot?.activity.filter(item => item.error_category)
  const accountNames = new Map(snapshot?.accounts.map(account => [account.id, account.name]))
  const buttonClass = 'rounded-xl border border-white/10 bg-white/5 px-3 py-2 text-sm text-white disabled:opacity-40'

  return (
    <div className="space-y-4">
      <Section title="Координатор завдань">
        {automation && <div className="flex flex-wrap items-center gap-3 border-b border-white/10 pb-3">
          <label className="flex items-center gap-2 text-sm text-gray-300">
            <input type="checkbox" role="switch" checked={automation.enabled} disabled={busy || automation.emergency_stopped}
              className="accent-[#a3ff12]" onChange={event => command('automation', { enabled: event.target.checked })} />
            Загальна автоматизація
          </label>
          <StatusBadge state={automation.emergency_stopped ? 'failed' : automation.enabled ? 'enabled' : 'disabled'}
            label={automation.emergency_stopped ? 'Аварійно зупинено' : undefined}/>
          {automation.emergency_stopped ? (
            <ActionButton type="button" disabled={busy} className={buttonClass} onClick={() => command('reset-emergency')}>
              Скинути аварійну зупинку
            </ActionButton>
          ) : (
            <ActionButton type="button" disabled={busy} disabledReason={why([[busy, 'Недоступно: виконується інша операція, зачекайте.']])} onClick={() => command('emergency-stop')}
              className="rounded-xl border border-red-400/30 bg-red-400/10 px-3 py-2 text-sm text-red-200 disabled:opacity-40">
              Аварійна зупинка
            </ActionButton>
          )}
        </div>}
        <div className="flex flex-wrap items-center gap-2">
          <span role="status" className="mr-2 text-sm text-gray-300">
            <StatusBadge state={automation?.emergency_stopped ? 'failed' : !status ? 'waiting' : status.paused ? 'paused' : status.running ? 'running' : 'stopped'}
              label={automation?.emergency_stopped ? 'Аварійно зупинено' :
                status ? status.paused ? 'На паузі' : status.running ? 'Працює' : 'Зупинено' : 'Завантаження…'}/>
          </span>
          <ActionButton type="button" className={buttonClass} disabled={busy || !automation?.enabled || status.running}
            disabledReason={why([[busy, 'Недоступно: виконується інша операція, зачекайте.'], [!automation?.enabled, 'Недоступно: спочатку увімкніть загальну автоматизацію.'], [status?.running, 'Недоступно: координатор уже працює.']])} onClick={() => command('start')}>Запустити</ActionButton>
          <ActionButton type="button" className={buttonClass} disabled={busy || !status?.running}
            disabledReason={why([[busy, 'Недоступно: виконується інша операція, зачекайте.'], [true, 'Недоступно: координатор не працює.']])} onClick={() => command('stop')}>Зупинити</ActionButton>
          <ActionButton type="button" className={buttonClass} disabled={busy || !automation?.enabled || status.paused}
            disabledReason={why([[busy, 'Недоступно: виконується інша операція, зачекайте.'], [!automation?.enabled, 'Недоступно: загальну автоматизацію вимкнено.'], [status?.paused, 'Недоступно: координатор уже на паузі.']])} onClick={() => command('pause')}>Пауза</ActionButton>
          <ActionButton type="button" className={buttonClass} disabled={busy || !automation?.enabled || !status.paused || cooldown}
            disabledReason={why([[busy, 'Недоступно: виконується інша операція, зачекайте.'], [!automation?.enabled, 'Недоступно: загальну автоматизацію вимкнено.'], [!status?.paused, 'Недоступно: координатор не на паузі.'], [cooldown, 'Недоступно: діє обмеження Telegram, відновлення після його завершення.']])} onClick={() => command('resume')}>Відновити</ActionButton>
        </div>
        {status?.pause_reason === 'rate_limit' && <p className="text-sm text-amber-300">
          Обмеження Telegram до {localDate(status.paused_until)}
        </p>}
        {loadError && <p role="alert" className="text-sm text-red-300">Не вдалося оновити дані координатора.</p>}
        {commandError && <p role="alert" className="text-sm text-red-300">{commandError}</p>}
        {status && <dl className="grid grid-cols-2 gap-2 sm:grid-cols-4">
          {Object.entries(status.tasks).map(([state, count]) => (
            <div key={state} className="rounded-xl border border-white/10 p-3">
              <dt className="text-xs text-gray-400">{coordinatorTaskStates[state]}</dt>
              <dd className="mt-1 text-lg font-semibold">{count}</dd>
            </div>
          ))}
        </dl>}
      </Section>
      <Section title="Останні завдання">
        {snapshot?.tasks.length === 0 && <p className="text-sm text-gray-400">Завдань поки немає.</p>}
        {snapshot?.tasks.length > 0 && <div className="max-h-96 overflow-auto">
          <table className="w-full text-left text-sm text-gray-300">
            <thead className="text-xs text-gray-400">
              <tr>{['Завдання', 'Стан', 'Акаунт', 'Створено'].map(label => (
                <th key={label} scope="col" className="px-3 py-2">{label}</th>
              ))}</tr>
            </thead>
            <tbody className="divide-y divide-white/10">
              {snapshot.tasks.map(task => <tr key={task.id}>
                <td className="px-3 py-2">#{task.id} · {coordinatorTaskTypes[task.task_type]}</td>
                <td className="px-3 py-2">{coordinatorTaskStates[task.status]}</td>
                <td className="px-3 py-2">{accountNames.get(task.account_id) ?? '—'}
                  {task.account_id && <span className="ml-2"><AccountStatusBadge status={directory.statuses.get(task.account_id)} compact /></span>}</td>
                <td className="px-3 py-2">{localDate(task.created_at)}</td>
              </tr>)}
            </tbody>
          </table>
        </div>}
      </Section>
      {snapshot && <TaskCalendar schedules={snapshot.schedules} accountNames={accountNames} offset={snapshot.scheduleOffset}
        loading={busy || (snapshot.scheduleOffset !== scheduleOffset && !loadError)} changeOffset={setScheduleOffset}
        onChangeEnabled={changeSchedule} />}
      {snapshot && <NeuroControls Section={Section} accounts={snapshot.accounts} request={vacancyRequest}
        onSave={() => setConfigurationVersion(current => current + 1)} />}
      <div className="grid gap-4 xl:grid-cols-2">
        <Section title="Акаунти">
          {snapshot?.accounts.length === 0 && <p className="text-sm text-gray-400">Акаунтів поки немає.</p>}
          <ul className="max-h-72 divide-y divide-white/10 overflow-auto">
            {snapshot?.accounts.map(account => <li key={account.id} className="flex justify-between gap-3 py-2 text-sm">
              <span>{account.name}</span>
              <span className="flex flex-wrap items-center justify-end gap-2 text-right text-gray-400">
                {account.enabled === false ? 'Вимкнено' : availabilityLabels[account.availability?.state ?? 'unknown']}
                <AccountStatusBadge status={directory.statuses.get(account.id)} details />
              </span>
            </li>)}
          </ul>
        </Section>
        <Section title="Останні помилки">
          {errors?.length === 0 && <p className="text-sm text-gray-400">Помилок у журналі немає.</p>}
          <ul className="max-h-72 divide-y divide-white/10 overflow-auto">
            {errors?.map(item => <li key={`${item.task_id}-${item.attempt}`} className="py-2 text-sm">
              <p className="text-amber-300">{coordinatorErrors[item.error_category] ?? 'Помилка завдання'}</p>
              <p className="mt-1 text-xs text-gray-400">#{item.task_id} · {coordinatorTaskTypes[item.task_type]} · {localDate(item.occurred_at)}</p>
            </li>)}
          </ul>
        </Section>
      </div>
    </div>
  )
}

async function vacancyRequest(path, options) {
  const response = await fetch(`${API_URL}/api/${path}`, options).catch(error => {
    if (error.name === 'AbortError') throw error
    throw new Error(uiError(error.message, 'Не вдалося з’єднатися з локальним сервером.'))
  })
  const data = response.status === 204 ? null : await response.json().catch(() => null)
  if (!response.ok) throw new Error(uiError(data?.detail))
  return data
}

const templateFields = ['title', 'country', 'city', 'salary', 'terms', 'description', 'source', 'valid_until']

function templateErrors(form) {
  const plain = form.body.replaceAll('{{', '').replaceAll('}}', '')
  const tokens = [...plain.matchAll(/\{([^{}]*)\}/g)].map(match => match[1])
  const unknown = tokens.filter(token => !templateFields.includes(token))
  const stray = /[{}]/.test(plain.replace(/\{[^{}]*\}/g, ''))
  return validate([
    ['name', !form.name.trim(), 'Вкажіть назву шаблону.'],
    ['name', form.name.length > 120, 'Назва має містити не більше 120 символів.'],
    ['body', !form.body.trim(), 'Додайте текст шаблону.'],
    ['body', form.body.length > 6000, 'Текст має містити не більше 6000 символів.'],
    ['body', stray, 'Фігурні дужки мають бути парними: {поле}. Для самої дужки використайте {{ або }}.'],
    ['body', unknown.length > 0, `Невідомі поля: ${unknown.map(token => `{${token}}`).join(', ')}. Доступні поля наведено нижче.`],
  ])
}

function TemplateEditor({ vacancies, onSaved }) {
  const [templates, setTemplates] = useState([])
  const [form, setForm, formDraft] = useDraftState('vacancy.template', { id: null, name: '', body: '' })
  const [vacancyId, setVacancyId] = useState('')
  const [preview, setPreview] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [touched, setTouched] = useState(false)
  const errors = templateErrors(form)
  const shownErrors = touched ? errors : {}

  useEffect(() => {
    const controller = new AbortController()
    vacancyRequest('publication-templates', { signal: controller.signal }).then(saved => {
      if (!controller.signal.aborted) setTemplates(saved)
    }).catch(() => {
      if (!controller.signal.aborted) setError('Не вдалося завантажити шаблони.')
    })
    return () => controller.abort()
  }, [])

  async function persist(value) {
    const saved = await vacancyRequest(value.id ? `publication-templates/${value.id}` : 'publication-templates', {
      method: value.id ? 'PUT' : 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ name: value.name, body: value.body }),
    })
    setTemplates(current => [...current.filter(item => item.id !== saved.id), saved].sort((a, b) => a.name.localeCompare(b.name, 'uk')))
    if (value.id) formDraft.clear()
    onSaved()
    return saved
  }

  // Наявний шаблон зберігається автоматично; новий спочатку створюється кнопкою, до того — чернетка в браузері.
  const editable = form.id ? { id: form.id, name: form.name, body: form.body } : null
  const autosave = useAutosave(editable, persist, {
    enabled: Boolean(editable), blocked: hasErrors(errors) ? Object.values(errors)[0] : '',
  })

  function selectTemplate(id) {
    const selected = templates.find(item => String(item.id) === id)
    const next = selected ? { id: selected.id, name: selected.name, body: selected.body } : { id: null, name: '', body: '' }
    autosave.reset(selected ? next : undefined)
    formDraft.clear(next)
    setTouched(false)
    setPreview('')
    setError('')
  }

  async function save(event) {
    event.preventDefault()
    setTouched(true)
    if (hasErrors(errors)) {
      focusFirstInvalid(event.currentTarget)
      return failedAction(summary(errors))
    }
    setBusy(true)
    setError('')
    try {
      const saved = await persist(form)
      const next = { id: saved.id, name: saved.name, body: saved.body }
      autosave.markSaved(next)
      formDraft.clear(next)
      setPreview('')
    } catch (error) {
      setError(uiError(error.message))
      return failedAction(error)
    } finally {
      setBusy(false)
    }
  }

  async function showPreview() {
    setBusy(true)
    setError('')
    setPreview('')
    try {
      const rendered = await vacancyRequest(`publication-templates/${form.id}/preview`, {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ vacancy_id: Number(vacancyId) }),
      })
      setPreview(rendered.text)
    } catch (error) {
      setError(uiError(error.message))
      return failedAction(error)
    } finally {
      setBusy(false)
    }
  }

  const stored = templates.find(item => item.id === form.id)
  const current = stored?.name === form.name && stored?.body === form.body
  const saveState = form.id && autosave.state ? autosave : formDraft
  return (
    <Section title="Шаблони публікацій">
      <label className="grid max-w-sm gap-1 text-sm text-gray-300">
        Шаблон
        <select className={vacancyFormInput} value={form.id ?? ''} disabled={busy} onChange={event => selectTemplate(event.target.value)}>
          <option value="">Новий шаблон</option>
          {templates.map(item => <option key={item.id} value={item.id}>{item.name}</option>)}
        </select>
      </label>
      <SaveState state={saveState.state} savedAt={saveState.savedAt} error={saveState.error} />
      <ActionForm className="grid gap-3 text-sm text-gray-300" onSubmit={save} noValidate>
        <label className="grid max-w-sm gap-1">
          Назва шаблону
          <input required maxLength={120} className={vacancyFormInput} value={form.name} disabled={busy}
            {...fieldProps(shownErrors, 'name', 'template')}
            onChange={event => { setTouched(true); setForm({ ...form, name: event.target.value }) }} />
          <FieldError errors={shownErrors} field="name" prefix="template" />
        </label>
        <label className="grid gap-1">
          Текст шаблону
          <textarea required maxLength={6000} rows={5} className={vacancyFormInput} value={form.body} disabled={busy}
            {...fieldProps(shownErrors, 'body', 'template')}
            onChange={event => {
              setTouched(true)
              setForm({ ...form, body: event.target.value })
              setPreview('')
            }} />
          <FieldError errors={shownErrors} field="body" prefix="template" />
        </label>
        <p className="break-words text-xs text-gray-400">Поля вакансії {templateFields.map(field => `{${field}}`).join(', ')}</p>
        <ActionButton type="submit" disabled={busy || current}
          disabledReason={why([[busy, 'Шаблон зберігається.'], [current, 'Змін немає: шаблон уже збережено.']])}
          className="w-fit rounded-lg bg-[#a3ff12] px-3 py-2 font-semibold text-black disabled:opacity-40">
          {form.id ? 'Зберегти шаблон' : 'Створити шаблон'}
        </ActionButton>
      </ActionForm>
      {form.id && <div className="flex flex-wrap items-end gap-3 text-sm text-gray-300">
        <label className="grid gap-1">
          Вакансія для перегляду
          <select className={vacancyFormInput} value={vacancyId} disabled={busy} onChange={event => {
            setVacancyId(event.target.value)
            setPreview('')
          }}>
            <option value="">Виберіть вакансію</option>
            {vacancies.map(item => <option key={item.id} value={item.id}>{item.title}</option>)}
          </select>
        </label>
        <ActionButton type="button" disabled={busy || !vacancyId || !current} onClick={showPreview}
          disabledReason={why([[busy, 'Шаблон зберігається.'], [!vacancyId, 'Виберіть вакансію для перегляду.'],
            [!current, 'Дочекайтеся автозбереження змін шаблону.']])}
          className="rounded-lg border border-white/10 px-3 py-2 disabled:opacity-40">Переглянути</ActionButton>
      </div>}
      {preview && <pre className="whitespace-pre-wrap rounded-lg bg-black/20 p-3 text-sm">{preview}</pre>}
      {error && <p role="alert" className="text-sm text-red-300">{error}</p>}
    </Section>
  )
}

const publicationLabels = {
  planned: 'Заплановано', processing: 'Виконується', published: 'Опубліковано',
  simulated: 'Симуляція завершена', cancelled: 'Скасовано', failed: 'Помилка', review: 'Потребує перевірки',
}

function PublicationCalendar({ revision }) {
  const [plans, setPlans] = useState(null)
  const [cancelling, setCancelling] = useState(null)
  const [error, setError] = useState('')

  useEffect(() => {
    const controller = new AbortController()
    vacancyRequest('publication-plans', { signal: controller.signal }).then(data => {
      if (!controller.signal.aborted) setPlans(data)
    }).catch(() => {
      if (!controller.signal.aborted) setError('Не вдалося завантажити календар публікацій.')
    })
    return () => controller.abort()
  }, [revision])

  async function cancel(id) {
    setCancelling(id)
    setError('')
    try {
      const saved = await vacancyRequest(`publication-plans/${id}/cancel`, { method: 'POST' })
      setPlans(current => current.map(plan => plan.id === id ? saved : plan))
    } catch (error) {
      setError(uiError(error.message))
      return failedAction(error)
    } finally {
      setCancelling(null)
    }
  }

  return (
    <Section title="Календар публікацій">
      {plans?.length === 0 && <p className="text-sm text-gray-400">Запланованих публікацій поки немає.</p>}
      {plans?.length > 0 && <ul className="divide-y divide-white/10">
        {plans.map(plan => (
          <li key={plan.id} className="flex flex-wrap items-center justify-between gap-3 py-3 text-sm">
            <div>
              <p className="font-medium">{plan.vacancy_title}</p>
              <p className="text-xs text-gray-400">
                <time dateTime={plan.scheduled_at}>{localDate(plan.scheduled_at)}</time> · {plan.source_title}
                {plan.telegram_message_id && ` · ID повідомлення ${plan.telegram_message_id}`}
              </p>
            </div>
            <div className="flex items-center gap-3 text-xs text-gray-300">
              {plan.dry_run && <span>Симуляція</span>}
              <span>{publicationLabels[plan.status]}</span>
              {plan.status === 'planned' && <ActionButton type="button" onClick={() => cancel(plan.id)} disabled={cancelling !== null}
                className="rounded-lg border border-white/10 px-2 py-1 disabled:opacity-40">Скасувати</ActionButton>}
            </div>
          </li>
        ))}
      </ul>}
      {error && <p role="alert" className="text-sm text-red-300">{error}</p>}
    </Section>
  )
}

function VacancyAdminPage() {
  const [catalog, setCatalog] = useState({ vacancies: [], templates: [], drafts: [], chats: [], policies: [] })
  const [revision, setRevision] = useState(0)
  const [loadError, setLoadError] = useState(false)
  const [calendarRevision, setCalendarRevision] = useState(0)
  const refresh = () => setRevision(value => value + 1)

  const load = useCallback(signal => Promise.all([
      'vacancies?limit=200', 'publication-templates?limit=200', 'publication-drafts?limit=200',
      'chats', 'publication-sources?limit=200',
    ].map(path => vacancyRequest(path, { signal })))
      .then(([vacancies, templates, drafts, chats, policies]) => {
        if (!signal?.aborted) {
          setCatalog({ vacancies, templates, drafts, chats, policies })
          setLoadError(false)
        }
      }).catch(error => {
        if (!signal?.aborted) setLoadError(true)
        if (!signal) throw error
      }), [])
  useEffect(() => {
    const controller = new AbortController()
    load(controller.signal)
    return () => controller.abort()
  }, [load, revision])

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center justify-end gap-3">
        {loadError && <p role="alert" className="text-sm text-red-300">Не вдалося оновити дані розділу вакансій.</p>}
        <ActionButton type="button" onClick={() => { setCalendarRevision(value => value + 1); return load() }}
          className="rounded-lg border border-white/10 px-3 py-2 text-sm">Оновити дані</ActionButton>
      </div>
      <VacancyCatalog Section={Section} vacancies={catalog.vacancies} request={vacancyRequest} refresh={refresh} />
      <VacancyImport Section={Section} request={vacancyRequest} refresh={refresh} />
      <TemplateEditor vacancies={catalog.vacancies} onSaved={refresh} />
      <SourcePolicyEditor Section={Section} chats={catalog.chats} policies={catalog.policies} request={vacancyRequest} refresh={refresh} />
      <DraftPlanner Section={Section} vacancies={catalog.vacancies} templates={catalog.templates} drafts={catalog.drafts}
        policies={catalog.policies} request={vacancyRequest} refresh={refresh} />
      <PublicationCalendar revision={revision + calendarRevision} />
    </div>
  )
}

function Placeholder({ page, setActive }) {
  const info = unavailablePages[page] ?? { text: 'Розділ ще не реалізовано.', related: [] }
  return (
    <section className="flex min-h-[320px] flex-col items-center justify-center gap-3 rounded-2xl border border-white/[0.07] bg-[#111512] p-6 text-center">
      <StatusBadge state="unavailable" label="Недоступно · ще не реалізовано"/>
      <h2 className="text-xl font-semibold text-white">{pageLabels[page] ?? page}</h2>
      <p className="max-w-xl text-sm text-gray-400">{info.text}</p>
      <p className="max-w-xl text-xs text-gray-500">У цьому розділі немає кнопок, які виконують дії: нічого не запускається й не надсилається.</p>
      {info.related.length > 0 && <div className="flex flex-wrap justify-center gap-2">
        {info.related.map(([target, label]) => <ActionButton key={target} type="button" onClick={() => setActive(target)}
          className="rounded-lg border border-white/15 px-3 py-1.5 text-sm text-white hover:bg-white/10">Перейти: {label}</ActionButton>)}
      </div>}
    </section>
  )
}

export default function App() {
  const [mailingDialogue, setMailingDialogue] = useState(null)
  const [active, setActive] = useState(() => {
  return localStorage.getItem('gramgpt_active_page') || 'Dashboard'
  })
  useEffect(() => {
  localStorage.setItem('gramgpt_active_page', active)
  }, [active])
  const [mobileOpen, setMobileOpen] = useState(false)
  const [focusedNeuroSource, setFocusedNeuroSource] = useState(null)
  const [apiData, setApiData] = useState(null)
  const [apiStatus, setApiStatus] = useState(false)
  const [loading, setLoading] = useState(true)
  const [codeStale, setCodeStale] = useState(false)

  // Сервер Python не перезавантажує змінений код сам: попередження, доки GramGPT не перезапущено.
  useEffect(() => {
    const run = { live: true }
    const check = () => fetch(`${API_URL}/api/health`).then(response => response.json())
      .then(data => { if (run.live) setCodeStale(Boolean(data?.code_stale)) }, () => {})
    check()
    const timer = setInterval(check, 60000)
    return () => { run.live = false; clearInterval(timer) }
  }, [])

  useEffect(() => {
    const controller = new AbortController()
    const zone = Intl.DateTimeFormat().resolvedOptions().timeZone || 'UTC'
    const path = active === 'Dashboard' ? `dashboard?timezone=${encodeURIComponent(zone)}` : 'health'
    fetch(`${API_URL}/api/${path}`, { signal: controller.signal })
      .then(response => {
        if (!response.ok) throw new Error('API unavailable')
        return response.json()
      })
      .then(data => {
        if (controller.signal.aborted) return
        if (active === 'Dashboard') setApiData(data)
        setApiStatus(true)
      })
      .catch(() => {
        if (!controller.signal.aborted) {
          setApiStatus(false)
          if (active === 'Dashboard') setApiData(null)
        }
      })
      .finally(() => {
        if (!controller.signal.aborted) setLoading(false)
      })
    return () => controller.abort()
  }, [active])

  return (
    <div className="flex min-h-screen bg-[#090b0a] text-white">
      <Sidebar
        active={active}
        setActive={setActive}
        mobileOpen={mobileOpen}
        setMobileOpen={setMobileOpen}
      />

      <div className="min-w-0 flex-1">
        <header className="sticky top-0 z-30 flex h-[76px] items-center justify-between border-b border-white/[0.06] bg-[#090b0a]/90 px-5 backdrop-blur-xl lg:px-8">
          <div className="flex items-center gap-3">
            <ActionButton aria-label="Відкрити меню" onClick={() => setMobileOpen(true)} className="text-gray-400 lg:hidden"><Menu size={21}/></ActionButton>
            <div>
              <div className="text-sm font-semibold text-white">{pageLabels[active] ?? active}</div>
              <div className="mt-1 text-[10px] text-gray-500">GramGPT / {pageLabels[active] ?? active}</div>
            </div>
          </div>
          <div className="flex items-center gap-3">
            <div className={`hidden items-center gap-2 rounded-full border px-3 py-2 text-[10px] sm:flex ${
              apiStatus ? 'border-[#a3ff12]/20 bg-[#a3ff12]/[0.05] text-[#a3ff12]' : 'border-red-400/20 bg-red-400/5 text-red-400'
            }`}>
              <span className={`h-1.5 w-1.5 rounded-full ${apiStatus ? 'bg-[#a3ff12]' : 'bg-red-400'}`}/>
              {apiStatus ? 'API ПІДКЛЮЧЕНО' : 'API НЕДОСТУПНИЙ'}
            </div>
            {codeStale && <div role="alert" title="Сервер виконує старіший код, ніж у робочій теці. Перезапустіть GramGPT: scripts/stop.ps1, потім scripts/start.ps1."
              className="hidden items-center gap-2 rounded-full border border-amber-300/30 bg-amber-300/[0.08] px-3 py-2 text-[10px] text-amber-200 sm:flex">
              <span className="h-1.5 w-1.5 rounded-full bg-amber-300"/>СЕРВЕР ЗАСТАРІВ — ПЕРЕЗАПУСТІТЬ
            </div>}
            <NotificationBell/>
            <div className="hidden h-8 w-8 items-center justify-center rounded-full bg-[#a3ff12]/15 text-xs font-bold text-[#a3ff12] sm:flex">G</div>
          </div>
        </header>

        <main className={active === 'Messages' ? 'px-3 py-5 lg:px-4 lg:py-6' : 'mx-auto max-w-[1600px] p-5 lg:p-8'}>
          {active !== 'Messages' && <div className={`flex flex-wrap items-end justify-between gap-4 ${active === 'Campaigns' ? 'mx-auto mb-4 max-w-[76rem]' : 'mb-7'}`}>
            <div>
              {active !== 'Campaigns' && active !== 'Parser' && <div className="text-xs text-gray-500">Ваш робочий простір</div>}
              <h1 className={active === 'Campaigns' ? 'text-xl font-bold tracking-tight text-sky-200' : 'mt-2 text-2xl font-bold tracking-tight text-white lg:text-3xl'}>{active === 'Parser' ? 'Парсер груп' : pageLabels[active] ?? active}</h1>
              <p className="mt-2 text-xs text-gray-400">{active === 'Campaigns'
                ? 'Плануйте публікації вакансій у погоджених групах.'
                : active === 'Parser' ? 'Пошук публічних груп, перевірка прав звичайних учасників і статистика авторів повідомлень.'
                : active === 'Priming' ? 'Пакетна перевірка службового запису про таймер автовидалення між власними акаунтами: розклад, керування й результати.'
                  : 'Керуйте робочим простором Telegram в одному місці.'}</p>
            </div>
            <div className="flex items-center gap-2 rounded-xl border border-white/[0.07] bg-[#111512] px-3 py-2 text-[11px] text-gray-400">
              <Activity size={14} className="text-[#a3ff12]"/>
              {loading ? 'Підключення…' : apiStatus ? 'Система працює' : 'Помилка з’єднання з API'}
            </div>
          </div>}

          {active === 'Dashboard' ? (
            <Dashboard apiData={apiData} apiStatus={apiStatus} setActive={setActive}/>
          ) : active === 'Accounts' ? (
            <AccountsPage/>
          ) : active === 'Channels & Chats' ? (
            <ChatCatalogPage/>
          ) : active === 'Neuro Commenting' ? (
            <NeuroCommentingPage setActive={setActive} focusedSource={focusedNeuroSource}
              clearFocus={() => setFocusedNeuroSource(null)} />
          ) : active === 'Parser' ? (
            <ParserTabs />
          ) : active === 'Priming' ? (
            <Suspense fallback={<p role="status" className="text-sm text-gray-400">Завантаження праймінгу…</p>}>
              <PrimingPage apiUrl={API_URL} />
            </Suspense>
          ) : active === 'Messages' ? (
            <Suspense fallback={<p role="status" className="text-sm text-gray-400">Завантаження повідомлень…</p>}>
              <MessengerPage apiUrl={API_URL} openAccounts={() => setActive('Accounts')} />
            </Suspense>
          ) : active === 'Settings' ? (
            <Suspense fallback={<p role="status" className="text-sm text-gray-400">Завантаження налаштувань…</p>}>
              <SettingsPage apiUrl={API_URL} />
            </Suspense>
          ) : active === 'Campaigns' ? (
            <Suspense fallback={<p role="status" className="text-sm text-gray-400">Завантаження розсилок…</p>}>
              <ChatMailingsPage SourceImportPanel={SourceImportPanel} apiUrl={API_URL}
                openCandidates={context => { setMailingDialogue(context); setActive('Кандидати') }} />
            </Suspense>
          ) : active === 'Task Manager' ? (
            <CoordinatorPage/>
          ) : active === 'Вакансії' ? (
            <VacancyAdminPage/>
          ) : active === 'Кандидати' ? (
            <CandidatesPage Section={Section} request={vacancyRequest} formatDate={localDate} mailingDialogue={mailingDialogue}/>
          ) : active === 'Analytics' ? (
            <AnalyticsPage Section={Section} request={vacancyRequest} apiUrl={API_URL} formatDate={localDate}
              availabilityLabels={availabilityLabels} chatTypeLabels={chatTypeLabels}/>
          ) : (
            <Placeholder page={active} setActive={setActive}/>
          )}
        </main>

        <footer className="border-t border-white/[0.06] px-8 py-5 text-center text-[10px] text-gray-600">
          GramGPT · Персональний локальний простір
        </footer>
      </div>
    </div>
  )
}
