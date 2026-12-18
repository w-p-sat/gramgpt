import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { Archive, ArchiveRestore, Bell, BellOff, FileText, Mail, MailOpen, MessageCircle, Paperclip, Pin, PinOff, Plus, SearchX, Star, Tag } from 'lucide-react'
import { Avatar, EmptyState, MenuItem, PointMenu, Skeleton } from './MessengerUi'
import { listTime, tabs, tagColors } from './messengerData'

const OVERSCAN = 6

/** Віртуалізований список: у DOM лише видимі рядки, тож тисячі діалогів не гальмують інтерфейс. */
function useWindow(count, rowHeight) {
  const ref = useRef(null)
  const [view, setView] = useState({ top: 0, height: 600 })
  useEffect(() => {
    const node = ref.current
    if (!node) return undefined
    const update = () => setView({ top: node.scrollTop, height: node.clientHeight })
    update()
    node.addEventListener('scroll', update, { passive: true })
    const observer = new ResizeObserver(update)
    observer.observe(node)
    return () => { node.removeEventListener('scroll', update); observer.disconnect() }
  }, [])
  const first = Math.max(0, Math.floor(view.top / rowHeight) - OVERSCAN)
  const last = Math.min(count, Math.ceil((view.top + view.height) / rowHeight) + OVERSCAN)
  return { ref, first, last }
}

function DialogRow({ apiUrl, row, top, active, onOpen, onMenu, tagsById, showAvatar }) {
  const tags = row.tags.map(id => tagsById[id]).filter(Boolean)
  return <button type="button" className="msg-dialog" style={{ top }} aria-current={active || undefined} data-dialog={row.id}
    onClick={() => onOpen(row)} onContextMenu={event => { event.preventDefault(); onMenu(row, event.clientX, event.clientY) }}
    title={`${row.title} — ${row.account}`}>
    {showAvatar && <Avatar apiUrl={apiUrl} src={row.avatar} name={row.title} id={row.peer_id} status={row.peer_status === 'online' ? 'ok' : undefined} />}
    <span style={{ minWidth: 0, display: 'grid', gap: 2 }}>
      <span className="msg-dialog-line">
        <span className="msg-dialog-title">{row.title}</span>
        {row.pinned && <Pin size={12} className="msg-flag" aria-label="Закріплено" />}
        {row.muted && <BellOff size={12} className="msg-flag" aria-label="Сповіщення вимкнено" />}
        {row.important && <Star size={12} className="msg-flag" data-tone="warn" aria-label="Важливий" />}
        <span className="msg-dialog-time">{listTime(row.last_at)}</span>
      </span>
      <span className="msg-dialog-line">
        <span className="msg-dialog-preview">
          {row.has_draft ? <><b>Чернетка: </b>{row.preview}</> : <>{row.last_out ? 'Ви: ' : ''}{row.preview || 'Немає повідомлень'}</>}
        </span>
        {row.attachment && <Paperclip size={12} className="msg-flag" aria-label="Вкладення" />}
        {(row.unread > 0 || row.unread_mark) && <span className="msg-count" data-muted={row.muted || undefined} aria-label="Непрочитані">{row.unread || '•'}</span>}
      </span>
      <span className="msg-dialog-meta">
        <span>{row.account}</span>
        {row.reply_state && <span className="msg-reply-state" data-state={row.reply_state}>{row.reply_state === 'unanswered' ? 'Без відповіді' : 'Відповідь надіслано'}</span>}
        {tags.slice(0, 2).map(tag => <span key={tag.id} className="msg-chip" style={{ '--chip': tag.color, cursor: 'default' }}>{tag.name}</span>)}
        {tags.length > 2 && <span>+{tags.length - 2}</span>}
      </span>
    </span>
  </button>
}

