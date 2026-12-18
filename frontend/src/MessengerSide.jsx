import { useCallback, useEffect, useState } from 'react'
import { Copy, Download, FileText, Image, Link2, Pencil, Plug, Plus, Sparkles, StickyNote, Tag, Trash2, X } from 'lucide-react'
import { Avatar, Banner, EmptyState, MediaViewer, Skeleton } from './MessengerUi'
import { editModes, fullDate, languageOrder, sizeText, tagColors } from './messengerData'

const infoTabs = [['profile', 'Профіль'], ['media', 'Медіа'], ['files', 'Файли'], ['links', 'Посилання'], ['notes', 'Нотатки'], ['tags', 'Теги']]
const aiTabs = [['reply', 'Відповідь'], ['editor', 'Редактор'], ['translate', 'Перекладач'], ['analysis', 'Аналіз діалогу']]

function Shared({ apiUrl, request, dialog, kind, revision }) {
  const [data, setData] = useState(null)
  const [viewer, setViewer] = useState(null)
  useEffect(() => {
    const run = { live: true }
    setData(null)
    request(`dialogs/${dialog.id}/shared?kind=${kind}`).then(next => { if (run.live) setData(next) }, failure => { if (run.live) setData({ rows: [], error: failure.message }) })
    return () => { run.live = false }
  }, [request, dialog.id, kind, revision])
  if (!data) return <Skeleton rows={4} height={kind === 'media' ? 90 : 48} />
  const note = !data.history_complete && <p className="msg-file-sub">Показано вкладення із завантаженої історії. Прокрутіть переписку вгору, щоб завантажити старіші.</p>
  if (data.error) return <Banner tone="danger">{data.error}</Banner>
  if (!data.rows.length) {
    return <>{<EmptyState icon={kind === 'media' ? Image : kind === 'files' ? FileText : Link2}
      title={kind === 'media' ? 'Фото й відео немає' : kind === 'files' ? 'Файлів немає' : 'Посилань немає'} />}{note}</>
  }
  if (kind === 'media') {
    return <>
      <div className="msg-grid" aria-label="Медіа діалогу">{data.rows.map((row, index) => <button key={row.id} type="button" data-video={row.media_kind !== 'photo' || undefined}
        aria-label={row.media_kind === 'photo' ? 'Відкрити фото' : 'Відкрити відео'} onClick={() => setViewer(index)}>
        <img src={`${apiUrl}${row.thumb}`} alt="" loading="lazy" decoding="async" /></button>)}</div>
      {note}
      {viewer !== null && <MediaViewer apiUrl={apiUrl} items={data.rows} index={viewer} onIndex={setViewer} onClose={() => setViewer(null)} />}
    </>
  }
  if (kind === 'files') {
    return <><div className="msg-list" aria-label="Файли діалогу">{data.rows.map(row => <div key={row.id} className="msg-list-item" style={{ gridTemplateColumns: 'minmax(0,1fr) auto', alignItems: 'center' }}>
      <span style={{ minWidth: 0 }}><div className="msg-file-name">{row.media?.name || (row.media_kind === 'voice' ? 'Голосове повідомлення' : 'Файл')}</div>
        <small>{[sizeText(row.media?.size), fullDate(row.date)].filter(Boolean).join(' · ')}</small></span>
      <a className="msg-icon" href={`${apiUrl}${row.url}`} download={row.media?.name || true} aria-label={`Зберегти ${row.media?.name || 'файл'}`} title="Зберегти"><Download size={15} /></a>
    </div>)}</div>{note}</>
  }
  return <><div className="msg-list" aria-label="Посилання діалогу">{data.rows.map((row, index) => <a key={`${row.message_id}-${index}`} className="msg-list-item" href={row.url} target="_blank" rel="noreferrer noopener">
    {row.title && <strong>{row.title}</strong>}<span style={{ color: 'var(--ops-link)', overflowWrap: 'anywhere' }}>{row.url}</span>
    <small>{row.out ? 'Ви' : dialog.title} · {fullDate(row.date)}</small></a>)}</div>{note}</>
}

