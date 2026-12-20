import ActionButton from './ActionButton'
import { dateLabel } from './mailingData'
import { why } from './uiState'
import { Field, HealthList, StatusPill } from './parserUi'

const busyReason = 'Недоступно: виконується інша операція, зачекайте.'

export default function ParserOverview({ presets, activePreset, onApply, onEdit, sources, onToggle, pickers, controls, onControl,
  busy, period, onPeriod, cards, processes, overall, onOpen, alerts, floods }) {
  return <>
    <div className="group-search-head">
      <div className="group-search-row"><strong>Стан парсера</strong><StatusPill status={overall.status} tone={overall.tone} />
        {overall.reason && <span>{overall.reason}{overall.until && ` · до ${dateLabel(overall.until)}`}</span>}</div>
      <div className="group-search-row">
        <label className="group-search-inline">Активний пресет<select value={activePreset ?? 0} disabled={busy}
          onChange={event => onApply(Number(event.target.value))}>
          {!activePreset && <option value={0}>Пресет не застосовано</option>}
          {presets.map(item => <option key={item.id} value={item.id}>{item.name}</option>)}
        </select></label>
        <ActionButton type="button" onClick={() => onEdit(activePreset)}>Редагувати пресет</ActionButton>
      </div>
    </div>
    <div className="group-search-launch">
      <section aria-label="Джерела наступного запуску">
        <h3>Джерела наступного запуску</h3>
        <div className="group-search-row">{sources.map(source => <label key={source.key} className="group-search-toggle"
          data-on={source.checked && !source.reason} title={source.reason ?? undefined}>
          <input type="checkbox" role="switch" checked={source.checked && !source.reason} disabled={Boolean(source.reason)}
            onChange={event => onToggle(source.key, event.target.checked)} />{source.label}
          {source.reason && <small>{source.reason}</small>}
        </label>)}</div>
      </section>
      <section aria-label="Акаунти парсера груп">
        <h3>Акаунти</h3>
        <div className="group-search-row">{pickers.map(item => <ActionButton key={item.key} type="button" disabled={!item.ready}
          disabledReason="Налаштування акаунтів ще завантажуються." onClick={item.open}>{item.label}</ActionButton>)}
          {pickers.map(item => <small key={item.key}>{item.note}</small>)}</div>
      </section>
    </div>
    <div className="group-search-row group-search-controls" role="group" aria-label="Керування парсером">
      {controls.map(({ action, label, reason }) => <ActionButton key={action} type="button"
        className={action === 'start' ? 'group-search-primary' : undefined} disabled={busy || Boolean(reason)}
        disabledReason={why([[busy, busyReason], [reason, reason]])} onClick={() => onControl(action)}>{label}</ActionButton>)}
    </div>
    <div className="group-search-cards">
      {cards.map(card => <div key={card.label}><span>{card.label}</span><strong>{card.value}</strong><small>{card.note}</small></div>)}
    </div>
    <Field label="Період статистики"><select value={period} onChange={event => onPeriod(event.target.value)}>
      <option value="today">Сьогодні</option><option value="24h">Останні 24 години</option><option value="all">Увесь період</option>
    </select></Field>
    <section aria-label="Поточні процеси">
      <h3>Поточні процеси</h3>
      <div className="group-search-table"><table>
        <thead><tr><th>Процес</th><th>Стан</th><th>Прогрес</th><th>Причина очікування</th><th>Налаштування</th></tr></thead>
        <tbody>{processes.map(item => <tr key={item.key} data-process={item.key}>
          <th scope="row">{item.name}</th><td><StatusPill status={item.status} tone={item.tone} /></td><td>{item.progress}</td>
          <td>{item.reason ?? '—'}{item.until && <small className="block">до {dateLabel(item.until)}</small>}</td>
          <td><ActionButton type="button" aria-label={`Налаштування: ${item.name}`} onClick={() => onOpen(item.key)}>Відкрити</ActionButton></td>
        </tr>)}</tbody>
      </table></div>
    </section>
    {floods.length > 0 && <section aria-label="Обмеження Telegram"><h3>Обмеження Telegram</h3>
      <ul className="group-search-health">{floods.map(row => <li key={`${row.account_id}:${row.method}`} data-level="warning">
        <strong>{row.account_name ?? `Акаунт №${row.account_id}`}</strong> · {row.method ?? 'операція невідома'} · до {dateLabel(row.until)}
        <div><small>{{
          individual: 'Обмежено лише цей акаунт: інші акаунти після обмеження виконали ту саму операцію. Решта парсера працює.',
          shared: 'Обмежено кілька акаунтів майже одночасно, тому весь Telegram-пошук на паузі.',
          unknown: 'Поширення обмеження не підтверджено, тому весь Telegram-пошук на захисній паузі.',
        }[row.scope]}</small></div></li>)}</ul></section>}
    {alerts.length > 0 && <section aria-label="Важливі повідомлення"><h3>Важливі повідомлення</h3><HealthList items={alerts} /></section>}
  </>
}
