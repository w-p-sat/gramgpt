import ActionButton from './ActionButton'
import { failedAction } from './buttonActions'
import { useEffect, useState } from 'react'
import { dateLabel } from './mailingData'
import { commonReasons, eventLabels, itemStatusLabels, jobStatusLabels } from './operationsData'

export function JobControls({ request, base, job, reload, allowResume = true }) {
  if (!job) return null
  const act = action => async () => {
    try { await request(`${base}/jobs/${job.id}/${action}`, 'POST'); await reload() }
    catch (error) { return failedAction(error) }
  }
  return <div className="account-bar">
    <strong role="status">№{job.id} · {jobStatusLabels[job.status] ?? job.status}{job.reason ? ` · ${commonReasons[job.reason] ?? job.reason}` : ''}</strong>
    <ActionButton type="button" disabled={!['previewing', 'running'].includes(job.status)}
      disabledReason="Призупинити можна лише виконуване завдання." onClick={act('pause')}>Призупинити</ActionButton>
    {allowResume && <ActionButton type="button" disabled={!['paused', 'interrupted'].includes(job.status) || job.active}
      disabledReason="Продовжити можна лише призупинене або перерване завдання." onClick={act('resume')}>Продовжити</ActionButton>}
    <ActionButton type="button" disabled={['completed', 'stopped', 'failed'].includes(job.status)}
      disabledReason="Завдання вже завершено." onClick={act('stop')}>Зупинити</ActionButton>
    <span className="account-muted">{Object.entries(job.counts ?? {}).map(([key, value]) => `${itemStatusLabels[key] ?? key}: ${value}`).join(' · ')}</span>
  </div>
}

export function JobLog({ events, extra = {} }) {
  if (!events?.length) return <p className="account-muted">Записів журналу ще немає.</p>
  return <ul className="account-muted">{events.map(event => <li key={event.id}>{dateLabel(event.at)} · {extra[event.kind] ?? eventLabels[event.kind] ?? event.kind}
    {event.detail?.reason ? ` · ${commonReasons[event.detail.reason] ?? extra[event.detail.reason] ?? event.detail.reason}` : ''}
    {event.detail?.items !== undefined ? ` · елементів: ${event.detail.items}` : ''}</li>)}</ul>
}

export function JobList({ request, base, current, onOpen, revision }) {
  const [jobs, setJobs] = useState([])
  useEffect(() => {
    let live = true
    request(`${base}/jobs?limit=20`).then(rows => { if (live) setJobs(rows) }).catch(() => {})
    return () => { live = false }
  }, [request, base, revision, current])
  if (!jobs.length) return <p className="account-muted">Завдань ще немає.</p>
  return <ul>{jobs.map(job => <li key={job.id}>
    <ActionButton type="button" className="account-link" aria-pressed={job.id === current} onClick={() => onOpen(job.id)}>
      №{job.id} · {job.title} · {jobStatusLabels[job.status] ?? job.status} · {dateLabel(job.created_at)}</ActionButton>
  </li>)}</ul>
}