export default function MessengerDialogs({ apiUrl, request, data, loading, tab, setTab, search, setSearch, tagFilter, setTagFilter,
  tags, onTagsChanged, activeId, onOpen, onAction, counts, rowHeight, showAvatar, accountName }) {
  const rows = useMemo(() => data?.rows ?? [], [data])
  const { ref, first, last } = useWindow(rows.length, rowHeight)
  const [menu, setMenu] = useState(null)
  const [tagMenu, setTagMenu] = useState(null)
  const [newTag, setNewTag] = useState('')
  const tagsById = useMemo(() => Object.fromEntries((tags ?? []).map(tag => [tag.id, tag])), [tags])
  const closeMenu = useCallback(() => setMenu(null), [])
  const closeTagMenu = useCallback(() => { setTagMenu(null); setNewTag('') }, [])

  const toggleTag = async (row, tagId) => {
    const next = row.tags.includes(tagId) ? row.tags.filter(id => id !== tagId) : [...row.tags, tagId]
    await onAction(row, { tags: next })
  }
  const createTag = async row => {
    const name = newTag.trim()
    if (!name) return
    const color = tagColors[(tags?.length ?? 0) % tagColors.length]
    const tag = await request('tags', 'POST', { name, color })
    await onTagsChanged()
    await onAction(row, { tags: [...row.tags, tag.id] })
    closeTagMenu()
  }

  const empty = search.trim()
    ? <EmptyState icon={SearchX} title="Нічого не знайдено">Немає діалогів за запитом «{search.trim()}».</EmptyState>
    : tab === 'archive' ? <EmptyState icon={Archive} title="Архів порожній" />
      : tab === 'drafts' ? <EmptyState icon={FileText} title="Чернеток немає">Чернетки зберігаються автоматично для кожного діалогу.</EmptyState>
        : tab === 'important' ? <EmptyState icon={Star} title="Важливих діалогів немає">Позначте діалог через меню правої кнопки миші.</EmptyState>
          : tab !== 'all' ? <EmptyState icon={MessageCircle} title="Тут порожньо" />
            : <EmptyState icon={MessageCircle} title="Немає діалогів">{accountName ? `У акаунта «${accountName}» ще немає синхронізованих особистих діалогів.` : 'Особисті діалоги підключених акаунтів завантажуються автоматично. Щоб оновити негайно, натисніть «Оновити».'}</EmptyState>

  return <section className="msg-panel msg-dialogs-panel" aria-label="Діалоги">
    <div className="msg-panel-head" style={{ borderBottom: 0, paddingBottom: 4 }}>
      <input className="msg-search" type="search" aria-label="Пошук діалогів" placeholder="Пошук за ім'ям, @username, текстом" value={search}
        onChange={event => setSearch(event.target.value)} />
    </div>
    <div className="msg-tabs" role="tablist" aria-label="Фільтр діалогів">
      {tabs.map(([key, label]) => <button key={key} type="button" role="tab" className="msg-tab" aria-selected={tab === key} onClick={() => setTab(key)}>
        {label}{counts?.[key] > 0 && <span className="msg-count" data-muted={key !== 'unread' || undefined}>{counts[key]}</span>}
      </button>)}
    </div>
    {tags?.length > 0 && <div className="msg-tagbar" aria-label="Фільтр за тегом">
      {tags.map(tag => <button key={tag.id} type="button" className="msg-chip" style={{ '--chip': tag.color }} aria-pressed={tagFilter === tag.id}
        onClick={() => setTagFilter(tagFilter === tag.id ? null : tag.id)}><Tag size={11} />{tag.name}</button>)}
    </div>}
    <div ref={ref} className="msg-scroll" aria-busy={loading || undefined}>
      {data === null ? <div style={{ padding: 8 }}><Skeleton rows={8} height={rowHeight - 10} /></div>
        : rows.length === 0 ? empty
          : <div className="msg-dialogs" style={{ height: rows.length * rowHeight }} role="list" aria-label="Список діалогів" data-total={data.total}>
            {rows.slice(first, last).map((row, offset) => <DialogRow key={row.id} apiUrl={apiUrl} row={row} top={(first + offset) * rowHeight}
              active={row.id === activeId} onOpen={onOpen} tagsById={tagsById} showAvatar={showAvatar}
              onMenu={(dialog, x, y) => setMenu({ dialog, x, y })} />)}
          </div>}
    </div>
    {menu && <PointMenu x={menu.x} y={menu.y} onClose={closeMenu} label="Дії з діалогом">
      <MenuItem icon={MailOpen} disabled={!menu.dialog.unread && !menu.dialog.unread_mark} onClick={() => onAction(menu.dialog, 'read')}>Позначити прочитаним</MenuItem>
      <MenuItem icon={Mail} disabled={menu.dialog.unread > 0 || menu.dialog.unread_mark} onClick={() => onAction(menu.dialog, 'unread')}>Позначити непрочитаним</MenuItem>
      <MenuItem icon={menu.dialog.pinned ? PinOff : Pin} onClick={() => onAction(menu.dialog, menu.dialog.pinned ? 'unpin' : 'pin')}>{menu.dialog.pinned ? 'Відкріпити' : 'Закріпити'}</MenuItem>
      <MenuItem icon={Star} onClick={() => onAction(menu.dialog, menu.dialog.important ? 'unimportant' : 'important')}>{menu.dialog.important ? 'Прибрати з важливих' : 'Додати до важливих'}</MenuItem>
      <MenuItem icon={menu.dialog.archived ? ArchiveRestore : Archive} onClick={() => onAction(menu.dialog, menu.dialog.archived ? 'unarchive' : 'archive')}>{menu.dialog.archived ? 'Повернути з архіву' : 'Архівувати'}</MenuItem>
      <MenuItem icon={menu.dialog.muted ? Bell : BellOff} onClick={() => onAction(menu.dialog, menu.dialog.muted ? 'unmute' : 'mute')}>{menu.dialog.muted ? 'Увімкнути сповіщення' : 'Вимкнути сповіщення'}</MenuItem>
      <div className="msg-menu-sep" />
      <MenuItem icon={Tag} onClick={() => setTagMenu({ dialog: menu.dialog, x: menu.x + 16, y: menu.y + 16 })}>Додати тег…</MenuItem>
    </PointMenu>}
    {tagMenu && <PointMenu x={tagMenu.x} y={tagMenu.y} onClose={closeTagMenu} label="Теги діалогу">
      <div className="msg-menu-title">Теги: {tagMenu.dialog.title}</div>
      {(tags ?? []).map(tag => {
        const current = rows.find(row => row.id === tagMenu.dialog.id) ?? tagMenu.dialog
        const on = current.tags.includes(tag.id)
        return <MenuItem key={tag.id} keep onClick={() => toggleTag(current, tag.id)}>
          <span className="msg-state-dot" style={{ background: tag.color }} />{tag.name}{on && <span style={{ marginLeft: 'auto', color: 'var(--ops-accent)' }}>✓</span>}
        </MenuItem>
      })}
      <div className="msg-menu-sep" />
      <form style={{ display: 'flex', gap: 4, padding: 4 }} onSubmit={event => { event.preventDefault(); createTag(rows.find(row => row.id === tagMenu.dialog.id) ?? tagMenu.dialog) }}>
        <input className="msg-search" style={{ paddingLeft: 10 }} aria-label="Назва нового тегу" placeholder="Новий тег" value={newTag} maxLength={60} onChange={event => setNewTag(event.target.value)} />
        <button type="submit" className="msg-icon" aria-label="Створити тег" disabled={!newTag.trim()}><Plus size={15} /></button>
      </form>
    </PointMenu>}
  </section>
}
