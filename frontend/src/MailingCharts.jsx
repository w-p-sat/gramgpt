import { useState } from 'react'
import { Bar, BarChart, CartesianGrid, Cell, Line, LineChart, Pie, PieChart, Rectangle, ResponsiveContainer, Tooltip, XAxis, YAxis } from 'recharts'
import { ChartColumn, Table2 } from 'lucide-react'
import { dateLabel, errors, materialFormats } from './mailingData'

// Колір закріплено за результатом, а не за його місцем у графіку: фільтри його не змінюють.
const outcomes = {
  published: ['Успішні', '#81D8D0'], failed: ['Невдалі', '#f87171'], review: ['Потребують звірки', '#facc15'],
  skipped: ['Пропущені', '#9ca3af'], cancelled: ['Скасовані', '#6b7280'],
}
const surface = '#10191c'
const line = '#26383b'
const ink = '#a9babc'
const attempts = ['published', 'failed', 'review']
const results = Object.keys(outcomes)
const axis = { stroke: ink, fontSize: 11, tickLine: false, axisLine: { stroke: line } }
const used = (rows, keys) => keys.filter(key => rows.some(row => row[key] > 0))
const shortDay = value => value.slice(5).split('-').reverse().join('.')
const fullDay = value => value.split('-').reverse().join('.')
const hourLabel = value => `${String(value).padStart(2, '0')}:00`
const percent = value => value == null ? '—' : `${value.toLocaleString('uk-UA')}%`
const reasonTitle = value => value ? errors[value] ?? value : 'Причину не збережено'
const cut = (value, size) => value.length > size ? value.slice(0, size - 1).trimEnd() + '…' : value

function Tip({ active, payload, title, rows }) {
  const row = payload?.[0]?.payload
  if (!active || !row) return null
  return <div className="mailing-chart-tip"><p>{title(row)}</p>
    {rows(row).map(([label, value, color]) => <div key={label}>
      {color && <i style={{ background: color }} />}<strong>{value}</strong><span>{label}</span></div>)}</div>
}

const allCounts = keys => row => keys.map(key => [outcomes[key][0], row[key], outcomes[key][1]])
const counts = keys => row => allCounts(keys.filter(key => row[key] > 0))(row)

/** Картка графіка: легенда, графік із підказками та ті самі дані таблицею. */
function ChartCard({ id, title, legend = [], head, rows, note, children }) {
  const [table, setTable] = useState(false)
  return <section className="mailing-card mailing-chart" data-chart={id}>
    <header className="mailing-card-header"><h3 className="mailing-subheading">{title}</h3>
      {rows.length > 0 && <button type="button" className="mailing-chart-switch" aria-pressed={table}
        aria-label={`${table ? 'Показати графіком' : 'Показати таблицею'}: ${title}`} title={table ? 'Показати графіком' : 'Показати таблицею'}
        onClick={() => setTable(!table)}>{table ? <ChartColumn aria-hidden="true" /> : <Table2 aria-hidden="true" />}</button>}</header>
    <div className="mailing-card-body">
      {!rows.length ? <p className="mailing-chart-empty">Недостатньо даних</p> : table
        ? <div className="mailing-chart-body mailing-chart-scroll"><table className="mailing-stats-table">
          <thead><tr>{head.map(label => <th key={label} scope="col">{label}</th>)}</tr></thead>
          <tbody>{rows.map(([key, ...cells]) => <tr key={key}>{cells.map((cell, index) => <td key={head[index]}>{cell}</td>)}</tr>)}</tbody>
        </table></div>
        : <>{children}{legend.length > 0 && <ul className="mailing-chart-legend">{legend.map(key => <li key={key}>
          <i style={{ background: outcomes[key][1] }} />{outcomes[key][0]}</li>)}</ul>}</>}
      {note && rows.length > 0 && <p className="mailing-state">{note}</p>}
    </div>
  </section>
}

function Outcomes({ totals }) {
  const rows = results.map(key => ({ key, count: totals[key] })).filter(row => row.count)
  const total = rows.reduce((sum, row) => sum + row.count, 0)
  const share = count => percent(Math.round(count * 1000 / total) / 10)
  return <ChartCard id="outcomes" title="Результати завдань" head={['Результат', 'Завдань', 'Частка']}
    rows={rows.map(row => [row.key, outcomes[row.key][0], row.count, share(row.count)])}>
    <div className="mailing-donut">
      <div className="mailing-donut-plot">
        <p><strong>{total}</strong>оброблено</p>
        <ResponsiveContainer width="100%" height="100%"><PieChart>
          <Pie data={rows} dataKey="count" nameKey="key" innerRadius="66%" outerRadius="96%" startAngle={90} endAngle={-270}
            stroke={surface} strokeWidth={rows.length > 1 ? 2 : 0} isAnimationActive={false}>
            {rows.map(row => <Cell key={row.key} fill={outcomes[row.key][1]} />)}
          </Pie>
          <Tooltip wrapperStyle={{ zIndex: 5 }} content={<Tip title={row => outcomes[row.key][0]}
            rows={row => [['завдань', row.count, outcomes[row.key][1]], ['від оброблених', share(row.count)]]} />} />
        </PieChart></ResponsiveContainer>
      </div>
      <ul className="mailing-chart-legend mailing-donut-legend">{rows.map(row => <li key={row.key}>
        <i style={{ background: outcomes[row.key][1] }} />{outcomes[row.key][0]}<strong>{row.count}</strong><span>{share(row.count)}</span></li>)}</ul>
    </div>
  </ChartCard>
}

