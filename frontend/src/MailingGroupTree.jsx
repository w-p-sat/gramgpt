import { useCallback, useMemo, useState } from 'react'
import { ChevronDown, ChevronRight, Hash, RefreshCw, Search } from 'lucide-react'
import ActionButton from './ActionButton'
import { AccountStatusBadge } from './AccountStatusBadge'
import { useAccountDirectory } from './accountStatus'
import { Feedback } from './MailingControls'
import { BulkApproval, GroupDetails } from './MailingEditor'
import { Block } from './MailingLayout'
import { button, dateLabel, input, json, primary, root, topicStates, useData } from './mailingData'

const step = 60
const empty = []
const mediaLabels = { photo: 'фото', video: 'відео', document: 'файли', sticker: 'стікери' }
const approvalReasons = {
  pending: 'групу не погоджено', source_excluded: 'група в чорному списку', source_rejected: 'групу відхилено',
  ads_forbidden: 'правила забороняють рекламу', not_group: 'це не група', unknown_group: 'групи немає в каталозі',
}
const filters = [['all', 'Усі групи'], ['available', 'Доступні'], ['selected', 'Вибрані'], ['blocked', 'Недоступні']]
const kindNames = kinds => kinds.map(kind => mediaLabels[kind]).join(', ')

/** Причини, з яких група зараз не отримає публікацію цього акаунта. Остаточно умови перевіряє сервер. */
function reasonsFor(group, rights) {
  const reasons = []
  if (!rights) reasons.push('жоден вибраний акаунт не є учасником')
  else if (!rights.includes('read')) reasons.push('акаунт не має права читання')
  else if (!rights.includes('text')) reasons.push('акаунт не може писати в групі')
  if (group.approval !== 'approved') reasons.push(approvalReasons[group.approval] ?? 'групу не погоджено')
  else if (group.topic && group.topic.state !== 'confirmed') {
    reasons.push(group.topic.state === 'ready' ? 'підтвердьте гілку форуму' : topicStates[group.topic.state] ?? 'гілку форуму не підтверджено')
  }
  return reasons
}

function GroupRow({ item, checked, disabled, onToggle, opened, onOpen, details }) {
  const { group, rights, reasons } = item
  const title = group.title ?? String(group.chat_id)
  const own = Object.keys(mediaLabels).filter(kind => rights?.includes(kind))
  const allowed = own.filter(kind => group.media.includes(kind))
  return <li data-selected={checked || undefined} data-group={group.chat_id}>
    <div className="mailing-list-row">
      <input type="checkbox" aria-label={`Група ${title}`} checked={checked} disabled={disabled && !checked}
        onChange={event => onToggle(event.target.checked)} />
      <div className="mailing-list-main">
        <strong title={title}>{title}</strong>
        <span className="mailing-tags">
          {rights && <span className="mailing-badge mailing-ok">учасник</span>}
          {rights && <span className={`mailing-badge ${rights.includes('text') ? 'mailing-ok' : 'mailing-bad'}`}>
            {rights.includes('text') ? 'може писати' : 'не може писати'}</span>}
          {rights && <span className="mailing-badge mailing-neutral" title={`Права акаунта: ${kindNames(own) || 'без вкладень'}. `
            + `Дозволено правилами групи: ${kindNames(group.media) || 'без вкладень'}.`}>
            вкладення: {kindNames(allowed) || 'ні'}</span>}
          {group.approval === 'approved' && <span className="mailing-badge mailing-ok">погоджено</span>}
          {group.topic?.state === 'confirmed' && <span className="mailing-badge mailing-neutral">гілка: {group.topic.title}</span>}
        </span>
        {reasons.length > 0 && <small className="mailing-reason">{reasons.join(' · ')}</small>}
      </div>
      <button type="button" className="mailing-text-action" aria-expanded={opened} aria-label={`Правила групи ${title}`} onClick={onOpen}>Правила</button>
    </div>
    {opened && <div className="mailing-group-details">{details}</div>}
  </li>
}

