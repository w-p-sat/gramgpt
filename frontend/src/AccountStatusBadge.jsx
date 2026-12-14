// Значок антиспам-статусу і вибір папки акаунтів: спільні для всіх модулів.
import {
  antispamReasons, antispamSources, checkedText, dateTime, statusDetails, statusIcons, statusText,
} from './accountStatus'

/** Значок статусу. details — рядок з моментом перевірки Telegram, джерелом, датою завершення й причиною. */
export function AccountStatusBadge({ status, compact = false, details = false }) {
  const tone = status?.tone ?? 'grey'
  const badge = <span className="ui-account-status" data-tone={tone} data-status={status?.status ?? 'unchecked'}
    title={statusDetails(status)}>
    <span aria-hidden="true">{statusIcons[tone]}</span>{compact && status?.status === 'clear' ? 'Без обмежень' : statusText(status)}
  </span>
  if (!details) return badge
  const antispam = status?.antispam ?? {}
  const facts = [checkedText(status)]
  if (antispam.source && antispam.checked_at) facts.push(`джерело: ${antispamSources[antispam.source] ?? antispam.source}`)
  if (antispam.until) facts.push(`до ${dateTime(antispam.until)}`)
  else if (antispam.state === 'spam_block') facts.push('дату завершення не вказано')
  if (antispam.reason) facts.push(`причина: ${antispamReasons[antispam.reason] ?? antispam.reason}`)
  return <span className="ui-account-status-details">
    {badge}
    <span className="ui-account-status-facts" data-account-checked={antispam.checked_at ?? ''}>{facts.join(' · ')}</span>
  </span>
}

/** Стан потоку статусів: наживо чи показано останній отриманий стан. */
export function StatusLiveNote({ directory }) {
  const at = directory.receivedAt ? new Date(directory.receivedAt).toLocaleTimeString('uk-UA') : '—'
  return <p className="ui-status-live" role="status" data-live={directory.live ? 'true' : 'false'}>
    {directory.live
      ? `Статуси оновлюються наживо · останні дані від сервера о ${at}`
      : `Немає з’єднання з сервером статусів — повторне підключення… Показано стан на ${at}`}
    {' '}Час біля акаунта — момент фактичної перевірки Telegram, а не оновлення сторінки.
  </p>
}

export function FolderSelect({ value, onChange, directory, label = 'Папка', className }) {
  const known = value === 'all' || value === 'none' || directory.folders.some(folder => String(folder.id) === String(value))
  return <label className={className}>{label}<select value={known ? value : 'all'} onChange={event => onChange(event.target.value)}>
    <option value="all">Усі акаунти ({directory.total})</option>
    <option value="none">Без папки ({directory.unfiled})</option>
    {directory.folders.map(folder => <option key={folder.id} value={String(folder.id)}>{folder.name} ({folder.count})</option>)}
  </select></label>
}