function Notes({ request, dialog }) {
  const [rows, setRows] = useState(null)
  const [text, setText] = useState('')
  const [editing, setEditing] = useState(null)
  const [error, setError] = useState('')
  const load = useCallback(() => request(`dialogs/${dialog.id}/notes`).then(setRows, failure => setError(failure.message)), [request, dialog.id])
  useEffect(() => { setRows(null); load() }, [load])
  const save = async () => {
    try {
      if (editing) await request(`notes/${editing.id}`, 'PATCH', { text: editing.text })
      else await request(`dialogs/${dialog.id}/notes`, 'POST', { text })
      setText(''); setEditing(null); setError(''); await load()
    } catch (failure) { setError(failure.message) }
  }
  const remove = async row => {
    if (!window.confirm('Видалити нотатку?')) return
    try { await request(`notes/${row.id}`, 'DELETE'); await load() } catch (failure) { setError(failure.message) }
  }
  return <>
    <p className="msg-file-sub">Внутрішні нотатки GramGPT. У Telegram не надсилаються.</p>
    <div className="msg-note"><textarea aria-label="Нова нотатка" placeholder="Нотатка про співрозмовника" value={text} maxLength={5000} onChange={event => setText(event.target.value)} /></div>
    <button type="button" className="ops-btn ops-btn-primary ops-btn-small" disabled={!text.trim()} onClick={save}>Додати нотатку</button>
    {error && <Banner tone="danger">{error}</Banner>}
    {rows === null ? <Skeleton rows={2} /> : !rows.length ? <EmptyState icon={StickyNote} title="Нотаток немає" /> : <div className="msg-list" aria-label="Нотатки">
      {rows.map(row => editing?.id === row.id
        ? <div key={row.id} className="msg-list-item">
          <textarea aria-label="Редагування нотатки" value={editing.text} maxLength={5000} onChange={event => setEditing({ ...editing, text: event.target.value })} />
          <div className="msg-actions"><button type="button" className="ops-btn ops-btn-primary ops-btn-small" disabled={!editing.text.trim()} onClick={save}>Зберегти нотатку</button>
            <button type="button" className="ops-btn ops-btn-small" onClick={() => setEditing(null)}>Скасувати</button></div>
        </div>
        : <div key={row.id} className="msg-list-item">
          <span style={{ whiteSpace: 'pre-wrap' }}>{row.text}</span>
          <small>{fullDate(row.updated_at)}</small>
          <div className="msg-actions">
            <button type="button" className="msg-icon" aria-label="Редагувати нотатку" title="Редагувати" onClick={() => setEditing({ id: row.id, text: row.text })}><Pencil size={14} /></button>
            <button type="button" className="msg-icon" aria-label="Видалити нотатку" title="Видалити" onClick={() => remove(row)}><Trash2 size={14} /></button>
          </div>
        </div>)}
    </div>}
  </>
}