function Days({ days }) {
  const keys = used(days, attempts)
  return <ChartCard id="days" title="Публікації за днями" legend={keys} head={['День', ...attempts.map(key => outcomes[key][0])]}
    rows={days.map(row => [row.day, fullDay(row.day), ...attempts.map(key => row[key])])}>
    <div className="mailing-chart-body"><ResponsiveContainer width="100%" height="100%">
      <LineChart data={days} margin={{ top: 8, right: 16, bottom: 0, left: 0 }}>
        <CartesianGrid stroke={line} vertical={false} />
        <XAxis dataKey="day" tickFormatter={shortDay} minTickGap={18} {...axis} />
        <YAxis allowDecimals={false} width={32} {...axis} axisLine={false} />
        <Tooltip cursor={{ stroke: ink }} content={<Tip title={row => fullDay(row.day)} rows={allCounts(keys)} />} />
        {[...keys].reverse().map(key => <Line key={key} dataKey={key} stroke={outcomes[key][1]} strokeWidth={2} strokeLinecap="round"
          dot={days.length <= 14 ? { r: 4, fill: outcomes[key][1], stroke: surface, strokeWidth: 2 } : false}
          activeDot={{ r: 5, stroke: surface, strokeWidth: 2 }} isAnimationActive={false} />)}
      </LineChart>
    </ResponsiveContainer></div>
  </ChartCard>
}

/** Сегмент стовпчика: проміжок у колір поверхні, заокруглення лише на кінці даних. */
function segment(key, keys, vertical, label) {
  return function Segment({ x, y, width, height, payload }) {
    if (!payload[key]) return null
    const last = keys.findLast(item => payload[item] > 0) === key
    return <g><Rectangle x={x} y={y} width={width} height={height} fill={outcomes[key][1]} stroke={surface} strokeWidth={keys.length > 1 ? 1 : 0}
      radius={!last ? 0 : vertical ? [4, 4, 0, 0] : [0, 4, 4, 0]} />
    {last && label && <text x={x + width + 6} y={y + height / 2} dy=".35em" fontSize={11} fill="#f1f5fa">{label(payload)}</text>}</g>
  }
}

function Hours({ hours }) {
  const keys = used(hours, attempts)
  return <ChartCard id="hours" title="Публікації за годинами" legend={keys} note="Київський час." head={['Година', ...attempts.map(key => outcomes[key][0])]}
    rows={hours.map(row => [row.hour, hourLabel(row.hour), ...attempts.map(key => row[key])])}>
    <div className="mailing-chart-body"><ResponsiveContainer width="100%" height="100%">
      <BarChart data={hours} margin={{ top: 8, right: 16, bottom: 0, left: 0 }}>
        <CartesianGrid stroke={line} vertical={false} />
        <XAxis dataKey="hour" tickFormatter={hourLabel} minTickGap={10} {...axis} />
        <YAxis allowDecimals={false} width={32} {...axis} axisLine={false} />
        <Tooltip cursor={{ fill: '#ffffff0a' }} content={<Tip title={row => `${hourLabel(row.hour)}–${hourLabel((row.hour + 1) % 24)}`} rows={allCounts(keys)} />} />
        {keys.map(key => <Bar key={key} dataKey={key} stackId="all" fill={outcomes[key][1]} maxBarSize={24} shape={segment(key, keys, true)} isAnimationActive={false} />)}
      </BarChart>
    </ResponsiveContainer></div>
  </ChartCard>
}

function RowTick({ x, y, payload, titles, size }) {
  const title = titles[payload.value] ?? ''
  return <text x={x} y={y} dy=".35em" textAnchor="end" fontSize={11} fill={ink}>{cut(title, size)}<title>{title}</title></text>
}

