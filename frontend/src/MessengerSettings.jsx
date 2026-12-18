import { useEffect, useState } from 'react'
import { Bell, Bot, RefreshCw, Settings2, Stethoscope } from 'lucide-react'
import ActionButton from './ActionButton'
import { failedAction } from './buttonActions'
import { Banner, Modal, Skeleton } from './MessengerUi'
import { accountStatusText, fullDate, languageOrder, liveStateText, sizeText } from './messengerData'

const sections = [['general', 'Загальні', Settings2], ['notifications', 'Сповіщення', Bell], ['sync', 'Синхронізація', RefreshCw], ['ai', 'AI', Bot]]

function Toggle({ label, hint, checked, onChange, disabled }) {
  return <label className="msg-list-item" style={{ gridTemplateColumns: 'minmax(0,1fr) auto', alignItems: 'center', cursor: disabled ? 'not-allowed' : 'pointer' }}>
    <span><strong style={{ fontSize: 13 }}>{label}</strong>{hint && <small style={{ display: 'block' }}>{hint}</small>}</span>
    <input type="checkbox" role="switch" aria-label={label} checked={checked} disabled={disabled} onChange={event => onChange(event.target.checked)} />
  </label>
}

function Row({ label, children, htmlFor }) {
  return <div style={{ display: 'grid', gap: 5 }}><label className="msg-file-sub" htmlFor={htmlFor}>{label}</label>{children}</div>
}

export function beep() {
  try {
    const context = new AudioContext()
    const oscillator = context.createOscillator()
    const gain = context.createGain()
    oscillator.frequency.value = 880
    gain.gain.setValueAtTime(0.0001, context.currentTime)
    gain.gain.exponentialRampToValueAtTime(0.15, context.currentTime + 0.02)
    gain.gain.exponentialRampToValueAtTime(0.0001, context.currentTime + 0.35)
    oscillator.connect(gain).connect(context.destination)
    oscillator.start()
    oscillator.stop(context.currentTime + 0.4)
    oscillator.onended = () => context.close()
  } catch { /* звук недоступний у цьому браузері */ }
}

