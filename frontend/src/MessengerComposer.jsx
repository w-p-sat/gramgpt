import { useCallback, useEffect, useRef, useState } from 'react'
import { FileText, Image, Languages, LayoutTemplate, Mic, Music, Paperclip, Send, Smile, Sparkles, Square, Star, Trash2, Video, X } from 'lucide-react'
import { Modal, Popover } from './MessengerUi'
import {
  EMOJI, MESSENGER_CONTRACT, attachKinds, fillTemplate, guessKind, languageOrder, mediaLabels, requestKey, sizeText, templateContext,
} from './messengerData'

const kindIcons = { photo: Image, video: Video, document: FileText, audio: Music, voice: Mic }

/** Завантаження вкладення сирим тілом запиту з прогресом (XMLHttpRequest дає події upload.progress). */
function uploadFile(apiUrl, dialogId, item, caption, onProgress) {
  return new Promise((resolve, reject) => {
    const params = new URLSearchParams({ kind: item.kind, name: item.file.name || `${item.kind}.bin`, client_key: item.key, caption })
    const xhr = new XMLHttpRequest()
    xhr.open('POST', `${apiUrl}/api/messenger/dialogs/${dialogId}/attachments?${params}`)
    xhr.setRequestHeader('X-Messenger-Contract', String(MESSENGER_CONTRACT))
    xhr.setRequestHeader('Content-Type', item.file.type || 'application/octet-stream')
    xhr.upload.onprogress = event => { if (event.lengthComputable) onProgress(event.loaded / event.total) }
    xhr.onload = () => {
      let data = null
      try { data = JSON.parse(xhr.responseText) } catch { data = null }
      if (xhr.status >= 200 && xhr.status < 300) resolve(data)
      else reject(Object.assign(new Error(data?.detail?.text || (typeof data?.detail === 'string' ? data.detail : `Помилка завантаження (HTTP ${xhr.status})`)), { detail: data?.detail }))
    }
    xhr.onerror = () => reject(new Error('Сервер GramGPT недоступний. Вкладення не надіслано.'))
    xhr.send(item.file)
  })
}

function AttachPreview({ apiUrl, dialog, items, setItems, onClose, onSent, onError, onDialogChanged }) {
  const [caption, setCaption] = useState('')
  const [busy, setBusy] = useState(false)
  const [progress, setProgress] = useState({})
  const [failed, setFailed] = useState('')
  const send = async () => {
    setBusy(true); setFailed('')
    for (const [index, item] of items.entries()) {
      try {
        const message = await uploadFile(apiUrl, dialog.id, item, index === 0 ? caption : '', value => setProgress(current => ({ ...current, [item.key]: value })))
        onSent(message)
        setItems(current => current.filter(row => row.key !== item.key))
      } catch (failure) {
        if (failure.detail?.message) onSent(failure.detail.message)
        setFailed(failure.message); onError(failure.message)
        setBusy(false)
        onDialogChanged?.()
        return
      }
    }
    setBusy(false)
    onDialogChanged?.()
    onClose()
  }
  return <Modal title="Надіслати вкладення" size="sm" onClose={busy ? () => {} : onClose} label="Попередній перегляд вкладень"
    footer={<>
      <button type="button" className="ops-btn" disabled={busy} onClick={onClose}>Скасувати</button>
      <button type="button" className="ops-btn ops-btn-primary" disabled={busy || !items.length} onClick={send}>{busy ? 'Надсилання…' : `Надіслати (${items.length})`}</button>
    </>}>
    <div className="msg-side-body msg-attach-preview">
      {items.map(item => {
        const Icon = kindIcons[item.kind] ?? FileText
        return <div key={item.key} className="msg-attach-item">
          {item.preview ? <img src={item.preview} alt="" /> : <span className="msg-file-icon" style={{ width: 64, height: 64 }}><Icon size={24} /></span>}
          <span style={{ minWidth: 0, display: 'grid', gap: 4 }}>
            <span className="msg-file-name">{item.file.name}</span>
            <span className="msg-file-sub">{mediaLabels[item.kind]} · {sizeText(item.file.size)}</span>
            {busy && <span className="msg-progress" aria-label="Прогрес завантаження"><i style={{ width: `${Math.round((progress[item.key] ?? 0) * 100)}%` }} /></span>}
          </span>
          <button type="button" className="msg-icon" disabled={busy} aria-label={`Видалити вкладення ${item.file.name}`} onClick={() => setItems(current => current.filter(row => row.key !== item.key))}><Trash2 size={15} /></button>
        </div>
      })}
      {items.some(item => item.file.size > 50 * 1024 * 1024) && <p className="msg-compose-hint" data-tone="danger">Файли понад 50 МБ не надсилаються.</p>}
      <label className="msg-file-sub" htmlFor="msg-caption">Підпис</label>
      <textarea id="msg-caption" aria-label="Підпис до вкладення" maxLength={1024} value={caption} onChange={event => setCaption(event.target.value)} placeholder="Підпис (необов'язково)" />
      {busy && <p className="msg-file-sub" role="status">Завантаження вкладення в Telegram…</p>}
      {failed && <p className="msg-compose-hint" data-tone="danger" role="alert">{failed}</p>}
    </div>
  </Modal>
}