function AccountGroups({ title, status, meta, items, selected, capacity, onSelect, open, onOpen, focus, setFocus, renderDetails, orphan = false }) {
  const [limit, setLimit] = useState(step)
  const chosen = items.filter(item => selected.has(item.group.chat_id)).length
  const free = items.filter(item => !item.reasons.length && !selected.has(item.group.chat_id)).map(item => item.group.chat_id)
  const full = capacity <= 0
  return <section className="mailing-account-groups" data-account-groups={title}>
    <header>
      <button type="button" className="mailing-expander" aria-expanded={open} aria-label={`Групи: ${title}`} onClick={onOpen}>
        {open ? <ChevronDown aria-hidden="true" /> : <ChevronRight aria-hidden="true" />}<strong>{title}</strong></button>
      {status}
      <span className="mailing-state">{chosen} із {items.length}{meta}</span>
      <span className="mailing-tree-actions">
        {!orphan && <ActionButton type="button" className={button} aria-label={`Вибрати доступні: ${title}`} disabled={!free.length || full}
          disabledReason={full ? 'Недоступно: досягнуто ліміту груп кампанії.' : 'Недоступно: немає невибраних погоджених груп із правом публікації.'}
          onClick={() => onSelect(free, true)}>Вибрати доступні ({free.length})</ActionButton>}
        <ActionButton type="button" className={button} aria-label={`Зняти вибір: ${title}`} disabled={!chosen}
          disabledReason="Недоступно: групи цього списку не вибрано." onClick={() => onSelect(items.map(item => item.group.chat_id), false)}>Зняти вибір</ActionButton>
      </span>
    </header>
    {open && <>
      <ul className="mailing-list">{items.slice(0, limit).map(item => {
        const id = item.group.chat_id
        const key = `${title}:${id}`
        return <GroupRow key={id} item={item} checked={selected.has(id)} disabled={full} opened={focus === key}
          onOpen={() => setFocus(focus === key ? null : key)} onToggle={value => onSelect([id], value)}
          details={focus === key && renderDetails(id)} />
      })}</ul>
      {!items.length && <p className="mailing-state">Груп за цими умовами немає.</p>}
      {items.length > limit && <button type="button" className="mailing-text-action" onClick={() => setLimit(value => value + step)}>
        Показати ще ({items.length - limit})</button>}
    </>}
  </section>
}