export default function MessengerSettings({ apiUrl, request, onClose, onSaved, accounts, reloadAccounts, initial = 'general', info }) {
  const [section, setSection] = useState(initial)
  const [data, setData] = useState(null)
  const [error, setError] = useState('')
  const [diagnostics, setDiagnostics] = useState(null)
  const [health, setHealth] = useState(null)
  const [apiKey, setApiKey] = useState('')
  const [permission, setPermission] = useState(() => (typeof Notification === 'undefined' ? 'unsupported' : Notification.permission))
  const [results, setResults] = useState({})

  useEffect(() => {
    request('settings').then(setData, failure => setError(failure.message))
  }, [request])
  useEffect(() => {
    if (section !== 'sync') return
    request('diagnostics').then(setDiagnostics, failure => setError(failure.message))
    fetch(`${apiUrl}/api/health`).then(response => response.json()).then(setHealth, () => setHealth(null))
  }, [section, request, apiUrl])

  const update = (key, patch) => setData(current => ({ ...current, [key]: { ...current[key], ...patch } }))
  const save = key => async () => {
    try {
      const body = key === 'ai' ? { ...data.ai, api_key: apiKey || undefined } : data[key]
      if (key === 'ai') { delete body.api_key_set; delete body.env_key_available }
      const saved = await request(`settings/${key}`, 'PUT', body)
      if (key === 'ai') { setData(saved); setApiKey('') }
      await onSaved()
      return null
    } catch (failure) { return failedAction(failure) }
  }
  const clearKey = async () => {
    try { setData(await request('settings/ai', 'PUT', { ...data.ai, api_key_set: undefined, env_key_available: undefined, clear_key: true })); return null }
    catch (failure) { return failedAction(failure) }
  }
  const testAI = async () => {
    try {
      const unsaved = await save('ai')()
      if (unsaved) return unsaved
      const result = await request('ai/test', 'POST')
      setResults(current => ({ ...current, ai: { tone: 'info', text: result.text } }))
      return null
    } catch (failure) {
      setResults(current => ({ ...current, ai: { tone: 'danger', text: failure.message } }))
      return failedAction(failure)
    }
  }
  const askPermission = async () => {
    if (typeof Notification === 'undefined') return
    const next = await Notification.requestPermission()
    setPermission(next)
    if (next === 'granted') update('notifications', { system: true })
  }
  const testNotification = () => {
    if (data.notifications.sound) beep()
    if (data.notifications.system && permission === 'granted') new Notification('GramGPT · Повідомлення', { body: 'Перевірка сповіщень Windows.' })
    setResults(current => ({ ...current, notify: { tone: 'info', text: data.notifications.visual ? 'Сповіщення показано.' : 'Візуальні сповіщення вимкнено.' } }))
  }
  const reconnect = account => async () => {
    try {
      const result = await request(`accounts/${account.id}/reconnect`, 'POST')
      setResults(current => ({ ...current, [account.id]: { tone: result.ok ? 'info' : 'danger', text: result.text } }))
      await reloadAccounts()
      setDiagnostics(await request('diagnostics'))
      return result.ok ? null : failedAction(new Error(result.text))
    } catch (failure) { return failedAction(failure) }
  }
  const syncAccount = account => async () => {
    try { await request('sync', 'POST', { account_ids: [account.id] }); return null } catch (failure) { return failedAction(failure) }
  }
  const toggleAccountNotify = async (account, notify) => {
    try { await request(`accounts/${account.id}/notify`, 'PUT', { notify }); await reloadAccounts() } catch (failure) { setError(failure.message) }
  }

  return <Modal title="Налаштування повідомлень" size="md" onClose={onClose} label="Налаштування модуля «Повідомлення»">
    <div className="msg-settings">
      <nav role="tablist" aria-label="Розділи налаштувань">
        {sections.map(([key, label, Icon]) => <button key={key} type="button" role="tab" className="msg-cat" aria-selected={section === key} aria-pressed={section === key}
          onClick={() => setSection(key)}><Icon size={14} />{label}</button>)}
      </nav>
      <div role="tabpanel" aria-label={sections.find(row => row[0] === section)[1]} key={section} style={{ animation: 'msg-fade .2s ease-out' }}>
        {error && <Banner tone="danger">{error}</Banner>}
        {!data ? <Skeleton rows={4} /> : <>
          {section === 'general' && <>
            <Row label="Розмір тексту" htmlFor="msg-font">
              <select id="msg-font" value={data.general.font_size} onChange={event => update('general', { font_size: Number(event.target.value) })}>
                {[12, 13, 14, 15, 16, 17, 18].map(size => <option key={size} value={size}>{size} px</option>)}
              </select>
            </Row>
            <Row label="Щільність списку діалогів" htmlFor="msg-density">
              <select id="msg-density" value={data.general.density} onChange={event => update('general', { density: event.target.value })}>
                <option value="comfortable">Звичайна</option><option value="compact">Компактна</option>
              </select>
            </Row>
            <Row label="Поведінка клавіші Enter" htmlFor="msg-enter">
              <select id="msg-enter" value={data.general.enter_sends ? 'send' : 'newline'} onChange={event => update('general', { enter_sends: event.target.value === 'send' })}>
                <option value="send">Enter — надіслати, Shift+Enter — новий рядок</option>
                <option value="newline">Enter — новий рядок, Ctrl+Enter — надіслати</option>
              </select>
            </Row>
            <Toggle label="Відображати аватари" checked={data.general.avatars} onChange={value => update('general', { avatars: value })} />
            <Toggle label="Зберігати чернетки" hint="Окремо для кожного діалогу, автоматично під час введення." checked={data.general.save_drafts} onChange={value => update('general', { save_drafts: value })} />
            <Toggle label="Позначати прочитаним у Telegram під час відкриття" hint="Типово вимкнено: співрозмовник побачить, що повідомлення прочитано." checked={data.general.mark_read_on_open} onChange={value => update('general', { mark_read_on_open: value })} />
            <ActionButton type="button" className="ops-btn ops-btn-primary" onClick={save('general')}>Зберегти загальні налаштування</ActionButton>
          </>}
          {section === 'notifications' && <>
            <Toggle label="Звукові сповіщення" checked={data.notifications.sound} onChange={value => update('notifications', { sound: value })} />
            <Toggle label="Візуальні сповіщення" hint="Спливаюче повідомлення в куті екрана GramGPT." checked={data.notifications.visual} onChange={value => update('notifications', { visual: value })} />
            <Toggle label="Сповіщення Windows" hint={permission === 'granted' ? 'Дозвіл браузера надано.' : permission === 'denied' ? 'Дозвіл заблоковано в браузері — змініть його в налаштуваннях сайту.' : permission === 'unsupported' ? 'Браузер не підтримує системні сповіщення.' : 'Потрібен дозвіл браузера.'}
              checked={data.notifications.system} disabled={permission === 'unsupported' || permission === 'denied'}
              onChange={value => { if (value && permission !== 'granted') askPermission(); else update('notifications', { system: value }) }} />
            <div className="msg-actions">
              <ActionButton type="button" className="ops-btn ops-btn-primary" onClick={save('notifications')}>Зберегти сповіщення</ActionButton>
              <button type="button" className="ops-btn" onClick={testNotification}>Перевірити сповіщення</button>
            </div>
            {results.notify && <Banner tone={results.notify.tone}>{results.notify.text}</Banner>}
            <strong style={{ fontSize: 13 }}>Сповіщення окремих акаунтів</strong>
            {(accounts ?? []).map(account => <Toggle key={account.id} label={account.name} hint={account.username ? `@${account.username}` : undefined}
              checked={account.notify} onChange={value => toggleAccountNotify(account, value)} />)}
          </>}
          {section === 'sync' && <>
            <Toggle label="Автоматичне отримання повідомлень" hint="Типово ввімкнене. Для кожного підключеного акаунта тримається одне з'єднання з Telegram: нові вхідні й вихідні (також надіслані з телефона) з'являються без «Оновити». Після втрати з'єднання — автоматичне відновлення й дозвантаження пропущеного. Обмеження Telegram (FloodWait) не обходяться."
              checked={data.sync.auto} onChange={value => update('sync', { auto: value })} />
            <Row label="Повна звірка всіх діалогів кожні (секунд, не менше 30)" htmlFor="msg-interval">
              <input id="msg-interval" type="number" min={30} max={3600} value={data.sync.interval} onChange={event => update('sync', { interval: Number(event.target.value) })} />
            </Row>
            <ActionButton type="button" className="ops-btn ops-btn-primary" onClick={save('sync')}>Зберегти синхронізацію</ActionButton>
            <strong style={{ fontSize: 13 }}>Статуси акаунтів</strong>
            {!diagnostics ? <Skeleton rows={3} /> : <div className="msg-list" aria-label="Статуси синхронізації акаунтів">
              {diagnostics.accounts.map(account => {
                const [label] = accountStatusText[account.status] ?? [account.status]
                const [liveLabel] = account.live ? liveStateText[account.live.state] ?? [account.live.state] : ['отримання не запущено']
                return <div key={account.id} className="msg-list-item">
                  <strong>{account.name} <small>· {label} · {liveLabel}</small></strong>
                  {account.live?.error_text && <small style={{ color: 'var(--ops-danger)' }}>Отримання: {account.live.error_text}{account.live.retry_at ? ` Наступна спроба: ${fullDate(account.live.retry_at)}.` : ''}</small>}
                  <small>Остання синхронізація: {account.synced_at ? fullDate(account.synced_at) : 'ще не було'} · діалогів: {account.dialogs}</small>
                  {account.error_text && <small style={{ color: 'var(--ops-danger)' }}>{account.error_text}{account.retry_at ? ` Пауза до ${fullDate(account.retry_at)}.` : ''}</small>}
                  {results[account.id] && <small style={{ color: results[account.id].tone === 'danger' ? 'var(--ops-danger)' : 'var(--ops-ok)' }}>{results[account.id].text}</small>}
                  <div className="msg-actions">
                    <ActionButton type="button" className="ops-btn ops-btn-small" disabled={account.status === 'disconnected' || account.status === 'disabled'}
                      disabledReason="Акаунт відключено. Підключіть його в розділі «Акаунти»." onClick={reconnect(account)}>Перевірити підключення</ActionButton>
                    <ActionButton type="button" className="ops-btn ops-btn-small" disabled={account.status === 'disconnected' || account.status === 'disabled'}
                      disabledReason="Акаунт відключено." onClick={syncAccount(account)}>Оновити історію</ActionButton>
                  </div>
                </div>
              })}
            </div>}
            {diagnostics && <div className="msg-facts" aria-label="Діагностика">
              <div className="msg-fact"><span><Stethoscope size={12} /> Повідомлень у базі</span><b>{diagnostics.messages}</b></div>
              <div className="msg-fact"><span>Ненадіслані</span><b>{diagnostics.failed_messages}</b></div>
              <div className="msg-fact"><span>Кеш медіа</span><b>{sizeText(diagnostics.cache_bytes)}</b></div>
              <div className="msg-fact"><span>Версія контракту</span><b>{diagnostics.contract} (інтерфейс {info?.contract ?? '—'})</b></div>
              <div className="msg-fact"><span>Код сервера</span><b>{health ? `${health.revision ?? 'невідомо'} · ${health.code_stale ? 'ЗАСТАРІЛИЙ — перезапустіть GramGPT' : 'актуальний'}` : 'недоступно'}</b></div>
              <div className="msg-fact"><span>Сервер запущено</span><b>{health?.started_at ? fullDate(health.started_at) : '—'}</b></div>
            </div>}
          </>}
          {section === 'ai' && <>
            <Banner tone="info">AI лише пропонує текст і нічого не надсилає. Платні сервіси підключаються тільки вашим вибором провайдера та ключа.</Banner>
            <Row label="AI-провайдер" htmlFor="msg-provider">
              <select id="msg-provider" value={data.ai.provider} onChange={event => update('ai', { provider: event.target.value })}>
                <option value="off">Вимкнено</option>
                <option value="openai">Локальний сервер (OpenAI-сумісний: Ollama, LM Studio)</option>
                <option value="gemini">Google Gemini</option>
              </select>
            </Row>
            {data.ai.provider === 'openai' && <Row label="Адреса сервера" htmlFor="msg-url">
              <input id="msg-url" type="url" value={data.ai.base_url} placeholder="http://127.0.0.1:11434/v1" onChange={event => update('ai', { base_url: event.target.value })} />
            </Row>}
            {data.ai.provider !== 'off' && <Row label="Модель" htmlFor="msg-model">
              <input id="msg-model" type="text" value={data.ai.model} placeholder={data.ai.provider === 'gemini' ? 'gemini-3.5-flash-lite' : 'наприклад, llama3.1'} onChange={event => update('ai', { model: event.target.value })} />
            </Row>}
            {data.ai.provider !== 'off' && <Row label={`API-ключ${data.ai.provider === 'openai' ? ' (за необхідності)' : ''}`} htmlFor="msg-key">
              <input id="msg-key" type="password" autoComplete="off" value={apiKey} placeholder={data.ai.api_key_set ? 'Ключ збережено — введіть новий, щоб замінити' : 'Не задано'} onChange={event => setApiKey(event.target.value)} />
              {data.ai.api_key_set && <button type="button" className="ops-btn ops-btn-small" style={{ justifySelf: 'start' }} onClick={clearKey}>Видалити збережений ключ</button>}
            </Row>}
            {data.ai.provider === 'gemini' && <Toggle label="Використовувати ключ GramGPT (GEMINI_API_KEY)" hint={data.ai.env_key_available ? 'Ключ середовища доступний.' : 'Ключ середовища не задано.'}
              checked={data.ai.use_env_key} onChange={value => update('ai', { use_env_key: value })} />}
            <Row label="Мова відповідей" htmlFor="msg-lang">
              <select id="msg-lang" value={data.ai.language} onChange={event => update('ai', { language: event.target.value })}>
                {languageOrder.map(code => <option key={code} value={code}>{info?.languages?.[code] ?? code}</option>)}
              </select>
            </Row>
            <Row label="Власні інструкції для AI" htmlFor="msg-instructions">
              <textarea id="msg-instructions" value={data.ai.instructions} maxLength={2000} placeholder="Наприклад: звертайся на «ви», пиши коротко." onChange={event => update('ai', { instructions: event.target.value })} />
            </Row>
            <div className="msg-actions">
              <ActionButton type="button" className="ops-btn ops-btn-primary" onClick={save('ai')}>Зберегти налаштування AI</ActionButton>
              <ActionButton type="button" className="ops-btn" disabled={data.ai.provider === 'off'} disabledReason="Спершу виберіть AI-провайдера." onClick={testAI}>Перевірити підключення</ActionButton>
            </div>
            {results.ai && <Banner tone={results.ai.tone}>{results.ai.text}</Banner>}
          </>}
        </>}
      </div>
    </div>
  </Modal>
}
