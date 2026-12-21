import { useState } from 'react'
import { Archive, Copy, FolderOpen, Plus, Save } from 'lucide-react'
import ActionButton from './ActionButton'
import { cancelledAction } from './buttonActions'
import { Feedback, Field, PanePages } from './MailingControls'
import { Block, Fold } from './MailingLayout'
import { button, dateLabel, grid, input, json, primary, root, route, statuses, useData } from './mailingData'
import { SaveState } from './StatusBadge'
import { undoableDelete } from './undo'
import { why } from './uiState'

const size = 20
const busyReason = 'Недоступно: виконується інша операція, зачекайте.'

/** Пошук, фільтр, копіювання й архівування збережених кампаній. */
function CampaignManager({ request, revision, profile, choose, onSelect, perform, dirty, busy }) {
  const [search, setSearch] = useState('')
  const [state, setState] = useState('')
  const [page, setPage] = useState(0)
  const [copyName, setCopyName] = useState('')
  const list = useData(request, route(root + '/profiles', { q: search, state, offset: page * size, limit: size }), revision, 5000)
  return <>
    <div className={grid}>
      <Field label="Пошук кампаній"><input className={input} value={search} maxLength={120}
        onChange={event => { setSearch(event.target.value); setPage(0) }} /></Field>
      <Field label="Стан кампанії"><select className={input} value={state} onChange={event => { setState(event.target.value); setPage(0) }}>
        <option value="">Усі</option><option value="enabled">Увімкнені</option><option value="disabled">Вимкнені</option>
        <option value="running">Виконуються</option><option value="paused">На паузі</option>
      </select></Field>
    </div>
    <Feedback result={list} />
    <div className="grid gap-2 sm:grid-cols-2">
      {list.data?.map(row => <ActionButton type="button" key={row.id} disabled={busy} disabledReason={busyReason} onClick={() => choose(row)}
        className={(profile?.id === row.id ? primary : button) + ' text-left'}>
        <strong className="block">{row.name}</strong>
        <small className="text-gray-300">{row.enabled ? 'Увімкнено' : 'Вимкнено'} · {row.dry_run ? 'Тестовий режим' : 'Реальний режим'}
          {row.run_status ? ` · ${statuses[row.run_status]}` : ''}</small>
        <small className="block text-gray-400">Створено {dateLabel(row.created_at)} · Змінено {dateLabel(row.updated_at)}</small>
      </ActionButton>)}
    </div>
    {list.data && !list.data.length && <p className="text-sm text-gray-400">Кампаній за цими умовами немає.</p>}
    <PanePages page={page} size={size} length={list.data?.length ?? 0} onPage={setPage} />
    {profile && <div className="flex flex-wrap items-end gap-2">
      <Field label="Назва копії"><input className={input} value={copyName} maxLength={120} onChange={event => setCopyName(event.target.value)} /></Field>
      <ActionButton type="button" className={button + ' mailing-icon-button'} disabled={busy || !copyName.trim()}
        disabledReason={why([[busy, busyReason], [!copyName.trim(), 'Вкажіть назву копії.']])} onClick={() => {
          if (dirty && !window.confirm('Відкинути незбережені зміни й скопіювати збережену кампанію?')) return cancelledAction
          return perform(async () => {
            onSelect(await request(`${root}/profiles/${profile.id}/copy`, json('POST', { name: copyName.trim() })))
            setCopyName('')
            return 'Вимкнену тестову копію створено.'
          })
        }}><Copy aria-hidden="true" className="mailing-inline-icon" />Копіювати кампанію</ActionButton>
      <ActionButton type="button" className={button + ' mailing-icon-button'} disabled={busy}
        disabledReason={why([[busy, busyReason]])} onClick={() => {
          if (dirty && !window.confirm('Кампанія має незбережені зміни. Архівувати збережену версію?')) return cancelledAction
          const archived = profile
          undoableDelete({
            title: 'Кампанію архівовано.', message: `«${archived.name}»: історію збережено.`,
            apply: () => onSelect(null),
            restore: () => onSelect(archived),
            commit: () => request(`${root}/profiles/${archived.id}`, { method: 'DELETE' }),
            done: () => perform(async () => '', { quiet: true }),
          })
        }}><Archive aria-hidden="true" className="mailing-inline-icon" />Архівувати кампанію</ActionButton>
    </div>}
  </>
}

export default function MailingCampaigns({ request, revision, profile, name, onName, onSelect, perform, dirty, busy, onSave, saveReason, saveInfo }) {
  const list = useData(request, route(root + '/profiles', { limit: 200 }), revision)
  const rows = list.data ?? []
  function choose(row) {
    if (!dirty || window.confirm('Відкинути незбережені зміни кампанії?')) onSelect(row)
  }
  return <Block id="mailing-campaign" title="Збережені кампанії" Icon={FolderOpen}
    actions={<SaveState state={saveInfo.state === 'saving' ? 'saving' : saveInfo.state === 'error' && dirty ? 'error'
      : dirty ? 'dirty' : profile ? 'saved' : null}
      savedAt={saveInfo.state === 'saved' && saveInfo.profileId === profile?.id ? saveInfo.at : profile?.updated_at} error={saveInfo.error} />}>
    <div className="mailing-campaign-row">
      <Field label="Вибрана кампанія"><select className={input} value={profile?.id ?? ''} disabled={busy}
        onChange={event => choose(rows.find(row => row.id === Number(event.target.value)) ?? null)}>
        <option value="">Нова кампанія (не збережена)</option>
        {profile && !rows.some(row => row.id === profile.id) && <option value={profile.id}>{profile.name}</option>}
        {rows.map(row => <option key={row.id} value={row.id}>{row.name}{row.run_status ? ` · ${statuses[row.run_status]}` : ''}</option>)}
      </select></Field>
      <Field label="Назва кампанії"><input className={input} maxLength={120} value={name} placeholder="Наприклад: Водії, січень"
        onChange={event => onName(event.target.value)} /></Field>
      <ActionButton type="button" className={button + ' mailing-icon-button'} disabled={busy} disabledReason={busyReason} onClick={() => choose(null)}>
        <Plus aria-hidden="true" className="mailing-inline-icon" />Нова кампанія</ActionButton>
      <ActionButton type="button" className={primary + ' mailing-icon-button'} onClick={onSave} disabled={Boolean(saveReason)} disabledReason={saveReason}>
        <Save aria-hidden="true" className="mailing-inline-icon" />Зберегти кампанію</ActionButton>
    </div>
    <Feedback result={list} />
    {(profile || dirty) && <p className="mailing-profile-state">{profile?.name ?? 'Нова кампанія'}{dirty ? ' · Незбережені зміни' : ''}</p>}
    <Fold id="mailing-profiles" title="Усі кампанії: пошук, копія, архів">
      <CampaignManager request={request} revision={revision} profile={profile} choose={choose} onSelect={onSelect}
        perform={perform} dirty={dirty} busy={busy} />
    </Fold>
  </Block>
}
