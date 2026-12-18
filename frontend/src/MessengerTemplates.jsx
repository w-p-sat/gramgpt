import { useEffect, useMemo, useState } from 'react'
import { Copy, FolderPlus, Pencil, Plus, Star, Trash2 } from 'lucide-react'
import { Banner, EmptyState, Modal } from './MessengerUi'
import { fillTemplate, templateContext } from './messengerData'

const EMPTY = { id: null, title: '', text: '', category_id: null, favorite: false }

export default function MessengerTemplates({ request, data, reload, dialog, onInsert, onClose }) {
  const [category, setCategory] = useState('all')
  const [search, setSearch] = useState('')
  const [selected, setSelected] = useState(null)
  const [form, setForm] = useState(EMPTY)
  const [newCategory, setNewCategory] = useState('')
  const [renaming, setRenaming] = useState(null)
  const [error, setError] = useState('')
  const [saved, setSaved] = useState('')
  const categories = useMemo(() => data?.categories ?? [], [data])
  const templates = useMemo(() => data?.templates ?? [], [data])
  const variables = data?.variables ?? {}

  const visible = useMemo(() => templates.filter(row => (category === 'all' || (category === 'favorite' ? row.favorite
    : category === 'none' ? row.category_id === null : row.category_id === category))
    && (!search.trim() || `${row.title} ${row.text}`.toLowerCase().includes(search.trim().toLowerCase()))), [templates, category, search])

  useEffect(() => {
    if (selected === null) return
    const row = templates.find(item => item.id === selected)
    if (row) setForm(row)
  }, [selected, templates])

  const run = async (action, message) => {
    try { setError(''); const result = await action(); await reload(); if (message) { setSaved(message); setTimeout(() => setSaved(''), 2500) } return result }
    catch (failure) { setError(failure.message); return null }
  }
  const save = async () => {
    const body = { title: form.title.trim(), text: form.text, favorite: form.favorite }
    const row = form.id
      ? await run(() => request(`templates/${form.id}`, 'PATCH', { ...body, category_id: form.category_id ?? undefined, clear_category: form.category_id === null }), 'Шаблон збережено')
      : await run(() => request('templates', 'POST', { ...body, category_id: form.category_id }), 'Шаблон створено')
    if (row) setSelected(row.id)
  }
  const duplicate = async () => { const row = await run(() => request(`templates/${form.id}/duplicate`, 'POST'), 'Створено копію'); if (row) setSelected(row.id) }
  const remove = async () => {
    if (!window.confirm(`Видалити шаблон «${form.title}»?`)) return
    await run(() => request(`templates/${form.id}`, 'DELETE'), 'Шаблон видалено')
    setSelected(null); setForm(EMPTY)
  }
  const toggleFavorite = row => run(() => request(`templates/${row.id}`, 'PATCH', { favorite: !row.favorite }))
  const addCategory = async () => {
    const row = await run(() => request('template-categories', 'POST', { name: newCategory.trim() }), 'Категорію створено')
    if (row) { setNewCategory(''); setCategory(row.id) }
  }
  const renameCategory = async () => {
    await run(() => request(`template-categories/${renaming.id}`, 'PATCH', { name: renaming.name.trim() }), 'Категорію перейменовано')
    setRenaming(null)
  }
  const removeCategory = async row => {
    if (!window.confirm(`Видалити категорію «${row.name}»? Шаблони залишаться без категорії.`)) return
    await run(() => request(`template-categories/${row.id}`, 'DELETE'), 'Категорію видалено')
    setCategory('all')
  }
  const insertVariable = key => setForm(current => ({ ...current, text: `${current.text}{{${key}}}` }))
  const preview = fillTemplate(form.text, templateContext(dialog ?? { title: 'Олена Коваль', first_name: 'Олена', username: 'olena', account: 'Ваш акаунт' }))

  return <Modal title="Шаблони повідомлень" onClose={onClose} label="Керування шаблонами"
    actions={saved && <span className="msg-file-sub" role="status" style={{ color: 'var(--ops-ok)' }}>{saved} ✓</span>}>
    {error && <div style={{ padding: '10px 16px 0' }}><Banner tone="danger">{error}</Banner></div>}
    <div className="msg-templates">
      <section aria-label="Категорії шаблонів">
        <strong className="msg-menu-title">Категорії</strong>
        <button type="button" className="msg-cat" aria-pressed={category === 'all'} onClick={() => setCategory('all')}>Усі шаблони <small style={{ marginLeft: 'auto' }}>{templates.length}</small></button>
        <button type="button" className="msg-cat" aria-pressed={category === 'favorite'} onClick={() => setCategory('favorite')}><Star size={13} /> Обрані</button>
        <button type="button" className="msg-cat" aria-pressed={category === 'none'} onClick={() => setCategory('none')}>Без категорії</button>
        {categories.map(row => renaming?.id === row.id
          ? <form key={row.id} style={{ display: 'flex', gap: 4 }} onSubmit={event => { event.preventDefault(); renameCategory() }}>
            <input type="text" aria-label="Нова назва категорії" value={renaming.name} maxLength={80} onChange={event => setRenaming({ ...renaming, name: event.target.value })} autoFocus />
            <button type="submit" className="ops-btn ops-btn-small" disabled={!renaming.name.trim()}>Зберегти</button>
          </form>
          : <div key={row.id} style={{ display: 'flex', alignItems: 'center' }}>
            <button type="button" className="msg-cat" aria-pressed={category === row.id} onClick={() => setCategory(row.id)}>{row.name}</button>
            <button type="button" className="msg-icon msg-icon-plain" aria-label={`Перейменувати категорію ${row.name}`} onClick={() => setRenaming({ id: row.id, name: row.name })}><Pencil size={13} /></button>
            <button type="button" className="msg-icon msg-icon-plain" aria-label={`Видалити категорію ${row.name}`} onClick={() => removeCategory(row)}><Trash2 size={13} /></button>
          </div>)}
        <form style={{ display: 'flex', gap: 4, marginTop: 6 }} onSubmit={event => { event.preventDefault(); addCategory() }}>
          <input type="text" aria-label="Назва нової категорії" placeholder="Нова категорія" value={newCategory} maxLength={80} onChange={event => setNewCategory(event.target.value)} />
          <button type="submit" className="msg-icon" aria-label="Створити категорію" disabled={!newCategory.trim()}><FolderPlus size={15} /></button>
        </form>
      </section>
      <section aria-label="Список шаблонів">
        <div style={{ display: 'flex', gap: 6 }}>
          <input className="msg-search" type="search" aria-label="Пошук шаблонів" placeholder="Пошук шаблонів" value={search} onChange={event => setSearch(event.target.value)} />
          <button type="button" className="msg-icon" aria-label="Новий шаблон" title="Новий шаблон"
            onClick={() => { setSelected(null); setForm({ ...EMPTY, category_id: typeof category === 'number' ? category : null }) }}><Plus size={15} /></button>
        </div>
        {visible.length ? visible.map(row => <div key={row.id} style={{ display: 'flex', alignItems: 'start', gap: 2 }}>
          <button type="button" className="msg-tpl" aria-pressed={selected === row.id} onClick={() => setSelected(row.id)}>
            <strong>{row.title}</strong><small>{row.text}</small>
          </button>
          <button type="button" className="msg-icon msg-icon-plain" aria-label={row.favorite ? `Прибрати ${row.title} з обраних` : `Додати ${row.title} до обраних`}
            aria-pressed={row.favorite} onClick={() => toggleFavorite(row)}><Star size={14} fill={row.favorite ? '#f8c35b' : 'none'} color={row.favorite ? '#f8c35b' : undefined} /></button>
        </div>) : <EmptyState title={templates.length ? 'Нічого не знайдено' : 'Шаблонів ще немає'}>{templates.length ? 'Змініть пошук або категорію.' : 'Створіть перший шаблон кнопкою «+».'}</EmptyState>}
      </section>
      <section aria-label="Редактор шаблону">
        <strong className="msg-menu-title">{form.id ? 'Редагування шаблону' : 'Новий шаблон'}</strong>
        <label className="msg-file-sub" htmlFor="msg-tpl-title">Назва</label>
        <input id="msg-tpl-title" type="text" value={form.title} maxLength={120} onChange={event => setForm({ ...form, title: event.target.value })} placeholder="Наприклад: Привітання" />
        <label className="msg-file-sub" htmlFor="msg-tpl-category">Категорія</label>
        <select id="msg-tpl-category" value={form.category_id ?? ''} onChange={event => setForm({ ...form, category_id: event.target.value ? Number(event.target.value) : null })}>
          <option value="">Без категорії</option>{categories.map(row => <option key={row.id} value={row.id}>{row.name}</option>)}
        </select>
        <label className="msg-file-sub" htmlFor="msg-tpl-text">Текст</label>
        <textarea id="msg-tpl-text" style={{ minHeight: 120 }} value={form.text} maxLength={4096} onChange={event => setForm({ ...form, text: event.target.value })} placeholder="Вітаю, {{first_name}}!" />
        <div className="msg-actions" aria-label="Змінні">{Object.entries(variables).map(([key, label]) =>
          <button key={key} type="button" className="msg-chip" title={label} onClick={() => insertVariable(key)}>{`{{${key}}}`}</button>)}</div>
        <label className="msg-file-sub" style={{ display: 'flex', gap: 6, alignItems: 'center' }}>
          <input type="checkbox" checked={form.favorite} onChange={event => setForm({ ...form, favorite: event.target.checked })} /> Обраний шаблон</label>
        <strong className="msg-menu-title">Попередній перегляд{dialog ? ` · ${dialog.title}` : ''}</strong>
        <div className="msg-preview-box" aria-label="Попередній перегляд шаблону">{preview || 'Текст шаблону з’явиться тут.'}</div>
        <div className="msg-actions">
          <button type="button" className="ops-btn ops-btn-primary ops-btn-small" disabled={!form.title.trim() || !form.text.trim()} onClick={save}>{form.id ? 'Зберегти шаблон' : 'Створити шаблон'}</button>
          {form.id && <button type="button" className="ops-btn ops-btn-small" onClick={duplicate}><Copy size={13} /> Дублювати</button>}
          {form.id && <button type="button" className="ops-btn ops-btn-small ops-btn-danger" onClick={remove}><Trash2 size={13} /> Видалити</button>}
          {dialog && form.text.trim() && <button type="button" className="ops-btn ops-btn-small" onClick={() => { onInsert(preview); onClose() }}>Вставити в повідомлення</button>}
        </div>
        {dialog && <p className="msg-file-sub">Шаблон вставляється в поле введення й не надсилається автоматично.</p>}
      </section>
    </div>
  </Modal>
}
