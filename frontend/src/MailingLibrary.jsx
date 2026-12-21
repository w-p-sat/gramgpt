import { notify } from './notifications'
import { revealCreated, why } from './uiState'
import { useEffect, useRef, useState } from 'react'
import { undoableDelete } from './undo'
import ActionButton from './ActionButton'
import { Check, Field, PanePages } from './MailingControls'
import { CheckCheck, Copy, Eye, FileText, ImagePlus, Plus, Trash2 } from 'lucide-react'
import { button, grid, input, materialCurrency, materialCurrent, materialFormats, materialLanguages, groupLanguages, json, primary, root, route, today } from './mailingData'

export function MaterialImage({ apiUrl, id, alt }) {
  return id ? <img className="max-h-24 max-w-32 rounded object-contain" loading="lazy"
    src={`${apiUrl}/api/${root}/media/${id}`} alt={alt} /> : null
}

const createMaterial = (name, text = '', media_id = null) => ({
  id: crypto.randomUUID().replaceAll('-', ''), name: name.slice(0, 160), text, media_id, enabled: true,
})
const pageSize = 25
const busyReason = 'Недоступно: виконується інша операція, зачекайте.'

function FileButton({ label, Icon, onFiles, disabled, ...props }) {
  return <label className={button + ' mailing-icon-button mailing-file'} data-disabled={disabled || undefined}>
    <Icon aria-hidden="true" className="mailing-inline-icon" />{label}
    <input className="sr-only" type="file" disabled={disabled} {...props} onChange={event => {
      const files = Array.from(event.target.files)
      event.target.value = ''
      if (files.length) onFiles(files)
    }} />
  </label>
}
// Зміна змісту скасовує підтвердження актуальності, як редагування вакансії в каталозі.
const contentFields = ['name', 'text', 'media_id', 'valid_until']
const confirmReason = (item, busy) => why([[busy, 'Недоступно: виконується інша операція, зачекайте.'],
  [!item.valid_until, 'Вкажіть дату «Актуально до».'], [item.valid_until && item.valid_until < today(), 'Дата «Актуально до» вже минула.'],
  [materialCurrent(item), 'Актуальність уже підтверджено.']])

