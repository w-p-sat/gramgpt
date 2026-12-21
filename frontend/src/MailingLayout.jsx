import { useState } from 'react'

/** Значок стану: clear — Тіффані, wait — жовтий, error — червоний, unknown — сірий. */
export function Badge({ tone, children, title }) {
  return <span className="mailing-badge mailing-tone" data-tone={tone} title={title}>{children}</span>
}

export function Section({ title, Icon, children }) {
  return <section className="mailing-card">
    <header className="mailing-card-header"><h2 className="mailing-heading">{Icon && <Icon aria-hidden="true" />}{title}</h2></header>
    {children && <div className="mailing-card-body">{children}</div>}
  </section>
}

/** Основний блок вкладки: заголовок зі значком, лічильник і дії праворуч. */
export function Block({ id, title, Icon, count, actions, children }) {
  return <section id={id} className="mailing-card">
    <header className="mailing-card-header">
      <h2 className="mailing-heading"><Icon aria-hidden="true" />{title}
        {count != null && <span className="mailing-count">{count}</span>}</h2>
      {actions && <div className="mailing-head-actions">{actions}</div>}
    </header>
    <div className="mailing-card-body">{children}</div>
  </section>
}

export function Fold({ id, title, Icon, children, defaultOpen = false }) {
  const [opened, setOpened] = useState(defaultOpen)
  return <details id={id} className="mailing-card mailing-fold" open={defaultOpen || undefined}
    onToggle={event => {
      if (!event.currentTarget.open) return
      setOpened(true)
      // Відкритий вкладений блок (зокрема в «Додаткових налаштуваннях») завжди видно.
      const parent = event.currentTarget.parentElement?.closest('details')
      if (parent && !parent.open) parent.open = true
    }}>
    <summary className="mailing-card-header"><span className="mailing-heading">{Icon && <Icon aria-hidden="true" />}{title}</span></summary>
    {opened && <div className="mailing-card-body">{children}</div>}
  </details>
}

export function Metrics({ items }) {
  return <dl className="mailing-metrics">
    {items.map(([label, value]) => <div key={label}><dt>{label}</dt><dd>{value}</dd></div>)}
  </dl>
}