/** Куди надсилати: групи, у яких уже перебувають вибрані акаунти, згруповані за акаунтами. */
export default function MailingGroupTree({ accounts, accountIds, selected, setSelected, extraCount, request, perform, revision, busy,
  mediaKind, onRefresh, refreshReason, onAdvanced }) {
  const directory = useAccountDirectory()
  const [query, setQuery] = useState('')
  const [filter, setFilter] = useState('all')
  // Списки, стан яких користувач змінив відносно типового.
  const [flipped, setFlipped] = useState(() => new Set())
  const [focus, setFocus] = useState(null)
  const ids = accountIds.join(',')
  const load = useCallback((path, options) => request(path, {
    ...options, ...json('POST', { account_ids: ids.split(',').map(Number) }),
  }), [ids, request])
  const result = useData(load, ids ? `${root}/sources/by-accounts` : null, revision)
  const data = ids ? result.data : null
  const groups = useMemo(() => new Map((data?.groups ?? empty).map(group => [group.chat_id, group])), [data])
  // Вибрані групи кампанії, у яких не перебуває жоден вибраний акаунт.
  const orphanIds = ids && !data ? '' : selected.filter(id => !groups.has(id)).slice(0, 100).join(',')
  const loadOrphans = useCallback((path, options) => request(path, {
    ...options, ...json('POST', { account_ids: [], chat_ids: orphanIds.split(',').map(Number) }),
  }), [orphanIds, request])
  const orphans = useData(loadOrphans, orphanIds ? `${root}/sources/by-accounts` : null, revision)
  const chosen = useMemo(() => new Set(selected), [selected])
  const names = useMemo(() => new Map(accounts.map(account => [account.id, account.name])), [accounts])
  const limit = 100 - extraCount
  const capacity = limit - selected.length
  const term = query.trim().toLocaleLowerCase('uk').replace(/^@/, '')
  const visible = item => (!term || [item.group.title, item.group.username, item.group.chat_id]
    .some(value => String(value ?? '').toLocaleLowerCase('uk').includes(term)))
    && (filter === 'all' || (filter === 'selected' ? chosen.has(item.group.chat_id)
      : filter === 'available' ? !item.reasons.length : item.reasons.length > 0))
  const lists = (data?.accounts ?? empty).map(account => ({
    ...account, name: names.get(account.account_id) ?? `Акаунт ${account.account_id}`,
    items: account.groups.map(row => ({ group: groups.get(row.chat_id), rights: row.rights }))
      .filter(item => item.group).map(item => ({ ...item, reasons: reasonsFor(item.group, item.rights) })).filter(visible),
  })).sort((a, b) => a.name.localeCompare(b.name, 'uk', { numeric: true }))
  const lost = (orphanIds ? orphans.data?.groups ?? empty : empty).filter(group => chosen.has(group.chat_id))
    .map(group => ({ group, rights: null, reasons: reasonsFor(group, null) })).filter(visible)
  // Єдиний список і результати пошуку типово розгорнуті.
  const unfolded = lists.length === 1 || Boolean(term) || filter !== 'all'
  const isOpen = key => flipped.has(key) !== unfolded
  const allOpen = lists.every(list => isOpen(list.account_id))
  const toggle = key => setFlipped(current => {
    const next = new Set(current)
    if (next.has(key)) next.delete(key)
    else next.add(key)
    return next
  })
  function onSelect(chatIds, on) {
    if (!on) {
      if (extraCount && chatIds.length > 1 && !window.confirm('Зняти вибір? Додаткові повідомлення, прив’язані до цих груп, буде також прибрано з чернетки.')) return
      setSelected(selected.filter(id => !chatIds.includes(id)))
    } else setSelected([...selected, ...chatIds.filter(id => !chosen.has(id)).slice(0, Math.max(0, capacity))])
  }
  const shared = { selected: chosen, capacity, onSelect, focus, setFocus, renderDetails: id => <GroupDetails chatId={id} request={request}
    revision={revision} perform={perform} accountIds={accountIds} mediaKind={mediaKind} busy={busy} /> }
  return <Block id="mailing-sources" title="Куди надсилати повідомлення" Icon={Hash} count={selected.length}
    actions={<ActionButton type="button" className={primary + ' mailing-icon-button'} disabled={Boolean(refreshReason)} disabledReason={refreshReason}
      onClick={onRefresh}><RefreshCw aria-hidden="true" className="mailing-inline-icon" />Оновити групи з Telegram</ActionButton>}>
    <div className="mailing-tree-tools">
      <div className="mailing-search"><Search aria-hidden="true" className="mailing-inline-icon" />
        <input className={input} type="search" aria-label="Пошук групи за назвою" placeholder="Пошук за назвою групи" maxLength={120}
          value={query} onChange={event => { setQuery(event.target.value); setFlipped(new Set()) }} /></div>
      <select className={input} aria-label="Показати групи" value={filter} onChange={event => { setFilter(event.target.value); setFlipped(new Set()) }}>
        {filters.map(([key, label]) => <option key={key} value={key}>{label}</option>)}
      </select>
    </div>
    <div className="mailing-list-tools">
      <span aria-live="polite">Вибрано {selected.length}, ліміт {limit}</span>
      {lists.length > 1 && <button type="button" className="mailing-text-action" onClick={() => setFlipped(allOpen === unfolded
        ? new Set(lists.map(list => list.account_id)) : new Set())}>{allOpen ? 'Згорнути всі' : 'Розгорнути всі'}</button>}
      <button type="button" className="mailing-text-action" onClick={onAdvanced}>Посилання й каталог</button>
    </div>
    {ids && <Feedback result={result} />}{orphanIds && <Feedback result={orphans} />}
    {!ids && <p className="mailing-state">Виберіть акаунти, щоб побачити їхні групи.</p>}
    {ids && !data && !result.error && <p className="mailing-state" role="status">Завантаження груп…</p>}
    <div className="mailing-tree">
      {lists.map(list => <AccountGroups key={list.account_id} {...shared} title={list.name} items={list.items}
        status={<AccountStatusBadge status={directory.statuses.get(list.account_id)} compact />}
        meta={list.synced_at ? ` · оновлено ${dateLabel(list.synced_at)}` : ' · ще не оновлювалося'}
        open={isOpen(list.account_id)} onOpen={() => toggle(list.account_id)} />)}
      {lost.length > 0 && <AccountGroups {...shared} orphan title="Поза вибраними акаунтами" items={lost} open={isOpen('lost')}
        onOpen={() => toggle('lost')} />}
    </div>
    {selected.length > 0 && <BulkApproval selected={selected} request={request} perform={perform} revision={revision} busy={busy} />}
  </Block>
}