function Tags({ request, dialog, tags, onTagsChanged, onDialogChanged }) {
  const [name, setName] = useState('')
  const [color, setColor] = useState(tagColors[0])
  const [error, setError] = useState('')
  const assign = async ids => {
    try { await request(`dialogs/${dialog.id}/tags`, 'PUT', { tag_ids: ids }); await Promise.all([onDialogChanged(), onTagsChanged()]) } catch (failure) { setError(failure.message) }
  }
  const create = async () => {
    try {
      const tag = await request('tags', 'POST', { name: name.trim(), color })
      setName(''); setError('')
      await onTagsChanged()
      await assign([...dialog.tags, tag.id])
    } catch (failure) { setError(failure.message) }
  }
  const remove = async tag => {
    if (!window.confirm(`Видалити тег «${tag.name}» з усіх діалогів?`)) return
    try { await request(`tags/${tag.id}`, 'DELETE'); await onTagsChanged(); await onDialogChanged() } catch (failure) { setError(failure.message) }
  }
  return <>
    <p className="msg-file-sub">Позначте діалог тегами — за ними можна фільтрувати список діалогів.</p>
    <div className="msg-list" aria-label="Теги діалогу">
      {(tags ?? []).map(tag => {
        const on = dialog.tags.includes(tag.id)
        return <div key={tag.id} className="msg-list-item" style={{ gridTemplateColumns: 'auto minmax(0,1fr) auto auto', alignItems: 'center' }}>
          <input type="checkbox" aria-label={`Тег ${tag.name}`} checked={on} onChange={() => assign(on ? dialog.tags.filter(id => id !== tag.id) : [...dialog.tags, tag.id])} />
          <span className="msg-chip" style={{ '--chip': tag.color, justifySelf: 'start', cursor: 'default' }}><Tag size={11} />{tag.name}</span>
          <small>{tag.dialogs ?? 0}</small>
          <button type="button" className="msg-icon msg-icon-plain" aria-label={`Видалити тег ${tag.name}`} onClick={() => remove(tag)}><X size={14} /></button>
        </div>
      })}
      {!tags?.length && <span className="msg-file-sub">Тегів ще немає.</span>}
    </div>
    <strong style={{ fontSize: 13 }}>Новий тег</strong>
    <input type="text" aria-label="Назва тегу" placeholder="Наприклад: Новий кандидат" value={name} maxLength={60} onChange={event => setName(event.target.value)} />
    <div className="msg-actions" role="radiogroup" aria-label="Колір тегу">
      {tagColors.map(value => <button key={value} type="button" role="radio" aria-checked={color === value} aria-label={`Колір ${value}`}
        style={{ width: 24, height: 24, borderRadius: '50%', background: value, border: color === value ? '2px solid #fff' : '2px solid transparent', cursor: 'pointer' }}
        onClick={() => setColor(value)} />)}
    </div>
    <button type="button" className="ops-btn ops-btn-primary ops-btn-small" disabled={!name.trim()} onClick={create}><Plus size={14} /> Створити тег</button>
    {error && <Banner tone="danger">{error}</Banner>}
  </>
}

function Profile({ apiUrl, dialog }) {
  const facts = [
    ["Ім'я", [dialog.first_name, dialog.last_name].filter(Boolean).join(' ') || dialog.title],
    ['Username', dialog.username ? `@${dialog.username}` : 'немає'],
    ['Телефон', dialog.phone ? `+${dialog.phone}` : 'приховано'],
    ['Telegram ID', dialog.peer_id],
    ['Акаунт діалогу', dialog.account],
    ['Перше повідомлення', dialog.first_message_at ? fullDate(dialog.first_message_at) : 'ще не завантажено'],
    ['Останнє повідомлення', fullDate(dialog.last_at)],
  ]
  return <>
    <div className="msg-profile"><Avatar apiUrl={apiUrl} src={dialog.avatar} name={dialog.title} id={dialog.peer_id} size="xl" />
      <strong>{dialog.title}</strong>{dialog.is_bot && <span className="msg-chat-account">бот</span>}</div>
    <div className="msg-facts">{facts.map(([label, value]) => <div key={label} className="msg-fact"><span>{label}</span><b>{value}</b></div>)}</div>
  </>
}

function AIOff({ onSettings }) {
  return <EmptyState icon={Plug} title="AI не підключено" action={<button type="button" className="ops-btn ops-btn-primary ops-btn-small" onClick={onSettings}>Налаштувати AI</button>}>
    Виберіть провайдера в «Налаштування → AI»: локальний сервер (Ollama, LM Studio) або Gemini. AI лише пропонує текст і нічого не надсилає.
  </EmptyState>
}

function Working({ label }) {
  return <div className="msg-list" role="status" aria-label={label}><span className="msg-file-sub"><Sparkles size={13} /> {label}</span><Skeleton rows={3} height={56} /></div>
}

