import { useState } from 'react'
import ActionButton from './ActionButton'
import { Field, PanePages } from './MailingControls'
import { button, grid, input, materialFormats, root, route } from './mailingData'

export function MaterialImage({ apiUrl, id, alt }) {
  return id ? <img className="max-h-24 max-w-32 rounded object-contain" loading="lazy"
    src={`${apiUrl}/api/${root}/media/${id}`} alt={alt} /> : null
}

const createMaterial = (name, text = '', media_id = null) => ({
  id: crypto.randomUUID().replaceAll('-', ''), name: name.slice(0, 160), text, media_id, enabled: true,
})
const pageSize = 25

export default function MailingLibrary({ apiUrl, form, edit, request, perform, busy }) {
  const [lines, setLines] = useState('')
  const [checked, setChecked] = useState([])
  const [page, setPage] = useState(0)
  const materials = form.library_materials
  const pageIndex = Math.min(page, Math.max(0, Math.ceil(materials.length / pageSize) - 1))
  const shown = materials.slice(pageIndex * pageSize, (pageIndex + 1) * pageSize)

  function append(items) {
    if (!items.length) return
    edit('library_materials', [...materials, ...items])
    setPage(Math.floor(materials.length / pageSize))
  }

  function importText(value) {
    append(value.split(/\r?\n/).map(line => line.trim()).filter(Boolean)
      .map(line => createMaterial(line, line)))
    setLines('')
  }

  function upload(files, materialId) {
    return perform(async () => {
      const uploaded = []
      const failures = []
      const photos = new Set(materials.filter(item => !item.text.trim()).map(item => item.media_id))
      for (const file of files) {
        try {
          const media = await request(route(root + '/media', { library_photo: true }), { method: 'POST', body: file })
          if (materialId || !photos.has(media.id)) uploaded.push(createMaterial(file.name, '', media.id))
          photos.add(media.id)
        } catch (error) {
          failures.push(`${file.name} — ${error.message}`)
        }
      }
      if (materialId && uploaded.length) {
        edit('library_materials', materials.map(item => item.id === materialId
          ? { ...item, media_id: uploaded[0].media_id } : item))
      } else {
        append(uploaded)
      }
      if (failures.length) {
        throw new Error(`Додано ${uploaded.length}, помилок ${failures.length}. ${failures.slice(0, 3).join(' · ')}`)
      }
      return uploaded.length ? `Додано зображень — ${uploaded.length}` : 'Ці зображення вже є в бібліотеці.'
    })
  }

  function remove(ids) {
    if (!window.confirm(`Видалити матеріали з бібліотеки (${ids.length})?`)) return
    edit('library_materials', materials.filter(item => !ids.includes(item.id)))
    if (ids.includes(form.selected_material_id)) edit('selected_material_id', null)
    setChecked(current => current.filter(id => !ids.includes(id)))
  }

  const update = (id, changes) => edit('library_materials',
    materials.map(item => item.id === id ? { ...item, ...changes } : item))

  return <details className="mailing-subpanel">
    <summary>Бібліотека матеріалів ({materials.length})</summary>
    <div className={grid}>
      <Field label="Вибір матеріалу"><select className={input} value={form.material_selection}
        onChange={event => edit('material_selection', event.target.value)}>
        <option value="legacy">Шаблон кампанії</option><option value="single">Один матеріал</option>
        <option value="ordered">Послідовно за списком</option><option value="ab">A/B-тестування</option>
      </select></Field>
      {form.material_selection === 'single' && <Field label="Матеріал">
        <select className={input} value={form.selected_material_id ?? ''}
          onChange={event => edit('selected_material_id', event.target.value || null)}>
          <option value="">Вибрати матеріал</option>
          {materials.filter(item => item.enabled).map(item => <option key={item.id} value={item.id}>{item.name}</option>)}
        </select>
      </Field>}
      <Field label="Завантажити зображення"><input type="file" accept="image/jpeg,image/png" multiple disabled={busy}
        onChange={event => { const files = Array.from(event.target.files); event.target.value = ''; if (files.length) upload(files) }} /></Field>
      <Field label="Імпортувати тексти з файлу"><input type="file" accept=".txt,text/plain" disabled={busy}
        onChange={event => {
          const file = event.target.files[0]
          event.target.value = ''
          if (file) perform(async () => { importText(await file.text()); return 'Тексти додано до чернетки' })
        }} /></Field>
    </div>
    <Field label="Список текстів, один матеріал у рядку"><textarea className={input} value={lines}
      onChange={event => setLines(event.target.value)} /></Field>
    <div className="my-2 flex flex-wrap gap-2">
      <ActionButton type="button" className={button} disabled={busy || !lines.trim()} onClick={() => importText(lines)}>Додати тексти</ActionButton>
      <ActionButton type="button" className={button} disabled={busy}
        onClick={() => append([createMaterial('Новий матеріал')])}>Створити матеріал</ActionButton>
      <ActionButton type="button" className={button} disabled={busy || !checked.length}
        onClick={() => remove(checked)}>Видалити вибрані ({checked.length})</ActionButton>
    </div>
    {shown.map(item => <details className="mailing-subpanel" key={item.id}>
      <summary>{item.name} · {materialFormats[item.media_id ? (item.text.trim() ? 'captioned_photo' : 'photo') : 'text']}</summary>
      <div className={grid}>
        <Field label="Назва"><input className={input} value={item.name} maxLength={160} disabled={busy}
          onChange={event => update(item.id, { name: event.target.value })} /></Field>
        <Field label="Текст або підпис"><textarea className={input} value={item.text} maxLength={item.media_id ? 1024 : 4096} disabled={busy}
          onChange={event => update(item.id, { text: event.target.value })} /></Field>
        <Field label="Зображення для матеріалу"><input type="file" accept="image/jpeg,image/png" disabled={busy}
          onChange={event => { const file = event.target.files[0]; event.target.value = ''; if (file) upload([file], item.id) }} /></Field>
        <div>
          <label className="mr-3"><input type="checkbox" checked={item.enabled} disabled={busy}
            onChange={event => update(item.id, { enabled: event.target.checked })} /> Увімкнено</label>
          <label><input type="checkbox" checked={checked.includes(item.id)}
            onChange={event => setChecked(current => event.target.checked ? [...current, item.id] : current.filter(id => id !== item.id))} /> Позначити</label>
        </div>
      </div>
      <small>ID {item.id}</small>
      <div className="my-2 rounded border border-white/15 p-2" aria-label="Попередній перегляд публікації">
        <MaterialImage apiUrl={apiUrl} id={item.media_id} alt={item.name} />
        <div className="whitespace-pre-wrap break-words">{item.text}</div>
      </div>
      <div className="flex flex-wrap gap-2">
        {item.media_id && <ActionButton type="button" className={button} disabled={busy}
          onClick={() => update(item.id, { media_id: null })}>Відкріпити зображення</ActionButton>}
        <ActionButton type="button" className={button} disabled={busy} onClick={() => remove([item.id])}>Видалити матеріал</ActionButton>
      </div>
    </details>)}
    <PanePages page={pageIndex} size={pageSize} length={shown.length} onPage={setPage} />
  </details>
}
