// Значок антиспам-статусу і вибір папки акаунтів: спільні для всіх модулів.
import { statusDetails, statusIcons, statusText } from './accountStatus'

export function AccountStatusBadge({ status, compact = false }) {
  const tone = status?.tone ?? 'grey'
  return <span className="ui-account-status" data-tone={tone} data-status={status?.status ?? 'unchecked'}
    title={statusDetails(status)}>
    <span aria-hidden="true">{statusIcons[tone]}</span>{compact && status?.status === 'clear' ? 'Без обмежень' : statusText(status)}
  </span>
}

export function FolderSelect({ value, onChange, directory, label = 'Папка', className }) {
  const known = value === 'all' || value === 'none' || directory.folders.some(folder => String(folder.id) === String(value))
  return <label className={className}>{label}<select value={known ? value : 'all'} onChange={event => onChange(event.target.value)}>
    <option value="all">Усі акаунти ({directory.total})</option>
    <option value="none">Без папки ({directory.unfiled})</option>
    {directory.folders.map(folder => <option key={folder.id} value={String(folder.id)}>{folder.name} ({folder.count})</option>)}
  </select></label>
}