function ReplyTab({ request, dialog, onInsert }) {
  const [state, setState] = useState({ busy: false, variants: [], error: '' })
  const [adjusting, setAdjusting] = useState(null)
  const generate = async () => {
    setState(current => ({ ...current, busy: true, error: '' }))
    try { setState({ busy: false, variants: (await request('ai/replies', 'POST', { dialog_id: dialog.id, count: 3 })).variants, error: '' }) }
    catch (failure) { setState(current => ({ ...current, busy: false, error: failure.message })) }
  }
  const adjust = async (index, how) => {
    setAdjusting(index)
    try {
      const [text] = (await request('ai/replies', 'POST', { dialog_id: dialog.id, variant: state.variants[index], adjust: how })).variants
      setState(current => ({ ...current, variants: current.variants.map((row, position) => position === index ? text : row) }))
    } catch (failure) { setState(current => ({ ...current, error: failure.message })) }
    finally { setAdjusting(null) }
  }
  return <>
    <p className="msg-file-sub">AI аналізує завантажену переписку й пропонує варіанти. Нічого не надсилається: ви вставляєте й перевіряєте текст самі.</p>
    <div className="msg-actions">
      <button type="button" className="ops-btn ops-btn-primary ops-btn-small" disabled={state.busy} onClick={generate}>{state.variants.length ? 'Перегенерувати' : 'Згенерувати'}</button>
    </div>
    {state.error && <Banner tone="danger">{state.error}</Banner>}
    {state.busy ? <Working label="AI генерує відповідь…" /> : state.variants.map((variant, index) => <div key={index} className="msg-variant" aria-label={`Варіант ${index + 1}`}>
      <p>{adjusting === index ? 'Оновлення варіанта…' : variant}</p>
      <div className="msg-actions">
        <button type="button" className="ops-btn ops-btn-small" disabled={adjusting !== null} onClick={() => adjust(index, 'shorter')}>Скоротити</button>
        <button type="button" className="ops-btn ops-btn-small" disabled={adjusting !== null} onClick={() => adjust(index, 'longer')}>Деталізувати</button>
        <button type="button" className="ops-btn ops-btn-primary ops-btn-small" onClick={() => onInsert(variant)}>Вставити в повідомлення</button>
        <button type="button" className="msg-icon" aria-label="Копіювати варіант" title="Копіювати" onClick={() => navigator.clipboard.writeText(variant).catch(() => {})}><Copy size={14} /></button>
      </div>
    </div>)}
  </>
}

function EditorTab({ request, text, onReplace }) {
  const [mode, setMode] = useState('fix')
  const [tone, setTone] = useState('ввічливий')
  const [instruction, setInstruction] = useState('')
  const [state, setState] = useState({ busy: false, result: '', error: '' })
  const run = async () => {
    setState({ busy: true, result: '', error: '' })
    try { setState({ busy: false, result: (await request('ai/edit', 'POST', { text, mode, tone, instruction })).text, error: '' }) }
    catch (failure) { setState({ busy: false, result: '', error: failure.message }) }
  }
  return <>
    <p className="msg-file-sub">Покращення тексту, написаного в полі повідомлення.</p>
    <div className="msg-list" role="radiogroup" aria-label="Режим редагування">
      {editModes.map(([value, label]) => <label key={value} className="msg-list-item" style={{ gridTemplateColumns: 'auto 1fr', alignItems: 'center', cursor: 'pointer' }}>
        <input type="radio" name="msg-edit-mode" checked={mode === value} onChange={() => setMode(value)} />{label}</label>)}
    </div>
    {mode === 'tone' && <input type="text" aria-label="Потрібний тон" value={tone} maxLength={60} onChange={event => setTone(event.target.value)} placeholder="Наприклад: впевнений" />}
    {mode === 'custom' && <textarea aria-label="Власна інструкція" value={instruction} maxLength={1000} onChange={event => setInstruction(event.target.value)} placeholder="Що змінити в тексті" />}
    <button type="button" className="ops-btn ops-btn-primary ops-btn-small" disabled={!text.trim() || state.busy} onClick={run}>{state.busy ? 'AI редагує…' : 'Покращити текст'}</button>
    {!text.trim() && <span className="msg-file-sub">Спершу введіть текст у полі повідомлення.</span>}
    {state.error && <Banner tone="danger">{state.error}</Banner>}
    {state.busy && <Working label="AI редагує текст…" />}
    {state.result && <div className="msg-variant"><p>{state.result}</p><div className="msg-actions">
      <button type="button" className="ops-btn ops-btn-primary ops-btn-small" onClick={() => onReplace(state.result)}>Вставити в повідомлення</button>
      <button type="button" className="msg-icon" aria-label="Копіювати результат" onClick={() => navigator.clipboard.writeText(state.result).catch(() => {})}><Copy size={14} /></button>
    </div></div>}
  </>
}