export default function MailingLibrary({ apiUrl, form, edit, request, perform, busy }) {
  const [lines, setLines] = useState('')
  const [checked, setChecked] = useState([])
  const [page, setPage] = useState(0)
  const [languageFilter, setLanguageFilter] = useState('')
  const [bulkLanguage, setBulkLanguage] = useState('auto')
  const [detected, setDetected] = useState({})
  const [detectionError, setDetectionError] = useState('')
  const [bulkUntil, setBulkUntil] = useState('')
  const materials = form.library_materials
  const latest = useRef(materials)
  const latestSelected = useRef(form.selected_material_id)
  useEffect(() => {
    latest.current = materials
    latestSelected.current = form.selected_material_id
  })
  const languageOf = item => item.language && item.language !== 'auto' ? item.language
    : item.media_id && !item.text.trim() ? 'universal' : detected[item.id]?.text === item.text ? detected[item.id].language : 'unknown'
  const filtered = languageFilter ? materials.filter(item => languageOf(item) === languageFilter) : materials
  const pageIndex = Math.min(page, Math.max(0, Math.ceil(filtered.length / pageSize) - 1))
  const shown = filtered.slice(pageIndex * pageSize, (pageIndex + 1) * pageSize)

  useEffect(() => {
    const pending = materials.filter(item => (!item.language || item.language === 'auto') && item.text.trim())
    if (!pending.length) return
    const controller = new AbortController()
    const timer = setTimeout(async () => {
      try {
        const batch = []
        for (let offset = 0; offset < pending.length; offset += 200) {
          const items = pending.slice(offset, offset + 200)
          const result = await request(root + '/languages/materials', {
            ...json('POST', { texts: items.map(item => item.text) }), signal: controller.signal,
          })
          batch.push(...items.map((item, index) => [item.id, { text: item.text, language: result[index] }]))
        }
        if (!controller.signal.aborted) {
          setDetected(Object.fromEntries(batch))
          setDetectionError('')
        }
      } catch {
        if (!controller.signal.aborted) setDetectionError('Не вдалося визначити мову текстів.')
      }
    }, 350)
    return () => { clearTimeout(timer); controller.abort() }
  }, [materials, request])

  function append(items, message) {
    if (!items.length) return
    edit('library_materials', [...materials, ...items])
    setPage(Math.floor(materials.length / pageSize))
    // Новий матеріал одразу видно: розгорнуто, у фокусі поле назви, тимчасово підсвічено.
    requestAnimationFrame(() => {
      const panel = document.querySelector(`[data-material-id="${items[0].id}"]`)
      if (panel) panel.open = true
      revealCreated(`[data-material-id="${items[0].id}"]`)
      requestAnimationFrame(() => document.querySelector(`[data-material-id="${items[0].id}"] input`)?.focus({ preventScroll: true }))
    })
    if (message !== '') notify({ type: 'success', title: 'Бібліотека матеріалів', message: message ?? `Додано матеріалів: ${items.length}. Зміни збережуться автоматично.` })
  }

  // Копія — новий матеріал чернетки; актуальність для неї підтверджують окремо.
  function duplicate(item) {
    append([{ ...item, id: createMaterial('').id, name: `${item.name} (копія)`.slice(0, 160), verified_at: null }],
      `Створено копію матеріалу «${item.name}». Зміни збережуться автоматично.`)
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
        append(uploaded, '')
      }
      if (failures.length) {
        throw new Error(`Додано ${uploaded.length}, помилок ${failures.length}. ${failures.slice(0, 3).join(' · ')}`)
      }
      return uploaded.length ? `Додано зображень — ${uploaded.length}` : 'Ці зображення вже є в бібліотеці.'
    })
  }

  // Видалення з бібліотеки змінює чернетку кампанії (її зберігає автозбереження), тому його можна скасувати.
  function remove(ids) {
    const removed = materials.map((item, index) => [item, index]).filter(([item]) => ids.includes(item.id))
    const selected = ids.includes(form.selected_material_id) ? form.selected_material_id : null
    undoableDelete({
      title: removed.length === 1 ? 'Матеріал видалено з бібліотеки' : `Видалено матеріалів: ${removed.length}`,
      message: removed.length === 1 ? `«${removed[0][0].name || 'Без назви'}».` : '',
      apply: () => {
        edit('library_materials', materials.filter(item => !ids.includes(item.id)))
        if (selected) edit('selected_material_id', null)
        setChecked(current => current.filter(id => !ids.includes(id)))
      },
      restore: () => {
        const next = [...latest.current]
        for (const [item, index] of removed) {
          if (!next.some(current => current.id === item.id)) next.splice(Math.min(index, next.length), 0, item)
        }
        edit('library_materials', next)
        if (selected && !latestSelected.current) edit('selected_material_id', selected)
      },
      commit: async () => {},
    })
  }

  const update = (id, changes) => edit('library_materials', materials.map(item => item.id !== id ? item : {
    ...item, ...changes,
    ...(contentFields.some(field => field in changes && changes[field] !== item[field]) && !('verified_at' in changes) && { verified_at: null }),
  }))
  const enabledMaterials = materials.filter(item => item.enabled)
  const currentCount = enabledMaterials.filter(item => materialCurrent(item)).length
  const bulkError = !bulkUntil ? 'Вкажіть дату «Актуально до».' : bulkUntil < today() ? 'Дата «Актуально до» вже минула.' : ''
  function confirmAll() {
    // Одна дія підтверджує всі ввімкнені матеріали: сервер зафіксує час перевірки.
    const stamp = new Date().toISOString()
    edit('library_materials', materials.map(item => item.enabled
      ? { ...item, valid_until: bulkUntil, verified_at: stamp } : item))
    notify({ type: 'success', title: 'Актуальність підтверджено', message: `Матеріалів: ${enabledMaterials.length}. Зміни збережуться автоматично.` })
  }

  const markedMedia = materials.some(item => checked.includes(item.id) && (!item.media_id || item.text.trim()))
  return <div className="mailing-library" aria-label="Бібліотека матеріалів" role="group">
    <div className="mailing-toolbar">
      <ActionButton type="button" className={primary + ' mailing-icon-button'} disabled={busy} disabledReason={busyReason}
        onClick={() => append([createMaterial('Новий матеріал')], 'Створено матеріал «Новий матеріал». Заповніть текст — зміни збережуться автоматично.')}>
        <Plus aria-hidden="true" className="mailing-inline-icon" />Створити матеріал</ActionButton>
      <FileButton label="Завантажити фото" Icon={ImagePlus} accept="image/jpeg,image/png" multiple disabled={busy} onFiles={files => upload(files)} />
      <span className="mailing-state">Бібліотека матеріалів ({materials.length})</span>
    </div>
    <details className="mailing-subpanel">
      <summary><FileText aria-hidden="true" className="mailing-inline-icon" />Імпорт текстів</summary>
      <Field label="Список текстів, один матеріал у рядку"><textarea className={input} rows={4} value={lines}
        onChange={event => setLines(event.target.value)} /></Field>
      <div className="mailing-toolbar">
        <ActionButton type="button" className={button} disabled={busy || !lines.trim()} disabledReason={why([[busy, busyReason], [!lines.trim(), 'Недоступно: введіть хоча б один текст.']])} onClick={() => importText(lines)}>Додати тексти</ActionButton>
        <FileButton label="Імпортувати тексти з файлу" Icon={FileText} accept=".txt,text/plain" disabled={busy}
          onFiles={([file]) => perform(async () => { importText(await file.text()); return 'Тексти додано до чернетки' })} />
      </div>
    </details>
    <div className="mailing-options-grid">
      <Field label="Порядок використання матеріалів"><select className={input} value={form.material_selection}
        onChange={event => edit('material_selection', event.target.value)}>
        <option value="single">Один матеріал</option>
        <option value="ordered">Послідовно за списком</option><option value="ab">A/B-тестування</option>
      </select></Field>
      {form.material_selection === 'single' && <Field label="Матеріал">
        <select className={input} value={form.selected_material_id ?? ''}
          onChange={event => edit('selected_material_id', event.target.value || null)}>
          <option value="">Вибрати матеріал</option>
          {materials.filter(item => item.enabled).map(item => <option key={item.id} value={item.id}>{item.name}</option>)}
        </select>
      </Field>}
      <Field label="Показати матеріали мовою"><select className={input} value={languageFilter}
        onChange={event => { setLanguageFilter(event.target.value); setPage(0) }}>
        <option value="">Усі мови</option>
        {Object.entries(materialLanguages).map(([id, label]) => <option key={id} value={id}>{label}</option>)}
      </select></Field>
      {form.auto_publication_language && <Field label="Мова для змішаних груп">
        <select className={input} value={form.mixed_group_language} onChange={event => edit('mixed_group_language', event.target.value)}>
          {['uk', 'ru', 'pl', 'other'].map(id => <option key={id} value={id}>{groupLanguages[id]}</option>)}
        </select>
      </Field>}
      {form.auto_publication_language && <Field label="Мова для груп із невизначеною мовою">
        <select className={input} value={form.unknown_group_language ?? 'reserve'} onChange={event => edit('unknown_group_language', event.target.value)}>
          <option value="reserve">Не публікувати — залишити в резерві</option>
          {['uk', 'ru', 'pl', 'other'].map(id => <option key={id} value={id}>{groupLanguages[id]}</option>)}
        </select>
      </Field>}
    </div>
    <Check label="Автоматично вибирати мову повідомлення для групи" checked={form.auto_publication_language}
      onChange={value => edit('auto_publication_language', value)} />
    {detectionError && <p role="status" className="text-sm text-amber-300">{detectionError}</p>}
    {materials.length > 0 && <div className="mailing-currency" role="group" aria-label="Актуальність вакансій у матеріалах">
      <p className={currentCount === enabledMaterials.length && enabledMaterials.length ? 'mailing-ok text-sm' : 'text-sm text-amber-300'}>
        Актуальні матеріали: {currentCount} із {enabledMaterials.length} увімкнених</p>
      <Field label="Актуально до (для всіх увімкнених)"><input className={input} type="date" min={today()} value={bulkUntil}
        onChange={event => setBulkUntil(event.target.value)} /></Field>
      <ActionButton type="button" className={button + ' mailing-icon-button'} disabled={busy || !enabledMaterials.length || Boolean(bulkError)}
        disabledReason={why([[busy, busyReason], [!enabledMaterials.length, 'У бібліотеці немає увімкнених матеріалів.'], [bulkError, bulkError]])}
        onClick={confirmAll}><CheckCheck aria-hidden="true" className="mailing-inline-icon" />Підтвердити актуальність усіх</ActionButton>
    </div>}
    {checked.length > 0 && <div className="mailing-toolbar">
      <Field label="Мова для вибраних матеріалів"><select className={input} value={bulkLanguage}
        onChange={event => setBulkLanguage(event.target.value)}>
        <option value="auto">Автоматично</option>
        {Object.entries(materialLanguages).map(([id, label]) =>
          <option key={id} value={id} disabled={id === 'universal' && markedMedia}>{label}</option>)}
      </select></Field>
      <ActionButton type="button" className={button} disabled={busy || (bulkLanguage === 'universal' && markedMedia)}
        disabledReason={busy ? busyReason : 'Недоступно: «Універсальний» підходить лише зображенням без тексту.'}
        onClick={() => edit('library_materials', materials.map(item => checked.includes(item.id)
          ? { ...item, language: bulkLanguage } : item))}>Призначити мову вибраним</ActionButton>
      <ActionButton type="button" className={button + ' mailing-icon-button'} disabled={busy} disabledReason={busyReason}
        onClick={() => remove(checked)}><Trash2 aria-hidden="true" className="mailing-inline-icon" />Видалити вибрані ({checked.length})</ActionButton>
    </div>}
    {!materials.length && <p className="mailing-state">Матеріалів ще немає.</p>}
    {materials.length > 0 && !filtered.length && <p className="mailing-state">Матеріалів цією мовою немає.</p>}
    {shown.length > 0 && <div className="mailing-materials">{shown.map(item => <div className="mailing-material" key={item.id} data-off={!item.enabled || undefined}>
      <input type="checkbox" aria-label={`Позначити матеріал ${item.name}`} checked={checked.includes(item.id)}
        onChange={event => setChecked(current => event.target.checked ? [...current, item.id] : current.filter(id => id !== item.id))} />
      <details data-material-id={item.id}>
        <summary>{item.name} · {materialFormats[item.media_id ? (item.text.trim() ? 'captioned_photo' : 'photo') : 'text']}
          {' · '}{materialLanguages[languageOf(item)]} · <span className={materialCurrent(item) ? 'mailing-ok' : 'text-amber-300'}>{materialCurrency(item)}</span>
          {!item.enabled && ' · вимкнено'}</summary>
        <div className="mailing-material-body">
          <div className="mailing-material-fields">
            <Field label="Назва матеріалу"><input className={input} value={item.name} maxLength={160} disabled={busy}
              onChange={event => update(item.id, { name: event.target.value })} /></Field>
            <Field label="Текст повідомлення"><textarea className={input} rows={6} value={item.text} maxLength={item.media_id ? 1024 : 4096} disabled={busy}
              onChange={event => update(item.id, { text: event.target.value,
                language: item.language === 'universal' && event.target.value.trim() ? 'auto' : item.language })} /></Field>
            <div className={grid}>
              <Field label="Мова публікації"><select className={input} value={item.language ?? 'auto'} disabled={busy}
                onChange={event => update(item.id, { language: event.target.value })}>
                <option value="auto">Автоматично · {materialLanguages[languageOf(item)]}</option>
                {Object.entries(materialLanguages).map(([id, label]) => <option key={id} value={id}
                  disabled={id === 'universal' && (!item.media_id || Boolean(item.text.trim()))}>{label}</option>)}
              </select></Field>
              <Field label="Актуально до"><input className={input} type="date" value={item.valid_until ?? ''} disabled={busy}
                onChange={event => update(item.id, { valid_until: event.target.value || null })} /></Field>
            </div>
            <Check label="Увімкнено" checked={item.enabled} disabled={busy} onChange={value => update(item.id, { enabled: value })} />
          </div>
          <div className="mailing-material-preview" role="group" aria-label="Попередній перегляд публікації">
            <span className="mailing-state"><Eye aria-hidden="true" className="mailing-inline-icon" />Попередній перегляд</span>
            <MaterialImage apiUrl={apiUrl} id={item.media_id} alt={item.name} />
            <div className="whitespace-pre-wrap break-words">{item.text || (item.media_id ? '' : 'Текст ще не введено.')}</div>
          </div>
        </div>
        <div className="mailing-toolbar">
          <ActionButton type="button" className={button} disabled={Boolean(confirmReason(item, busy))} disabledReason={confirmReason(item, busy)}
            onClick={() => update(item.id, { verified_at: new Date().toISOString() })}>Підтвердити актуальність</ActionButton>
          <FileButton label={item.media_id ? 'Замінити фото' : 'Додати фото'} Icon={ImagePlus} accept="image/jpeg,image/png" disabled={busy}
            onFiles={files => upload(files.slice(0, 1), item.id)} />
          {item.media_id && <ActionButton type="button" className={button} disabled={busy} disabledReason={busyReason}
            onClick={() => update(item.id, { media_id: null, language: item.language === 'universal' ? 'auto' : item.language })}>Відкріпити фото</ActionButton>}
          <ActionButton type="button" className={button + ' mailing-icon-button'} disabled={busy} disabledReason={busyReason} onClick={() => duplicate(item)}>
            <Copy aria-hidden="true" className="mailing-inline-icon" />Дублювати</ActionButton>
          <ActionButton type="button" className={button + ' mailing-icon-button'} disabled={busy} disabledReason={busyReason} onClick={() => remove([item.id])}>
            <Trash2 aria-hidden="true" className="mailing-inline-icon" />Видалити матеріал</ActionButton>
        </div>
        <small className="mailing-state">ID {item.id}</small>
      </details>
    </div>)}</div>}
    {filtered.length > pageSize && <PanePages page={pageIndex} size={pageSize} length={shown.length} onPage={setPage} />}
  </div>
}