/** Горизонтальні стовпчики результатів: акаунти, групи, матеріали або причини. */
function Ranked({ id, title, first, rows, total, keys = results, tipRows }) {
  const data = rows.filter(row => keys.some(key => row[key] > 0)).map((row, index) => ({ ...row, index }))
  const shown = used(data, keys)
  const titles = data.map(row => row.title)
  // Підписи займають близько третини ширини графіка: так видно і назву, і стовпчик.
  const [label, setLabel] = useState(130)
  return <ChartCard id={id} title={title} legend={shown} head={[first, ...shown.map(key => outcomes[key][0])]}
    note={total > rows.length ? `Показано ${rows.length} найбільших із ${total}.` : null}
    rows={data.map(row => [row.id ?? 'none', row.title, ...shown.map(key => row[key])])}>
    <div className="mailing-chart-body mailing-chart-scroll"><div style={{ height: data.length * 28 + 12 }}>
      <ResponsiveContainer width="100%" height="100%" onResize={width => setLabel(Math.round(Math.min(210, Math.max(100, width * .36))))}>
        <BarChart data={data} layout="vertical" margin={{ top: 4, right: 40, bottom: 4, left: 0 }}>
          <XAxis type="number" hide domain={[0, 'dataMax']} />
          <YAxis type="category" dataKey="index" width={label} interval={0} tickLine={false} axisLine={{ stroke: line }} tick={<RowTick titles={titles} size={Math.floor(label / 6.3)} />} />
          <Tooltip cursor={{ fill: '#ffffff0a' }} wrapperStyle={{ zIndex: 5 }} content={<Tip title={row => row.title}
            rows={row => [...counts(shown)(row), ...(tipRows?.(row) ?? [])]} />} />
          {shown.map(key => <Bar key={key} dataKey={key} stackId="all" fill={outcomes[key][1]} barSize={14} isAnimationActive={false}
            shape={segment(key, shown, false, row => shown.reduce((sum, item) => sum + row[item], 0))} />)}
        </BarChart>
      </ResponsiveContainer></div></div>
  </ChartCard>
}

function Campaigns({ runs }) {
  // Від давніших до новіших; тестові запуски та запуски без жодної спроби відсотка не мають.
  const data = runs.filter(run => run.success_rate != null).slice(0, 30).reverse()
  const runLabel = id => {
    const run = data.find(item => item.id === id)
    return run?.created_at ? `#${id} · ${new Date(run.created_at).toLocaleDateString('uk-UA', { day: '2-digit', month: '2-digit' })}` : `#${id}`
  }
  return <ChartCard id="campaigns" title="Результативність кампаній у часі" head={['Запуск', 'Кампанія', 'Початок', 'Успішність', 'Опубліковано', 'Спроб']}
    note="Частка успішних серед завершених спроб кожного реального запуску."
    rows={data.map(run => [run.id, `#${run.id}`, run.name, dateLabel(run.created_at), percent(run.success_rate), run.published,
      run.published + run.failed + run.review])}>
    <div className="mailing-chart-body"><ResponsiveContainer width="100%" height="100%">
      <BarChart data={data} margin={{ top: 18, right: 16, bottom: 0, left: 0 }}>
        <CartesianGrid stroke={line} vertical={false} />
        <XAxis dataKey="id" tickFormatter={runLabel} minTickGap={8} {...axis} />
        <YAxis domain={[0, 100]} ticks={[0, 25, 50, 75, 100]} tickFormatter={value => `${value}%`} width={42} {...axis} axisLine={false} />
        <Tooltip cursor={{ fill: '#ffffff0a' }} content={<Tip title={run => `#${run.id} · ${run.name} · ${dateLabel(run.created_at)}`}
          rows={run => [['успішність', percent(run.success_rate)], ...counts(attempts)(run)]} />} />
        <Bar dataKey="success_rate" fill={outcomes.published[1]} radius={[4, 4, 0, 0]} maxBarSize={24} isAnimationActive={false}
          label={data.length <= 12 ? { position: 'top', fill: '#f1f5fa', fontSize: 11, formatter: percent } : false} />
      </BarChart>
    </ResponsiveContainer></div>
  </ChartCard>
}

export default function MailingCharts({ data, accountName, groupName, materialName }) {
  const named = (rows, name) => rows.map(row => ({ ...row, title: name(row) }))
  const rate = row => row.success_rate == null ? [] : [['успішність', percent(row.success_rate)]]
  return <div className="mailing-chart-grid">
    <Outcomes totals={data.totals} />
    <Days days={data.days} />
    <Hours hours={data.hours} />
    <Ranked id="accounts" title="Результати за акаунтами" first="Акаунт" total={data.accounts.total}
      rows={named(data.accounts.rows, accountName)} tipRows={rate} />
    <Ranked id="groups" title="Результати за групами" first="Група" total={data.groups.total}
      rows={named(data.groups.rows, groupName)} tipRows={rate} />
    <Ranked id="materials" title="Використання текстів і матеріалів" first="Матеріал" total={data.materials.total}
      rows={named(data.materials.rows, materialName)}
      tipRows={row => [...rate(row), ...(row.format ? [['формат', materialFormats[row.format] ?? row.format]] : [])]} />
    <Ranked id="failures" title="Причини невдалих публікацій" first="Причина" keys={['failed']}
      rows={data.failure_reasons.map(item => ({ id: item.reason, title: reasonTitle(item.reason), failed: item.count }))} />
    <Campaigns runs={data.runs} />
  </div>
}