function TranslateTab({ request, info, text, seed, onReplace }) {
  const [source, setSource] = useState(seed ?? text)
  const [target, setTarget] = useState(info?.general?.language || 'uk')
  const [from, setFrom] = useState('auto')
  const [state, setState] = useState({ busy: false, result: '', detected: null, error: '' })
  useEffect(() => { if (seed) setSource(seed) }, [seed])
  const run = async () => {
    setState({ busy: true, result: '', detected: null, error: '' })
    try {
      const result = await request('ai/translate', 'POST', { text: source, target, source: from })
      setState({ busy: false, result: result.text, detected: result.detected, error: '' })
    } catch (failure) { setState({ busy: false, result: '', detected: null, error: failure.message }) }
  }
  const languages = info?.languages ?? {}
  return <>
    <p className="msg-file-sub">Переклад отриманих повідомлень (меню правої кнопки миші → «Перекласти») або власної чернетки.</p>
    <div className="msg-actions">
      <button type="button" className="ops-btn ops-btn-small" disabled={!text.trim()} onClick={() => setSource(text)}>Взяти чернетку</button>
    </div>
    <textarea aria-label="Текст для перекладу" value={source} maxLength={4096} onChange={event => setSource(event.target.value)} placeholder="Текст для перекладу" />
    <div className="msg-actions">
      <select aria-label="Мова оригіналу" value={from} onChange={event => setFrom(event.target.value)}>
        <option value="auto">Автоматично</option>{languageOrder.map(code => <option key={code} value={code}>{languages[code] ?? code}</option>)}
      </select>
      <span>→</span>
      <select aria-label="Мова перекладу" value={target} onChange={event => setTarget(event.target.value)}>
        {languageOrder.map(code => <option key={code} value={code}>{languages[code] ?? code}</option>)}
      </select>
    </div>
    <button type="button" className="ops-btn ops-btn-primary ops-btn-small" disabled={!source.trim() || state.busy} onClick={run}>{state.busy ? 'Переклад…' : 'Перекласти'}</button>
    {state.error && <Banner tone="danger">{state.error}</Banner>}
    {state.busy && <Working label="AI перекладає…" />}
    {state.result && <div className="msg-variant">
      {state.detected && <small className="msg-file-sub">Мова оригіналу: {languages[state.detected] ?? state.detected}</small>}
      <p>{state.result}</p>
      <div className="msg-actions">
        <button type="button" className="ops-btn ops-btn-primary ops-btn-small" onClick={() => onReplace(state.result)}>Вставити в повідомлення</button>
        <button type="button" className="msg-icon" aria-label="Копіювати переклад" onClick={() => navigator.clipboard.writeText(state.result).catch(() => {})}><Copy size={14} /></button>
      </div>
    </div>}
  </>
}

function AnalysisTab({ request, dialog }) {
  const [state, setState] = useState({ busy: false, result: null, error: '' })
  const run = async () => {
    setState({ busy: true, result: null, error: '' })
    try { setState({ busy: false, result: await request('ai/analyze', 'POST', { dialog_id: dialog.id }), error: '' }) }
    catch (failure) { setState({ busy: false, result: null, error: failure.message }) }
  }
  const result = state.result
  return <>
    <p className="msg-file-sub">Короткий зміст, запитання співрозмовника, невирішені питання й наступний крок за завантаженою перепискою.</p>
    <button type="button" className="ops-btn ops-btn-primary ops-btn-small" disabled={state.busy} onClick={run}>{result ? 'Оновити аналіз' : 'Проаналізувати діалог'}</button>
    {state.error && <Banner tone="danger">{state.error}</Banner>}
    {state.busy && <Working label="AI аналізує діалог…" />}
    {result && <div className="msg-list" aria-label="Аналіз діалогу">
      <div className="msg-list-item"><strong>Короткий зміст</strong><span>{result.summary || '—'}</span></div>
      <div className="msg-list-item"><strong>Основні запитання</strong>{result.questions.length ? <ul style={{ margin: 0, paddingLeft: 18 }}>{result.questions.map((row, index) => <li key={index}>{row}</li>)}</ul> : <span>—</span>}</div>
      <div className="msg-list-item"><strong>Невирішені питання</strong>{result.open_issues.length ? <ul style={{ margin: 0, paddingLeft: 18 }}>{result.open_issues.map((row, index) => <li key={index}>{row}</li>)}</ul> : <span>—</span>}</div>
      <div className="msg-list-item"><strong>Рекомендований наступний крок</strong><span>{result.next_step || '—'}</span></div>
    </div>}
  </>
}