export default function MessengerComposer({ apiUrl, request, dialog, settings, locked, text, setText, replyTo, clearReply, onSent, onError,
  onOpenTemplates, onOpenAI, dropped, templates, info, onDialogChanged }) {
  const [panel, setPanel] = useState(null)
  const [items, setItems] = useState([])
  const [picker, setPicker] = useState(null)
  const [recording, setRecording] = useState(null)
  const recordControl = useRef(null)
  const [seconds, setSeconds] = useState(0)
  const [sending, setSending] = useState(false)
  const [savedState, setSavedState] = useState('')
  const [translate, setTranslate] = useState({ target: 'en', busy: false, detected: null, error: '' })
  const [templateSearch, setTemplateSearch] = useState('')
  const input = useRef(null)
  const fileInput = useRef(null)
  const lastSaved = useRef(dialog.draft ?? '')
  const dialogId = dialog.id
  const enterSends = settings?.enter_sends !== false
  const keysHint = enterSends ? 'Enter — надіслати, Shift+Enter — новий рядок' : 'Ctrl+Enter — надіслати, Enter — новий рядок'

  // Автозбереження чернетки окремо для кожного діалогу.
  useEffect(() => { lastSaved.current = dialog.draft ?? '' }, [dialogId]) // eslint-disable-line react-hooks/exhaustive-deps
  useEffect(() => {
    if (locked || settings?.save_drafts === false || text === lastSaved.current) return undefined
    const timer = setTimeout(async () => {
      try {
        await request(`dialogs/${dialogId}/draft`, 'PUT', { text })
        lastSaved.current = text
        setSavedState(text.trim() ? 'Чернетку збережено' : '')
        onDialogChanged?.()
      } catch { setSavedState('Чернетку не збережено') }
    }, 700)
    return () => clearTimeout(timer)
  }, [text, dialogId, locked, settings?.save_drafts, request, onDialogChanged])

  useEffect(() => {
    const node = input.current
    if (!node) return
    node.style.height = 'auto'
    node.style.height = `${Math.min(180, node.scrollHeight)}px`
  }, [text])

  useEffect(() => { input.current?.focus() }, [dialogId, replyTo])

  const addFiles = useCallback((files, wanted) => {
    const next = files.map(file => ({
      file, key: requestKey(), kind: guessKind(file, wanted),
      preview: file.type.startsWith('image/') ? URL.createObjectURL(file) : null,
    }))
    setItems(current => [...current, ...next])
  }, [])
  useEffect(() => { if (dropped?.files?.length) addFiles(dropped.files) }, [dropped, addFiles])

  const send = async () => {
    const body = text.trim()
    if (!body || sending || locked) return
    const key = requestKey()
    const temp = { id: `temp-${key}`, temp: true, out: true, text: body, date: new Date().toISOString(), sort_key: Number.MAX_SAFE_INTEGER,
      status: 'pending', reactions: [], links: [], media: {}, reply_to: replyTo ? { telegram_id: replyTo.telegram_id, text: replyTo.text, out: replyTo.out } : null }
    onSent(temp)
    setSending(true)
    setText('')
    lastSaved.current = ''
    const reply = replyTo?.telegram_id ?? null
    clearReply()
    try {
      onSent(await request(`dialogs/${dialogId}/messages`, 'POST', { text: body, client_key: key, reply_to_id: reply }), temp.id)
    } catch (failure) {
      if (failure.detail?.message) onSent(failure.detail.message, temp.id)
      else { onSent({ ...temp, status: 'failed', error_text: failure.message }, temp.id); setText(body) }
      onError(failure.message)
    } finally {
      setSending(false)
      onDialogChanged?.()
    }
  }

  const onKeyDown = event => {
    if (event.key !== 'Enter' || event.nativeEvent.isComposing) return
    if (enterSends ? !event.shiftKey : event.ctrlKey || event.metaKey) { event.preventDefault(); send() }
  }

  const insert = value => {
    const node = input.current
    if (!node) { setText(text + value); return }
    const start = node.selectionStart ?? text.length
    const end = node.selectionEnd ?? text.length
    setText(text.slice(0, start) + value + text.slice(end))
    requestAnimationFrame(() => { node.focus(); node.selectionStart = node.selectionEnd = start + value.length })
  }

  const startRecording = async () => {
    if (!navigator.mediaDevices?.getUserMedia || typeof MediaRecorder === 'undefined') { onError('Браузер не підтримує запис звуку.'); return }
    try {
      const stream = await navigator.mediaDevices.getUserMedia({ audio: true })
      const type = ['audio/ogg;codecs=opus', 'audio/webm;codecs=opus', 'audio/webm'].find(value => MediaRecorder.isTypeSupported(value)) || ''
      const recorder = new MediaRecorder(stream, type ? { mimeType: type } : undefined)
      const chunks = []
      const control = { cancelled: false }
      recordControl.current = control
      recorder.ondataavailable = event => { if (event.data.size) chunks.push(event.data) }
      recorder.onstop = () => {
        stream.getTracks().forEach(track => track.stop())
        if (control.cancelled || !chunks.length) return
        const mime = recorder.mimeType || 'audio/webm'
        const ogg = mime.includes('ogg')
        const file = new File(chunks, `voice-${Date.now()}.${ogg ? 'ogg' : 'webm'}`, { type: mime.split(';')[0] })
        // Telegram показує голосовим лише OGG/Opus; інший формат надсилається як аудіофайл.
        addFiles([file], ogg ? 'voice' : 'audio')
      }
      recorder.start()
      setSeconds(0)
      setRecording(recorder)
    } catch {
      onError('Немає доступу до мікрофона. Дозвольте запис у браузері.')
    }
  }
  useEffect(() => {
    if (!recording) return undefined
    const timer = setInterval(() => setSeconds(value => value + 1), 1000)
    return () => clearInterval(timer)
  }, [recording])
  const stopRecording = cancel => {
    if (!recording) return
    if (recordControl.current) recordControl.current.cancelled = cancel
    recording.stop()
    setRecording(null)
  }

  const runTranslate = async () => {
    if (!text.trim()) return
    setTranslate(current => ({ ...current, busy: true, error: '' }))
    try {
      const result = await request('ai/translate', 'POST', { text, target: translate.target })
      setText(result.text)
      setTranslate(current => ({ ...current, busy: false, detected: result.detected }))
      setPanel(null)
    } catch (failure) {
      setTranslate(current => ({ ...current, busy: false, error: failure.message }))
    }
  }

  const close = useCallback(() => setPanel(null), [])
  const toggle = name => setPanel(current => current === name ? null : name)
  const filteredTemplates = (templates?.templates ?? []).filter(row => !templateSearch.trim()
    || `${row.title} ${row.text}`.toLowerCase().includes(templateSearch.trim().toLowerCase()))

  return <div className="msg-composer">
    {replyTo && <div className="msg-replying"><span>Відповідь на: {replyTo.text || mediaLabels[replyTo.media_kind] || 'повідомлення'}</span>
      <button type="button" className="msg-icon msg-icon-plain" aria-label="Скасувати відповідь" onClick={clearReply}><X size={14} /></button></div>}
    <div className="msg-compose-row">
      <div className="msg-compose-tools">
        <button type="button" className="msg-icon" data-popover-toggle aria-label="Вкладення" title="Вкладення" aria-pressed={panel === 'attach'} disabled={locked} onClick={() => toggle('attach')}><Paperclip size={17} /></button>
        {panel === 'attach' && <Popover onClose={close} label="Меню вкладень" style={{ left: 0, minWidth: 180 }}>
          {attachKinds.map(([kind, label, accept]) => {
            const Icon = kindIcons[kind]
            return <button key={kind} type="button" className="msg-menu-item" style={{ width: '100%' }} onClick={() => {
              setPicker(kind); setPanel(null)
              requestAnimationFrame(() => { if (fileInput.current) { fileInput.current.accept = accept; fileInput.current.click() } })
            }}><Icon size={15} />{label}</button>
          })}
        </Popover>}
        <button type="button" className="msg-icon" data-popover-toggle aria-label="Емодзі" title="Емодзі" aria-pressed={panel === 'emoji'} onClick={() => toggle('emoji')}><Smile size={17} /></button>
        {panel === 'emoji' && <Popover onClose={close} className="msg-emoji" label="Емодзі">
          {EMOJI.map(emoji => <button key={emoji} type="button" aria-label={`Вставити ${emoji}`} onClick={() => insert(emoji)}>{emoji}</button>)}
        </Popover>}
        <button type="button" className="msg-icon" data-popover-toggle aria-label="Шаблони" title="Шаблони" aria-pressed={panel === 'templates'} onClick={() => toggle('templates')}><LayoutTemplate size={17} /></button>
        {panel === 'templates' && <Popover onClose={close} className="msg-quickpanel" label="Шаблони повідомлень">
          <input className="msg-search" type="search" autoFocus aria-label="Пошук шаблонів" placeholder="Пошук шаблонів" value={templateSearch} onChange={event => setTemplateSearch(event.target.value)} />
          {filteredTemplates.length ? filteredTemplates.map(row => <button key={row.id} type="button" className="msg-tpl"
            onClick={() => { insert(fillTemplate(row.text, templateContext(dialog))); setPanel(null) }}>
            <span style={{ display: 'flex', gap: 6, alignItems: 'center' }}>{row.favorite && <Star size={12} color="#f8c35b" />}<strong>{row.title}</strong></span>
            <small>{fillTemplate(row.text, templateContext(dialog))}</small>
          </button>) : <span className="msg-file-sub" style={{ padding: 8 }}>{templates?.templates?.length ? 'Нічого не знайдено.' : 'Шаблонів ще немає.'}</span>}
          <button type="button" className="ops-btn ops-btn-small" onClick={() => { setPanel(null); onOpenTemplates() }}>Керувати шаблонами</button>
        </Popover>}
        <button type="button" className="msg-icon" data-popover-toggle aria-label="Переклад" title="Переклад чернетки" aria-pressed={panel === 'translate'} onClick={() => toggle('translate')}><Languages size={17} /></button>
        {panel === 'translate' && <Popover onClose={close} label="Переклад чернетки" style={{ left: 60, width: 290, display: 'grid', gap: 8 }}>
          <strong style={{ fontSize: 13 }}>Перекласти чернетку</strong>
          <select aria-label="Мова перекладу" value={translate.target} onChange={event => setTranslate(current => ({ ...current, target: event.target.value }))}>
            {languageOrder.map(code => <option key={code} value={code}>{info?.languages?.[code] ?? code}</option>)}
          </select>
          {translate.detected && <span className="msg-file-sub">Визначена мова: {info?.languages?.[translate.detected] ?? translate.detected}</span>}
          {translate.error && <span className="msg-compose-hint" data-tone="danger" role="alert">{translate.error}</span>}
          <button type="button" className="ops-btn ops-btn-primary ops-btn-small" disabled={!text.trim() || translate.busy} onClick={runTranslate}>{translate.busy ? 'Переклад…' : 'Перекласти'}</button>
          {!text.trim() && <span className="msg-file-sub">Спершу введіть текст повідомлення.</span>}
        </Popover>}
        <button type="button" className="msg-icon" aria-label="AI-помічник" title="AI-помічник" onClick={onOpenAI}><Sparkles size={17} /></button>
      </div>
      {recording
        ? <div className="msg-recording" role="status"><i />Запис {Math.floor(seconds / 60)}:{String(seconds % 60).padStart(2, '0')}
          <button type="button" className="ops-btn ops-btn-small" style={{ marginLeft: 'auto' }} onClick={() => stopRecording(true)}>Скасувати</button></div>
        : <textarea ref={input} className="msg-input" rows={1} aria-label="Повідомлення" disabled={locked}
          placeholder={locked ? 'Надсилання недоступне' : 'Напишіть повідомлення…'} title={keysHint}
          value={text} maxLength={4096} onChange={event => setText(event.target.value)} onKeyDown={onKeyDown}
          onPaste={event => { const files = [...(event.clipboardData?.files ?? [])]; if (files.length) { event.preventDefault(); addFiles(files) } }} />}
      {recording
        ? <button type="button" className="msg-send" aria-label="Завершити запис" title="Завершити запис" onClick={() => stopRecording(false)}><Square size={16} /></button>
        : text.trim()
          ? <button type="button" className="msg-send" aria-label="Надіслати" title="Надіслати" disabled={locked || sending} onClick={send}><Send size={17} /></button>
          : <button type="button" className="msg-icon" style={{ width: 42, height: 40 }} aria-label="Голосове повідомлення" title="Записати голосове" disabled={locked} onClick={startRecording}><Mic size={17} /></button>}
    </div>
    <div className="msg-compose-hint"><span>{text.length > 3800 ? `${text.length} / 4096` : savedState || keysHint}</span><span>{dialog.account}</span></div>
    <input ref={fileInput} type="file" hidden multiple aria-label="Вибір файлу" onChange={event => { addFiles([...event.target.files], picker); event.target.value = '' }} />
    {items.length > 0 && <AttachPreview apiUrl={apiUrl} dialog={dialog} items={items} setItems={setItems} onClose={() => setItems([])} onSent={onSent} onError={onError} onDialogChanged={onDialogChanged} />}
  </div>
}
