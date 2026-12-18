import { useCallback, useEffect, useMemo, useState } from 'react'
import ActionButton from './ActionButton'
import { failedAction } from './buttonActions'
import { Badge, Card, Empty, Spinner } from './OpsUi'
import { ProfileSync } from './PrimingUi'
import { opsRequest } from './operationsData'
import { smartTime } from './primingData'
import './priming.css'

// Налаштування: профілі акаунтів і необов'язкове підтвердження сторонніх отримувачів праймінгу.
// Власні підключені акаунти розпізнаються автоматично — для них тут нічого робити не потрібно.

const tokenResults = { verified: 'підтверджено', expired: 'посилання прострочене', username_mismatch: 'username не збігається' }

function RecipientVerification({ request }) {
  const [info, setInfo] = useState(null)
  const [rows, setRows] = useState(null)
  const [username, setUsername] = useState('')
  const [link, setLink] = useState(null)
  const [checkResult, setCheckResult] = useState('')
  const [version, setVersion] = useState(0)
  const refresh = useCallback(() => setVersion(value => value + 1), [])
  useEffect(() => { request('priming/batch/info').then(setInfo, () => setInfo({})) }, [request])
  useEffect(() => {
    const run = { live: true }
    request('priming/batch/recipients').then(next => { if (run.live) setRows(next) }, () => { if (run.live) setRows([]) })
    return () => { run.live = false }
  }, [request, version])
  const call = handler => async () => {
    try { await handler(); refresh(); return null } catch (failure) { return failedAction(failure) }
  }
  return <Card title="Праймінг: підтвердження отримувачів"
    subtitle="Власні підключені акаунти GramGPT розпізнаються автоматично під час запуску: їхні Telegram ID і username читаються з їхніх власних сесій. Довільний введений username ніколи не вважається підтвердженим.">
    <div className="ops-stack">
      <h4 className="pr-subhead">Сторонні отримувачі через бота перевірки (необов’язково)</h4>
      {info === null ? <Spinner /> : info.bot_configured ? <>
        <p className="ops-help">Власник username відкриває разове посилання у своєму Telegram і натискає «Start» у боті @{info.bot_username}.</p>
        <div className="ops-row" style={{ flexWrap: 'nowrap' }}>
          <input className="ops-input" aria-label="Username для підтвердження" placeholder="@username" value={username}
            onChange={event => setUsername(event.target.value)} />
          <ActionButton type="button" className="ops-btn" disabled={!username.trim()} disabledReason="Вкажіть username."
            onClick={async () => {
              try { setLink(await request('priming/batch/recipients/tokens', 'POST', { username })); setUsername(''); return null }
              catch (failure) { return failedAction(failure) }
            }}>Створити посилання</ActionButton>
        </div>
        {link && <div className="ops-alert" data-tone="ok"><p>
          Надішліть власнику @{link.username} посилання:<br /><a className="pr-link" href={link.link} target="_blank" rel="noreferrer">{link.link}</a>
          <br /><span className="ops-help">Посилання одноразове й діє до {smartTime(link.expires_at)}.</span>
        </p></div>}
        <div className="ops-row">
          <ActionButton type="button" className="ops-btn ops-btn-small" onClick={async () => {
            try {
              const result = await request('priming/batch/recipients/tokens/check', 'POST')
              setCheckResult(result.results.length ? result.results.map(row => `@${row.username}: ${tokenResults[row.result] ?? row.result}`).join('; ')
                : 'Нових звернень до бота немає.')
              refresh()
              return null
            } catch (failure) { return failedAction(failure) }
          }}>Перевірити звернення до бота</ActionButton>
          {checkResult && <span className="ops-help" role="status">{checkResult}</span>}
        </div>
      </> : <div className="ops-alert"><p>
        Бот перевірки не налаштовано — це необов’язково: власні підключені акаунти підтверджуються автоматично.
        Щоб підтверджувати сторонніх отримувачів, задайте змінні середовища <code>PRIMING_VERIFY_BOT_TOKEN</code> і
        {' '}<code>PRIMING_VERIFY_BOT_USERNAME</code> перед запуском GramGPT.
      </p></div>}
      <h4 className="pr-subhead">Підтверджені отримувачі</h4>
      {rows === null ? <Spinner /> : rows.length ? <div className="ops-table-wrap" style={{ maxHeight: 360 }}>
        <table className="ops-table" aria-label="Підтверджені отримувачі">
          <thead><tr><th>Username</th><th>Telegram ID</th><th>Спосіб</th><th>Стан</th><th>Підтверджено</th><th>Дії</th></tr></thead>
          <tbody>{rows.map(row => <tr key={row.id}>
            <td>{row.username ? `@${row.username}` : <span className="ops-help">— (username змінився)</span>}</td>
            <td className="ops-mono">{row.telegram_user_id}</td>
            <td>{row.method === 'account' ? `Власний акаунт${row.label ? ` · ${row.label}` : ''}` : 'Бот перевірки'}</td>
            <td>{row.active ? <Badge tone="ok">Чинне</Badge> : <Badge tone="muted">{row.revoked_at ? 'Відкликано' : 'Неактивне'}</Badge>}</td>
            <td>{smartTime(row.verified_at)}</td>
            <td><div className="ops-row">
              {row.active && <ActionButton type="button" className="ops-btn ops-btn-small"
                onClick={call(() => request(`priming/batch/recipients/${row.id}/revoke`, 'POST'))}>Відкликати</ActionButton>}
              <ActionButton type="button" className="ops-btn ops-btn-small ops-btn-danger" onClick={async () => {
                if (!window.confirm(`Видалити запис${row.username ? ` @${row.username}` : ''}?`)) return null
                return call(() => request(`priming/batch/recipients/${row.id}`, 'DELETE'))()
              }}>Видалити</ActionButton>
            </div></td>
          </tr>)}</tbody>
        </table>
      </div> : <Empty title="Записів ще немає">Власні акаунти з’являться тут після першого запуску або оновлення профілів.</Empty>}
      <p className="ops-help">Відкликаний власний акаунт не розпізнається автоматично, доки його запис не видалено.</p>
    </div>
  </Card>
}

export default function SettingsPage({ apiUrl }) {
  const request = useMemo(() => opsRequest(apiUrl), [apiUrl])
  const [version, setVersion] = useState(0)
  return <section className="ops pr pr-page pr-settings" aria-label="Налаштування">
    <Card title="Профілі акаунтів" subtitle="Username підключених акаунтів зчитується з їхніх власних сесій (лише читання профілю, по одному акаунту). Акаунт без публічного username лишається видимим у списках за назвою та ID.">
      <ProfileSync request={request} onDone={() => setVersion(value => value + 1)} />
    </Card>
    <RecipientVerification key={version} request={request} />
  </section>
}
