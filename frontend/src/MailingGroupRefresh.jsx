import { RefreshCw, Square } from 'lucide-react'
import ActionButton from './ActionButton'
import { refreshable } from './groupRefresh'
import { Badge } from './MailingLayout'
import { button, dateLabel, errors, primary } from './mailingData'

const reasons = {
  account_restricted: 'Діє обмеження акаунта: оновлення після його завершення',
  flood_wait: 'Telegram тимчасово обмежив читання (FloodWait): повторіть пізніше',
  disabled: 'Акаунт вимкнено', disconnected: 'Акаунт не підключено',
}
const failure = result => result.error ?? reasons[result.reason] ?? errors[result.reason] ?? 'Не вдалося прочитати діалоги'

export function GroupRefreshButton({ accounts, refresh, busy, busyReason }) {
  const count = accounts.filter(refreshable).length
  const reason = busy ? busyReason : refresh.state?.running ? 'Оновлення вже триває.' : !count ? 'Немає підключених акаунтів.' : null
  return <ActionButton type="button" className={primary + ' mailing-icon-button'} disabled={Boolean(reason)} disabledReason={reason}
    onClick={refresh.run}><RefreshCw aria-hidden="true" className="mailing-inline-icon" />Оновити групи всіх акаунтів</ActionButton>
}

/** Хід оновлення й збережені списки: кількість груп і час останнього оновлення кожного акаунта. */
export function GroupRefreshPanel({ accounts, counts, refresh }) {
  const { state } = refresh
  const rows = [...accounts].sort((a, b) => a.name.localeCompare(b.name, 'uk', { numeric: true }))
  const failed = state ? Object.values(state.results).filter(result => !result.synced).length : 0
  return <details className="mailing-subpanel mailing-refresh" open={state ? true : undefined}>
    <summary>Групи всіх акаунтів ({accounts.length})</summary>
    {state && <div className="mailing-refresh-head" role="status" aria-live="polite">
      <strong>Перевірено {state.done} із {state.total}</strong>
      {state.running && <span>Зараз: {accounts.find(account => account.id === state.current)?.name ?? '—'}</span>}
      {!state.running && <span>{state.stopped ? 'Оновлення зупинено.' : 'Оновлення завершено.'} Успішно: {state.done - failed}
        {failed > 0 && ` · з помилками: ${failed}`}</span>}
      {state.running && <ActionButton type="button" className={button + ' mailing-icon-button'} onClick={refresh.stop}>
        <Square aria-hidden="true" className="mailing-inline-icon" />Зупинити оновлення</ActionButton>}
    </div>}
    {state && <progress className="mailing-progress" aria-label="Прогрес оновлення груп" value={state.done} max={state.total} />}
    <div className="mailing-scroll mailing-scroll-tall"><table className="mailing-stats-table">
      <thead><tr>{['Акаунт', 'Груп', 'Останнє оновлення', 'Результат'].map(label => <th key={label} scope="col">{label}</th>)}</tr></thead>
      <tbody>{rows.map(account => {
        const stored = counts?.[account.id]
        const result = state?.results[account.id]
        return <tr key={account.id} data-refresh-account={account.id}>
          <td>{account.name}</td>
          <td>{stored ? stored.groups : 0}</td>
          <td className="whitespace-nowrap">{stored?.synced_at ? dateLabel(stored.synced_at) : 'Ще не оновлювалося'}</td>
          <td>{!refreshable(account) ? <span className="mailing-neutral">Не підключено</span>
            : result ? result.synced ? <Badge tone="clear">Оновлено</Badge> : <span className="mailing-tone" data-tone="error">{failure(result)}</span>
              : state?.current === account.id ? <Badge tone="wait">Перевіряється…</Badge>
                : state?.running ? <span className="mailing-neutral">У черзі</span> : '—'}</td>
        </tr>
      })}</tbody>
    </table></div>
  </details>
}
