import { Fragment, useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react'
import {
  Archive, ArchiveRestore, ArrowDown, Bell, BellOff, Check, CheckCheck, Clock, Copy, CornerUpLeft, Download, EllipsisVertical,
  FileText, Info, Languages, LoaderCircle, Mail, MailOpen, MessageCircle, Music, Pin, PinOff, RefreshCw, Search, Sparkles, Star,
  TriangleAlert, X,
} from 'lucide-react'
import { Avatar, Banner, EmptyState, MediaViewer, MenuItem, PointMenu, Skeleton } from './MessengerUi'
import MessengerComposer from './MessengerComposer'
import { dayKey, dayLabel, durationText, mediaLabels, peerStatusText, sizeText, timeText } from './messengerData'

const PAGE = 50
const URL_PATTERN = /(https?:\/\/[^\s<]+[^\s<.,:;"')\]!?])/g

function Linkified({ text }) {
  const parts = text.split(URL_PATTERN)
  return parts.map((part, index) => index % 2
    ? <a key={index} href={part} target="_blank" rel="noreferrer noopener">{part}</a>
    : <Fragment key={index}>{part}</Fragment>)
}

function StatusIcon({ message }) {
  if (!message.out) return null
  if (message.status === 'pending') return <Clock size={12} data-status="pending" aria-label="Надсилається" />
  if (message.status === 'failed') return <TriangleAlert size={12} data-status="failed" aria-label="Не надіслано" />
  if (message.status === 'read') return <CheckCheck size={13} data-status="read" aria-label="Прочитано" />
  return <Check size={13} data-status="sent" aria-label="Надіслано" />
}

function MediaBlock({ apiUrl, message, onView }) {
  const media = message.media || {}
  const kind = message.media_kind
  if (!kind || kind === 'service') return null
  if (message.status !== 'sent' && message.status !== 'read' && media.upload) {
    return <div className="msg-file"><span className="msg-file-icon"><FileText size={18} /></span>
      <span style={{ minWidth: 0 }}><div className="msg-file-name">{media.name}</div><div className="msg-file-sub">{sizeText(media.size)} · {mediaLabels[kind]}</div></span></div>
  }
  if (kind === 'photo' && message.thumb) {
    return <img className="msg-media-img" src={`${apiUrl}${message.thumb}`} alt="Фото" loading="lazy" decoding="async"
      style={media.width ? { aspectRatio: `${media.width} / ${media.height}` } : undefined} onClick={() => onView(message)} />
  }
  if ((kind === 'video' || kind === 'round') && message.thumb) {
    return <button type="button" className="msg-media-video" aria-label="Переглянути відео" onClick={() => onView(message)}>
      <img className="msg-media-img" src={`${apiUrl}${message.thumb}`} alt="Відео" loading="lazy" style={kind === 'round' ? { borderRadius: '50%', width: 200, height: 200 } : undefined} />
      {media.duration ? <span className="msg-chat-account" style={{ position: 'absolute', left: 6, bottom: 6, background: '#000a' }}>{durationText(media.duration)}</span> : null}
    </button>
  }
  if (kind === 'sticker') {
    return message.thumb && !media.animated
      ? <img className="msg-media-img msg-sticker" src={`${apiUrl}${message.thumb}`} alt={media.emoji || 'Стікер'} loading="lazy" />
      : <span style={{ fontSize: 56 }} role="img" aria-label="Стікер">{media.emoji || '🖼️'}</span>
  }
  if (kind === 'voice' || kind === 'audio') {
    return <div style={{ display: 'grid', gap: 4 }}>
      {kind === 'audio' && <div className="msg-file-sub"><Music size={12} /> {media.performer ? `${media.performer} — ` : ''}{media.title || media.name || 'Аудіо'}</div>}
      <audio className="msg-audio" controls preload="none" src={`${apiUrl}${message.url}`} aria-label={kind === 'voice' ? 'Голосове повідомлення' : 'Аудіофайл'} />
      <span className="msg-file-sub">{durationText(media.duration)}{media.size ? ` · ${sizeText(media.size)}` : ''}</span>
    </div>
  }
  if (kind === 'link') {
    return <a className="msg-link-card" href={media.url} target="_blank" rel="noreferrer noopener">
      {media.site && <small>{media.site}</small>}<strong>{media.title || media.url}</strong>
      {media.description && <span className="msg-file-sub">{media.description}</span>}
    </a>
  }
  return <div className="msg-file">
    <span className="msg-file-icon"><FileText size={18} /></span>
    <span style={{ minWidth: 0 }}>
      <div className="msg-file-name">{media.name || mediaLabels[kind] || 'Вкладення'}</div>
      <div className="msg-file-sub">{[sizeText(media.size), media.mime].filter(Boolean).join(' · ')}</div>
    </span>
    {message.url && <a className="msg-icon" href={`${apiUrl}${message.url}`} download={media.name || true} aria-label="Зберегти файл" title="Зберегти"><Download size={15} /></a>}
  </div>
}

function Bubble({ apiUrl, message, dialog, onView, onMenu, onRetry, onDiscard, onQuote, highlighted }) {
  if (message.media_kind === 'service') {
    return <div className="msg-service" data-message={message.id}><span>{message.text} · {timeText(message.date)}</span></div>
  }
  return <div className="msg-row" data-out={message.out} data-message={message.id} data-highlight={highlighted || undefined}
    onContextMenu={event => { event.preventDefault(); onMenu(message, event.clientX, event.clientY) }}>
    <div className="msg-bubble" data-state={message.status}>
      {message.forward_from && <div className="msg-forward">↪ Переслано від {message.forward_from}</div>}
      {message.reply_to && <div className="msg-quote" role="button" tabIndex={0} onClick={() => onQuote(message.reply_to.telegram_id)}>
        <strong>{message.reply_to.out === null ? 'Відповідь' : message.reply_to.out ? 'Ви' : dialog.title}</strong>
        {message.reply_to.text || (message.reply_to.media_kind ? mediaLabels[message.reply_to.media_kind] : 'Повідомлення недоступне')}
      </div>}
      <MediaBlock apiUrl={apiUrl} message={message} onView={onView} />
      {message.text && <div className="msg-text"><Linkified text={message.text} /></div>}
      {message.reactions?.length > 0 && <div className="msg-reactions">{message.reactions.map((reaction, index) =>
        <span key={index} className="msg-reaction" data-chosen={reaction.chosen || undefined}>{reaction.emoji} {reaction.count}</span>)}</div>}
      <div className="msg-foot">{message.edit_date && <span>змінено</span>}<span>{timeText(message.date)}</span><StatusIcon message={message} /></div>
      {message.status === 'failed' && <div className="msg-failed" role="alert">
        <span>{message.error_text || 'Не надіслано.'}</span>
        <button type="button" onClick={() => onRetry(message)}>Повторити</button>
        <button type="button" onClick={() => onDiscard(message)}>Видалити</button>
      </div>}
    </div>
  </div>
}

function mergeRows(previous, incoming) {
  const map = new Map(previous.map(row => [row.id, row]))
  for (const row of incoming) map.set(row.id, row)
  return [...map.values()].sort((a, b) => a.sort_key - b.sort_key)
}

export default function MessengerChat({ apiUrl, request, dialog, revision, settings, locked, text, setText, onAction, onToggleSide, side,
  onOpenTemplates, onError, onDialogChanged, onTranslateText, templates, info, onRead }) {
  const [rows, setRows] = useState(null)
  const [hasMore, setHasMore] = useState(false)
  const [complete, setComplete] = useState(false)
  const [loadingOlder, setLoadingOlder] = useState(false)
  const [error, setError] = useState('')
  const [atBottom, setAtBottom] = useState(true)
  const [unseen, setUnseen] = useState(0)
  const [viewer, setViewer] = useState(null)
  const [menu, setMenu] = useState(null)
  const [headMenu, setHeadMenu] = useState(null)
  const [replyTo, setReplyTo] = useState(null)
  const [searchOpen, setSearchOpen] = useState(false)
  const [query, setQuery] = useState('')
  const [results, setResults] = useState(null)
  const [highlight, setHighlight] = useState(null)
  const [drop, setDrop] = useState(false)
  const [dropped, setDropped] = useState(null)
  const scroller = useRef(null)
  const anchor = useRef(null)
  const stick = useRef(true)
  const dialogId = dialog?.id
  // Прочитання як у Telegram Desktop: показане користувачу вхідне позначається прочитаним у Telegram автоматично.
  const readState = useRef({ upTo: 0, mark: Boolean(dialog?.unread_mark), busy: false, retryAt: 0, delay: 0 })
  const [readError, setReadError] = useState('')
  const [readTick, setReadTick] = useState(0)
  const [inView, setInView] = useState(true)
  const [visible, setVisible] = useState(() => typeof document === 'undefined' || document.visibilityState === 'visible')

  const load = useCallback(async (params = {}) => {
    const search = new URLSearchParams({ limit: String(PAGE), ...params })
    return request(`dialogs/${dialogId}/messages?${search}`)
  }, [request, dialogId])

  // Відкриття діалогу: локальна історія одразу, а нові повідомлення й перша сторінка — з Telegram за потреби.
  useEffect(() => {
    if (!dialogId) return undefined
    const run = { live: true }
    setRows(null); setError(''); setReplyTo(null); setSearchOpen(false); setQuery(''); setResults(null); setHighlight(null)
    setUnseen(0); stick.current = true
    ;(async () => {
      try {
        let page = await load()
        if (!run.live) return
        setRows(page.rows); setHasMore(page.has_more); setComplete(page.history_complete)
        const newest = Math.max(0, ...page.rows.map(row => row.telegram_id || 0))
        const needsFirst = page.rows.length < PAGE && !page.history_complete
        if (!locked && (newest < (dialog.last_message_id || 0) || needsFirst)) {
          try {
            if (newest < (dialog.last_message_id || 0)) await request(`dialogs/${dialogId}/refresh`, 'POST')
            if (needsFirst && !page.rows.length) await request(`dialogs/${dialogId}/older`, 'POST')
          } catch (failure) { if (run.live) setError(failure.message) }
          page = await load()
          if (!run.live) return
          setRows(page.rows); setHasMore(page.has_more); setComplete(page.history_complete)
        }
      } catch (failure) { if (run.live) { setRows([]); setError(failure.message) } }
    })()
    return () => { run.live = false }
    // Лише при зміні діалогу; подальші оновлення — через revision.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [dialogId])

  // Нові дані з сервера (revision): оновлюється найновіша сторінка, завантажена раніше історія зберігається.
  useEffect(() => {
    if (!dialogId || rows === null) return undefined
    const run = { live: true }
    load().then(page => {
      if (!run.live) return
      setRows(previous => {
        const merged = mergeRows(previous ?? [], page.rows)
        const fresh = merged.length - (previous?.length ?? 0)
        if (fresh > 0 && !stick.current) setUnseen(count => count + page.rows.filter(row => !row.out && !(previous ?? []).some(old => old.id === row.id)).length)
        return merged
      })
      setComplete(page.history_complete)
    }, () => {})
    return () => { run.live = false }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [revision])

  // Прокручування: униз при відкритті й нових повідомленнях (якщо користувач унизу); вгору — збереження позиції.
  useLayoutEffect(() => {
    const node = scroller.current
    if (!node || rows === null) return
    if (anchor.current !== null) {
      node.scrollTop = node.scrollHeight - anchor.current
      anchor.current = null
    } else if (stick.current) {
      node.scrollTop = node.scrollHeight
    }
  }, [rows])

  // Фото й прев'ю довантажуються після розмітки й збільшують висоту: якщо користувач унизу, він там і лишається.
  useEffect(() => {
    const node = scroller.current
    if (!node) return undefined
    const keep = () => { if (stick.current) node.scrollTop = node.scrollHeight }
    node.addEventListener('load', keep, true)
    return () => node.removeEventListener('load', keep, true)
  }, [dialogId])

  const loadOlder = useCallback(async () => {
    if (loadingOlder || rows === null || !rows.length) return
    if (!hasMore && complete) return
    setLoadingOlder(true)
    const node = scroller.current
    try {
      if (!hasMore && !complete) {
        if (locked) return
        await request(`dialogs/${dialogId}/older`, 'POST')
      }
      const oldest = rows[0]?.sort_key
      const page = await load({ before: String(oldest) })
      anchor.current = node ? node.scrollHeight - node.scrollTop : null
      setRows(previous => mergeRows(previous, page.rows))
      setHasMore(page.has_more)
      setComplete(page.history_complete)
    } catch (failure) {
      setError(failure.message)
    } finally {
      setLoadingOlder(false)
    }
  }, [loadingOlder, rows, hasMore, complete, locked, request, dialogId, load])

  const onScroll = () => {
    const node = scroller.current
    if (!node) return
    const distance = node.scrollHeight - node.scrollTop - node.clientHeight
    stick.current = distance < 80
    setInView(distance < 80)
    setAtBottom(distance < 300)
    if (distance < 80) setUnseen(0)
    if (node.scrollTop < 120) loadOlder()
  }

  const toBottom = () => {
    const node = scroller.current
    if (node) node.scrollTo({ top: node.scrollHeight, behavior: 'smooth' })
    stick.current = true
    setInView(true)
    setUnseen(0)
  }

  useEffect(() => {
    const update = () => setVisible(document.visibilityState === 'visible')
    document.addEventListener('visibilitychange', update)
    return () => document.removeEventListener('visibilitychange', update)
  }, [])

  // Найновіше повідомлення, яке користувач бачить: усе до нього позначається прочитаним (readHistory у Telegram).
  const newest = useMemo(() => Math.max(0, ...(rows ?? []).map(row => row.telegram_id || 0)), [rows])
  useEffect(() => {
    const state = readState.current
    if (!dialog || rows === null || locked || !onRead || !newest || state.busy) return undefined
    const markPending = state.mark && dialog.unread_mark
    if (!(dialog.unread > 0 || markPending) || !visible || !inView) return undefined
    if (state.upTo >= newest && !markPending) return undefined // показане вже позначено; решту ще не завантажено
    const wait = state.retryAt - Date.now()
    if (wait > 0) {
      const timer = setTimeout(() => setReadTick(value => value + 1), wait)
      return () => clearTimeout(timer)
    }
    state.busy = true
    onRead(dialog, newest).then(() => {
      Object.assign(state, { upTo: Math.max(state.upTo, newest), mark: false, retryAt: 0, delay: 0 })
      setReadError('')
    }, failure => {
      // Помилку Telegram не приховуємо: стан лишається непрочитаним, спроба повторюється з паузою.
      state.delay = Math.min(120000, state.delay ? state.delay * 2 : 5000)
      state.retryAt = Date.now() + state.delay
      setReadError(`Не вдалося позначити прочитаним у Telegram: ${failure.message} Повторна спроба через ${Math.round(state.delay / 1000)} с.`)
    }).finally(() => { state.busy = false; setReadTick(value => value + 1) })
    return undefined
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [dialog?.unread, dialog?.unread_mark, newest, visible, inView, locked, readTick, rows === null])

  const visual = useMemo(() => (rows ?? []).filter(row => ['photo', 'video', 'round'].includes(row.media_kind) && row.url), [rows])
  const view = message => setViewer(Math.max(0, visual.findIndex(row => row.id === message.id)))

  const scrollToMessage = useCallback(async (finder, sortKey) => {
    let target = (rows ?? []).find(finder)
    if (!target && sortKey !== undefined) {
      const page = await load({ after: String(sortKey) })
      setRows(page.rows); setHasMore(page.has_more)
      target = page.rows.find(finder)
    }
    if (!target) { onError('Повідомлення ще не завантажено з Telegram. Прокрутіть історію вгору.'); return }
    setHighlight(target.id)
    stick.current = false
    requestAnimationFrame(() => {
      scroller.current?.querySelector(`[data-message="${target.id}"]`)?.scrollIntoView({ block: 'center', behavior: 'smooth' })
    })
    setTimeout(() => setHighlight(current => current === target.id ? null : current), 2500)
  }, [rows, load, onError])

  const runSearch = async event => {
    event?.preventDefault()
    if (!query.trim()) { setResults(null); return }
    try { setResults((await request(`dialogs/${dialogId}/messages?${new URLSearchParams({ search: query.trim() })}`)).rows) }
    catch (failure) { onError(failure.message) }
  }

  // Тимчасове «надсилається» замінюється відповіддю сервера (надіслано або помилка), а не вважається успіхом.
  const sent = (message, replaces) => {
    stick.current = true
    setRows(previous => mergeRows((previous ?? []).filter(row => row.id !== replaces), [message]))
  }
  const retry = async message => {
    try { sent(await request(`messages/${message.id}/retry`, 'POST')) }
    catch (failure) {
      if (failure.detail?.message) sent(failure.detail.message)
      onError(failure.message)
    }
  }
  const discard = async message => {
    try { await request(`messages/${message.id}`, 'DELETE'); setRows(previous => previous.filter(row => row.id !== message.id)) }
    catch (failure) { onError(failure.message) }
  }
  const copy = async message => {
    try { await navigator.clipboard.writeText(message.text || '') } catch { onError('Не вдалося скопіювати текст.') }
  }

  const closeMenu = useCallback(() => setMenu(null), [])
  const closeHeadMenu = useCallback(() => setHeadMenu(null), [])

  if (!dialog) {
    return <section className="msg-panel msg-chat" aria-label="Переписка">
      <EmptyState icon={MessageCircle} title="Діалог не вибрано">Виберіть діалог ліворуч, щоб відкрити переписку. Повідомлення надсилаються від імені акаунта, якому належить діалог.</EmptyState>
    </section>
  }

  const online = dialog.peer_status === 'online'
  let lastDay = null
  return <section className="msg-panel msg-chat" aria-label="Переписка"
    onDragEnter={event => { if (event.dataTransfer?.types?.includes('Files') && !locked) { event.preventDefault(); setDrop(true) } }}>
    <header className="msg-chat-head">
      <Avatar apiUrl={apiUrl} src={dialog.avatar} name={dialog.title} id={dialog.peer_id} status={online ? 'ok' : undefined} />
      <button type="button" className="msg-chat-title" onClick={() => onToggleSide('info')} aria-label="Відкрити інформацію про співрозмовника">
        <strong>{dialog.title}</strong>
        <span data-online={online}>{dialog.username ? `@${dialog.username} · ` : ''}{dialog.is_bot ? 'бот' : peerStatusText(dialog.peer_status)}</span>
      </button>
      <span className="msg-chat-account" title="Повідомлення надсилаються від імені цього акаунта">через <strong>{dialog.account}</strong></span>
      <button type="button" className="msg-icon" aria-label="Пошук у діалозі" title="Пошук у діалозі" aria-pressed={searchOpen} onClick={() => setSearchOpen(value => !value)}><Search size={16} /></button>
      <button type="button" className="msg-icon" aria-label="Інформація" title="Інформація" aria-pressed={side === 'info'} onClick={() => onToggleSide('info')}><Info size={16} /></button>
      <button type="button" className="msg-icon" aria-label="AI-помічник" title="AI-помічник" aria-pressed={side === 'ai'} onClick={() => onToggleSide('ai')}><Sparkles size={16} /></button>
      <button type="button" className="msg-icon" aria-label="Додаткові дії" title="Додаткові дії" onClick={event => { const rect = event.currentTarget.getBoundingClientRect(); setHeadMenu({ x: rect.right - 220, y: rect.bottom + 6 }) }}><EllipsisVertical size={16} /></button>
    </header>
    {searchOpen && <form className="msg-chatsearch" onSubmit={runSearch} role="search">
      <input className="msg-search" type="search" autoFocus aria-label="Пошук у діалозі" placeholder="Пошук у завантаженій історії" value={query}
        onChange={event => { setQuery(event.target.value); if (!event.target.value) setResults(null) }} />
      <button type="submit" className="ops-btn ops-btn-small">Знайти</button>
      <button type="button" className="msg-icon msg-icon-plain" aria-label="Закрити пошук" onClick={() => { setSearchOpen(false); setResults(null); setQuery('') }}><X size={15} /></button>
    </form>}
    {results && <div className="msg-list" style={{ padding: '6px 12px', maxHeight: 180, overflow: 'auto', borderBottom: '1px solid var(--ops-border)' }} aria-label="Результати пошуку в діалозі">
      {results.length ? results.slice().reverse().map(row => <button key={row.id} type="button" className="msg-list-item" style={{ textAlign: 'left', cursor: 'pointer' }}
        onClick={() => scrollToMessage(item => item.id === row.id, row.sort_key)}>
        <small>{dayLabel(row.date)} · {timeText(row.date)} · {row.out ? 'Ви' : dialog.title}</small><span>{row.text.slice(0, 140)}</span>
      </button>) : <span className="msg-file-sub">Нічого не знайдено в завантаженій історії.</span>}
    </div>}
    {readError && <div style={{ padding: '6px 12px 0' }}><Banner tone="warn">{readError}</Banner></div>}
    {error && <div style={{ padding: '6px 12px 0' }}><Banner tone="danger" action={<button type="button" className="ops-btn ops-btn-small" onClick={() => setError('')}>Закрити</button>}>{error}</Banner></div>}
    <div ref={scroller} className="msg-history" onScroll={onScroll} data-drop={drop || undefined} aria-label="Історія переписки" aria-busy={rows === null || undefined}
      onDragOver={event => { if (drop) event.preventDefault() }} onDragLeave={event => { if (event.currentTarget === event.target) setDrop(false) }}
      onDrop={event => { event.preventDefault(); setDrop(false); if (event.dataTransfer.files?.length) setDropped({ files: [...event.dataTransfer.files], key: Date.now() }) }}>
      {rows === null ? <Skeleton rows={7} height={46} />
        : <>
          {loadingOlder && <div className="msg-loading-older" role="status"><LoaderCircle size={14} className="spin" /> Завантаження попередньої історії…</div>}
          {!loadingOlder && complete && !hasMore && rows.length > 0 && <div className="msg-service"><span>Початок переписки</span></div>}
          {!loadingOlder && (!complete || hasMore) && rows.length > 0 && <div className="msg-loading-older">
            <button type="button" className="ops-btn ops-btn-small ops-btn-ghost" onClick={loadOlder}>Завантажити попередні повідомлення</button></div>}
          {rows.length === 0 && <EmptyState icon={MessageCircle} title="Повідомлень ще немає">Напишіть перше повідомлення.</EmptyState>}
          {rows.map(message => {
            const key = dayKey(message.date)
            const separator = key !== lastDay
            lastDay = key
            return <Fragment key={message.id}>
              {separator && <div className="msg-day"><span>{dayLabel(message.date)}</span></div>}
              <Bubble apiUrl={apiUrl} message={message} dialog={dialog} onView={view} highlighted={highlight === message.id}
                onMenu={(item, x, y) => setMenu({ message: item, x, y })} onRetry={retry} onDiscard={discard}
                onQuote={telegramId => scrollToMessage(item => item.telegram_id === telegramId)} />
            </Fragment>
          })}
        </>}
    </div>
    {!atBottom && <button type="button" className="msg-icon msg-jump" aria-label="До останнього повідомлення" title="До останнього повідомлення" onClick={toBottom}>
      <ArrowDown size={17} />{unseen > 0 && <span className="msg-count">{unseen}</span>}</button>}
    <MessengerComposer apiUrl={apiUrl} request={request} dialog={dialog} settings={settings} locked={locked} text={text} setText={setText}
      replyTo={replyTo} clearReply={() => setReplyTo(null)} onSent={sent} onError={onError} onOpenTemplates={onOpenTemplates}
      onOpenAI={() => onToggleSide('ai', true)} dropped={dropped} templates={templates} info={info} onDialogChanged={onDialogChanged} />
    {viewer !== null && <MediaViewer apiUrl={apiUrl} items={visual} index={viewer} onIndex={setViewer} onClose={() => setViewer(null)} />}
    {menu && <PointMenu x={menu.x} y={menu.y} onClose={closeMenu} label="Дії з повідомленням">
      <MenuItem icon={CornerUpLeft} disabled={!menu.message.telegram_id || locked} onClick={() => setReplyTo(menu.message)}>Відповісти</MenuItem>
      <MenuItem icon={Copy} disabled={!menu.message.text} onClick={() => copy(menu.message)}>Копіювати текст</MenuItem>
      <MenuItem icon={Languages} disabled={!menu.message.text} onClick={() => onTranslateText(menu.message.text)}>Перекласти</MenuItem>
      {menu.message.url && <MenuItem icon={Download} onClick={() => { const link = document.createElement('a'); link.href = `${apiUrl}${menu.message.url}`; link.download = menu.message.media?.name || ''; link.click() }}>Зберегти вкладення</MenuItem>}
    </PointMenu>}
    {headMenu && <PointMenu x={headMenu.x} y={headMenu.y} onClose={closeHeadMenu} label="Додаткові дії з діалогом">
      <MenuItem icon={MailOpen} disabled={locked || (!dialog.unread && !dialog.unread_mark)} onClick={() => onAction(dialog, 'read')}>Позначити прочитаним</MenuItem>
      <MenuItem icon={Mail} disabled={locked || dialog.unread > 0 || dialog.unread_mark} onClick={() => onAction(dialog, 'unread')}>Позначити непрочитаним</MenuItem>
      <MenuItem icon={dialog.pinned ? PinOff : Pin} disabled={locked} onClick={() => onAction(dialog, dialog.pinned ? 'unpin' : 'pin')}>{dialog.pinned ? 'Відкріпити' : 'Закріпити'}</MenuItem>
      <MenuItem icon={Star} disabled={locked} onClick={() => onAction(dialog, dialog.important ? 'unimportant' : 'important')}>{dialog.important ? 'Прибрати з важливих' : 'Додати до важливих'}</MenuItem>
      <MenuItem icon={dialog.archived ? ArchiveRestore : Archive} disabled={locked} onClick={() => onAction(dialog, dialog.archived ? 'unarchive' : 'archive')}>{dialog.archived ? 'Повернути з архіву' : 'Архівувати'}</MenuItem>
      <MenuItem icon={dialog.muted ? Bell : BellOff} disabled={locked} onClick={() => onAction(dialog, dialog.muted ? 'unmute' : 'mute')}>{dialog.muted ? 'Увімкнути сповіщення' : 'Вимкнути сповіщення'}</MenuItem>
      <div className="msg-menu-sep" />
      <MenuItem icon={RefreshCw} disabled={locked} onClick={async () => {
        try { await request(`dialogs/${dialogId}/refresh`, 'POST'); const page = await load(); setRows(previous => mergeRows(previous ?? [], page.rows)) }
        catch (failure) { onError(failure.message) }
      }}>Оновити історію з Telegram</MenuItem>
    </PointMenu>}
  </section>
}