export default function MessengerSide({ apiUrl, request, mode, setMode, dialog, revision, tags, onTagsChanged, onDialogChanged, info,
  text, setText, translateSeed, onClose, onSettings, infoTab, setInfoTab, aiTab, setAiTab }) {
  const list = mode === 'ai' ? aiTabs : infoTabs
  const tab = mode === 'ai' ? aiTab : infoTab
  const setTab = mode === 'ai' ? setAiTab : setInfoTab
  const aiOff = !info?.ai?.configured
  return <aside className="msg-panel msg-side" aria-label={mode === 'ai' ? 'AI-помічник' : 'Інформація про співрозмовника'}>
    <div className="msg-panel-head">
      <div className="msg-actions" role="tablist" aria-label="Режим панелі" style={{ flex: 1 }}>
        <button type="button" role="tab" className="msg-tab" aria-selected={mode === 'info'} onClick={() => setMode('info')}>Інформація</button>
        <button type="button" role="tab" className="msg-tab" aria-selected={mode === 'ai'} onClick={() => setMode('ai')}><Sparkles size={13} /> AI-помічник</button>
      </div>
      <button type="button" className="msg-icon msg-icon-plain" aria-label="Закрити панель" title="Закрити панель" onClick={onClose}><X size={16} /></button>
    </div>
    <div className="msg-side-tabs" role="tablist" aria-label={mode === 'ai' ? 'Вкладки AI-помічника' : 'Вкладки інформації'}>
      {list.map(([key, label]) => <button key={key} type="button" role="tab" className="msg-tab" aria-selected={tab === key} onClick={() => setTab(key)}>{label}</button>)}
    </div>
    <div className="msg-scroll">
      {!dialog ? <EmptyState title="Діалог не вибрано">Виберіть діалог, щоб побачити інформацію й AI-інструменти.</EmptyState>
        : <div className="msg-side-body" key={`${mode}-${tab}-${dialog.id}`}>
          {mode === 'info' && tab === 'profile' && <Profile apiUrl={apiUrl} dialog={dialog} />}
          {mode === 'info' && ['media', 'files', 'links'].includes(tab) && <Shared apiUrl={apiUrl} request={request} dialog={dialog} kind={tab} revision={revision} />}
          {mode === 'info' && tab === 'notes' && <Notes request={request} dialog={dialog} />}
          {mode === 'info' && tab === 'tags' && <Tags request={request} dialog={dialog} tags={tags} onTagsChanged={onTagsChanged} onDialogChanged={onDialogChanged} />}
          {mode === 'ai' && aiOff && <AIOff onSettings={onSettings} />}
          {mode === 'ai' && !aiOff && tab === 'reply' && <ReplyTab request={request} dialog={dialog} onInsert={value => setText(text.trim() ? `${text}\n${value}` : value)} />}
          {mode === 'ai' && !aiOff && tab === 'editor' && <EditorTab request={request} text={text} onReplace={setText} />}
          {mode === 'ai' && !aiOff && tab === 'translate' && <TranslateTab request={request} info={info} text={text} seed={translateSeed} onReplace={setText} />}
          {mode === 'ai' && !aiOff && tab === 'analysis' && <AnalysisTab request={request} dialog={dialog} />}
        </div>}
    </div>
  </aside>
}
