import { why } from './uiState'
import ActionButton, { ActionForm } from './ActionButton'
import { failedAction, isFailedAction } from './buttonActions'
import { useEffect, useState } from 'react'
import { vacancyFormInput as inputClass } from './VacancyWorkflows'
import AccountPicker from './AccountPicker'
import { FieldError } from './StatusBadge'
import { undoableDelete } from './undo'
import { fieldProps, focusFirstInvalid, hasErrors, isPositiveInteger, summary, validate } from './validation'

const statuses = {
  new: 'Нове звернення', in_review: 'На розгляді', human_review: 'Передано людині',
  closed: 'Закрито', opted_out: 'Відмова від спілкування', deletion_requested: 'Запит на видалення',
}
const transitions = [
  ['review', 'Взяти на розгляд', ['new', 'human_review']],
  ['handoff', 'Передати людині', ['new', 'in_review']],
  ['close', 'Закрити діалог', ['new', 'in_review', 'human_review']],
  ['opt_out', 'Зафіксувати відмову', ['new', 'in_review', 'human_review', 'closed']],
  ['request_deletion', 'Зафіксувати запит на видалення', ['new', 'in_review', 'human_review', 'closed', 'opted_out']],
]
const buttonClass = 'rounded-lg border border-white/10 px-3 py-2 text-sm disabled:opacity-40'
const primaryClass = 'rounded-lg bg-[#a3ff12] px-3 py-2 text-sm font-semibold text-black disabled:opacity-40'

function sendJson(method, data) {
  return { method, headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(data) }
}

function exportJson(data) {
  const url = URL.createObjectURL(new Blob([JSON.stringify(data, null, 2)], { type: 'application/json' }))
  const link = document.createElement('a')
  link.href = url
  link.download = 'gramgpt-candidates.json'
  link.click()
  setTimeout(() => URL.revokeObjectURL(url), 0)
}

function CandidateIntake({ Section, accounts, sources, request, execute, busy }) {
  const [accountId, setAccountId] = useState(() => localStorage.getItem('gramgpt.inquiry.account') ?? '')
  const [picker, setPicker] = useState(false)
  const [sourceId, setSourceId] = useState('')
  const [messageId, setMessageId] = useState('')
  const [consent, setConsent] = useState(false)
  const selected = sources.find(item => String(item.telegram_user_id) === sourceId)

  const [touched, setTouched] = useState(false)
  const errors = validate([
    ['sourceId', !sourceId, 'Виберіть приватний чат кандидата.'],
    ['messageId', !isPositiveInteger(messageId, { max: 2147483647 }), 'Вкажіть ID вхідного повідомлення: ціле число від 1.'],
  ])
  const shown = touched ? errors : {}

  async function register(event) {
    event.preventDefault()
    setTouched(true)
    if (hasErrors(errors)) {
      focusFirstInvalid(event.currentTarget)
      return failedAction(summary(errors))
    }
    const result = await execute(() => request('candidate-inquiries', sendJson('POST', {
      account_id: Number(accountId), telegram_user_id: Number(sourceId),
      telegram_message_id: Number(messageId), consent_confirmed: consent,
    })), 'Звернення зареєстровано.')
    if (isFailedAction(result)) return result
    if (result) {
      setConsent(false)
      setMessageId('')
      setTouched(false)
    }
  }

  return <Section title="Вхідне звернення">
    <ActionForm className="grid gap-3 text-sm text-gray-300 sm:grid-cols-2" onSubmit={register} noValidate>
      <div className="grid gap-1">Акаунт звернення
        <ActionButton type="button" className={buttonClass} disabled={busy} onClick={() => setPicker(true)}>
          {accounts.find(item => String(item.id) === accountId)?.name ?? 'Вибрати акаунт'}
        </ActionButton>
        {picker && <AccountPicker accounts={accounts} single selected={accountId ? [Number(accountId)] : []}
          onClose={() => setPicker(false)} onConfirm={ids => {
            const value = String(ids[0] ?? '')
            localStorage.setItem('gramgpt.inquiry.account', value)
            setAccountId(value); setConsent(false)
          }} />}
      </div>
      <label className="grid gap-1">Приватний чат кандидата
        <select className={inputClass} value={sourceId} required disabled={busy} {...fieldProps(shown, 'sourceId', 'intake')}
          onChange={event => { setSourceId(event.target.value); setConsent(false) }}>
          <option value="">Виберіть чат</option>
          {sources.map(item => <option key={item.telegram_user_id} value={item.telegram_user_id}>{item.title}</option>)}
        </select>
        <FieldError errors={shown} field="sourceId" prefix="intake" />
      </label>
      {selected && <div className="flex flex-wrap gap-4 sm:col-span-2">
        <label className="flex items-center gap-2">
          <input type="checkbox" checked={selected.allowed} disabled={busy} className="accent-[#a3ff12]"
            onChange={event => execute(() => request(`candidate-inquiry-sources/${sourceId}`,
              sendJson('PUT', { allowed: event.target.checked })), 'Дозвіл реєстрації оновлено.')} />
          Дозвіл реєстрації
        </label>
        <label className="flex items-center gap-2">
          <input type="checkbox" checked={selected.ai_allowed} disabled={busy} className="accent-[#a3ff12]"
            onChange={event => execute(() => request(`chats/${sourceId}/permissions/ai_analysis`,
              sendJson('PUT', { allowed: event.target.checked })), 'Дозвіл AI-аналізу оновлено.')} />
          Дозвіл AI-аналізу
        </label>
      </div>}
      <label className="grid gap-1">ID вхідного повідомлення
        <input className={inputClass} type="number" min="1" max="2147483647" value={messageId} required disabled={busy}
          {...fieldProps(shown, 'messageId', 'intake')} onChange={event => setMessageId(event.target.value)} />
        <FieldError errors={shown} field="messageId" prefix="intake" />
      </label>
      <label className="flex items-center gap-2">
        <input type="checkbox" checked={consent} disabled={busy} className="accent-[#a3ff12]"
          onChange={event => setConsent(event.target.checked)} />
        Підтверджую добровільне звернення
      </label>
      <ActionButton className={primaryClass + ' w-fit'} type="submit" disabled={busy || !accountId || !consent || !selected?.allowed} disabledReason={why([[busy, 'Недоступно: виконується інша операція, зачекайте.'], [!accountId, 'Виберіть акаунт, який отримав звернення.'], [!selected, 'Виберіть приватний чат кандидата.'], [!selected?.allowed, 'Для цього чату вимкнено дозвіл реєстрації звернень.'], [!consent, 'Підтвердьте, що звернення добровільне.']])}>
        Зареєструвати звернення
      </ActionButton>
    </ActionForm>
  </Section>
}

function CandidateProfile({ Section, candidate, detail, request, execute, formatDate, busy, reveal, setReveal, remove, mailingDialogue }) {
  const [inquiryId, setInquiryId] = useState('')
  const [vacancyId, setVacancyId] = useState('')
  const [aiConsent, setAiConsent] = useState(false)
  const [preferencesExport, setPreferencesExport] = useState(false)
  const [deleteReady, setDeleteReady] = useState(false)
  const [mailingDraft, setMailingDraft] = useState(false)
  const base = `candidates/${candidate.id}`
  const currentStatus = detail?.dialog.status ?? candidate.status
  const canProcess = ['new', 'in_review'].includes(currentStatus)
  const protectedState = ['opted_out', 'deletion_requested'].includes(currentStatus)
  const inquiry = detail?.history.find(item => String(item.id) === inquiryId)
  const matching = detail && inquiry && detail.matches.inquiry_id === inquiry.id ? detail.matches.vacancies : []
  const selectedVacancy = matching.some(item => String(item.id) === vacancyId)

  async function exportCandidate() {
    const result = await execute(() => request('candidates/export', sendJson('POST', {
      candidate_ids: [candidate.id], include_preferences: preferencesExport, confirm: true,
    })), 'Експорт підготовлено.', false)
    if (isFailedAction(result)) return result
    if (result) exportJson(result)
  }

  return <div className="space-y-4">
    <Section title={`Кандидат #${candidate.id}`}>
      <div className="flex flex-wrap gap-3 text-sm text-gray-300">
        <strong>{statuses[currentStatus]}</strong><span>Зберігається до {formatDate(candidate.expires_at)}</span>
      </div>
      <div className="flex flex-wrap gap-2">
        {transitions.filter(([, , from]) => from.includes(currentStatus)).map(([key, label]) => (
          <ActionButton className={buttonClass} key={key} type="button" disabled={busy} onClick={() => execute(
            () => request(`${base}/dialog`, sendJson('POST', { action: key })), 'Стан діалогу оновлено.',
          )}>{label}</ActionButton>
        ))}
      </div>
      {detail?.dialog.events.length > 0 && <ul className="space-y-1 text-xs text-gray-400">
        {detail.dialog.events.map((event, index) => (
          <li key={`${event.occurred_at}-${index}`}>{formatDate(event.occurred_at)} · {statuses[event.status]}</li>
        ))}
      </ul>}
      <div className="flex flex-wrap items-center gap-3 border-t border-white/10 pt-3 text-sm">
        <label className="flex items-center gap-2">
          <input type="checkbox" checked={preferencesExport} disabled={busy || protectedState} className="accent-[#a3ff12]"
            onChange={event => setPreferencesExport(event.target.checked)} />
          Додати професію, країну й результат аналізу до експорту
        </label>
        <ActionButton className={buttonClass} type="button" disabled={busy || protectedState} onClick={exportCandidate}>Експортувати картку</ActionButton>
        {!deleteReady ? <ActionButton className={buttonClass} type="button" disabled={busy} onClick={() => setDeleteReady(true)}>Видалити дані</ActionButton> :
          <div className="flex gap-2">
            <ActionButton className={buttonClass} type="button" disabled={busy} onClick={() => setDeleteReady(false)}>Скасувати</ActionButton>
            <ActionButton className="rounded-lg bg-red-500 px-3 py-2 text-sm disabled:opacity-40" type="button" disabled={busy}
              onClick={() => remove(candidate.id)}>Підтвердити видалення</ActionButton>
          </div>}
      </div>
    </Section>
    <Section title="Історія звернень">
      {!protectedState && <label className="flex items-center gap-2 text-sm text-gray-300">
        <input type="checkbox" checked={reveal} onChange={event => setReveal(event.target.checked)} className="accent-[#a3ff12]" />
        Показати текст звернень
      </label>}
      <label className="grid gap-1 text-sm text-gray-300">Звернення для розгляду
        <select className={inputClass} value={inquiryId} disabled={busy} onChange={event => {
          setInquiryId(event.target.value); setAiConsent(false); setVacancyId('')
        }}>
          <option value="">Виберіть звернення</option>
          {detail?.history.map(item => <option key={item.id} value={item.id}>{formatDate(item.received_at)}</option>)}
        </select>
      </label>
      {!protectedState && reveal && inquiry?.text && <p className="whitespace-pre-wrap text-sm">{inquiry.text}</p>}
      {inquiry?.analysis && <dl className="grid grid-cols-2 gap-2 text-sm">
        <dt>Професія</dt><dd>{inquiry.analysis.occupation ?? '—'}</dd>
        <dt>Країна</dt><dd>{inquiry.analysis.country ?? '—'}</dd>
        <dt>Впевненість AI</dt><dd>{Math.round(inquiry.analysis.confidence * 100)}%</dd>
      </dl>}
      {inquiry && !inquiry.analysis && canProcess && <div className="flex flex-wrap items-center gap-3 text-sm">
        <label className="flex items-center gap-2">
          <input type="checkbox" className="accent-[#a3ff12]" checked={aiConsent}
            onChange={event => setAiConsent(event.target.checked)} />
          Підтверджую згоду кандидата на AI-аналіз
        </label>
        <ActionButton className={buttonClass} type="button" disabled={busy || !aiConsent} onClick={() => execute(
          () => request(`candidate-inquiries/${inquiry.id}/analysis`, sendJson('POST', { consent_confirmed: true })),
          'Аналіз збережено.',
        )}>Проаналізувати звернення</ActionButton>
      </div>}
    </Section>
    <Section title="Відповідні вакансії та чернетки">
      {detail?.matches.vacancies.length > 0 && <ul className="space-y-1 text-sm">
        {detail.matches.vacancies.map(item => <li key={item.id}>{item.title} · {item.country}{item.city ? `, ${item.city}` : ''}</li>)}
      </ul>}
      {detail && detail.matches.vacancies.length === 0 && <p className="text-sm text-gray-400">Актуальних відповідностей поки немає.</p>}
      {inquiry && canProcess && <div className="flex flex-wrap items-end gap-3">
        {mailingDialogue && <label className="flex items-center gap-2 text-sm text-gray-300">
          <input type="checkbox" checked={mailingDraft} onChange={event => setMailingDraft(event.target.checked)} />
          Використати нейродіалоги профілю «{mailingDialogue.name}»
        </label>}
        <label className="grid gap-1 text-sm text-gray-300">Вакансія у відповіді
          <select className={inputClass} value={vacancyId} disabled={busy} onChange={event => setVacancyId(event.target.value)}>
            <option value="">Без пропозиції вакансії</option>
            {matching.map(item => <option key={item.id} value={item.id}>{item.title}</option>)}
          </select>
        </label>
        <ActionButton className={primaryClass} type="button" disabled={busy
          || (matching.length > 0 && !selectedVacancy && !(mailingDraft && mailingDialogue?.mode === 'text'))
          || (mailingDraft && mailingDialogue?.mode === 'ai' && !aiConsent)}
          onClick={() => execute(() => request(`${base}/reply-drafts`, sendJson('POST', {
            inquiry_id: inquiry.id, vacancy_id: selectedVacancy ? Number(vacancyId) : null,
            ...(mailingDraft && mailingDialogue ? { mailing_profile_id: mailingDialogue.id, consent_confirmed: aiConsent } : {}),
          })), 'Чернетку відповіді збережено.')}>Підготувати відповідь</ActionButton>
      </div>}
      {detail?.drafts.length > 0 && <ul className="max-h-80 space-y-3 overflow-auto">
        {detail.drafts.map(draft => <li key={draft.id} className="rounded-lg border border-white/10 p-3">
          <p className="text-xs text-gray-400">{formatDate(draft.created_at)} · {draft.current ? 'Актуальна' : 'Застаріла'}</p>
          <p className="mt-2 whitespace-pre-wrap text-sm">{draft.text}</p>
        </li>)}
      </ul>}
    </Section>
  </div>
}

export default function CandidatesPage({ Section, request, formatDate, mailingDialogue }) {
  const [filter, setFilter] = useState('')
  const [selectedId, setSelectedId] = useState('')
  const [revision, setRevision] = useState(0)
  const [reveal, setReveal] = useState(false)
  const [data, setData] = useState({ candidates: [], accounts: [], sources: [] })
  const [hidden, setHidden] = useState([])
  const [detail, setDetail] = useState(null)
  const [busy, setBusy] = useState(false)
  const [feedback, setFeedback] = useState(null)
  const [catalogError, setCatalogError] = useState(false)
  const [detailError, setDetailError] = useState(false)

  useEffect(() => {
    const controller = new AbortController()
    const catalog = filter ? `candidates?status=${filter}&limit=200` : 'candidates?limit=200'
    Promise.all([catalog, 'accounts', 'candidate-inquiry-sources?limit=200']
      .map(path => request(path, { signal: controller.signal }))).then(([candidates, accounts, sources]) => {
      if (!controller.signal.aborted) {
        setData({ candidates, accounts, sources })
        setCatalogError(false)
      }
    }).catch(() => {
      if (!controller.signal.aborted) setCatalogError(true)
    })
    return () => controller.abort()
  }, [filter, revision, request])

  useEffect(() => {
    if (!selectedId) return
    const controller = new AbortController()
    const root = `candidates/${selectedId}`
    Promise.all([`${root}/history?include_text=${reveal}`, `${root}/dialog`, `${root}/matches`, `${root}/reply-drafts`]
      .map(path => request(path, { signal: controller.signal }))).then(([history, dialog, matches, drafts]) => {
      if (!controller.signal.aborted) {
        setDetail({ id: selectedId, history, dialog, matches, drafts })
        setDetailError(false)
      }
    }).catch(() => {
      if (!controller.signal.aborted) setDetailError(true)
    })
    return () => controller.abort()
  }, [selectedId, reveal, revision, request])

  async function execute(operation, message, reload = true) {
    setBusy(true)
    setFeedback(null)
    try {
      const result = await operation()
      if (reload) setRevision(value => value + 1)
      setFeedback({ message })
      return result
    } catch (error) {
      setFeedback({ error: error.message })
      return failedAction(error)
    } finally {
      setBusy(false)
    }
  }

  function chooseCandidate(id) {
    setSelectedId(id)
    setReveal(false)
    setDetail(null)
    setDetailError(false)
  }

  function remove(id) {
    undoableDelete({
      title: `Дані кандидата #${id} видалено`,
      apply: () => {
        setHidden(current => [...current, String(id)])
        chooseCandidate('')
      },
      restore: () => setHidden(current => current.filter(item => item !== String(id))),
      commit: () => request(`candidates/${id}`, { method: 'DELETE' }),
      done: () => {
        setHidden(current => current.filter(item => item !== String(id)))
        setRevision(value => value + 1)
      },
    })
  }

  const visible = data.candidates.filter(item => !hidden.includes(String(item.id)))
  const candidate = visible.find(item => String(item.id) === selectedId)
  return <div className="space-y-4">
    <CandidateIntake Section={Section} accounts={data.accounts} sources={data.sources}
      request={request} execute={execute} busy={busy} />
    <Section title="Картки кандидатів">
      <div className="grid gap-3 text-sm text-gray-300 sm:grid-cols-2">
        <label className="grid gap-1">Фільтр за станом
          <select className={inputClass} value={filter} onChange={event => {
            setFilter(event.target.value); chooseCandidate('')
          }}>
            <option value="">Усі стани</option>
            {Object.entries(statuses).map(([key, label]) => <option key={key} value={key}>{label}</option>)}
          </select>
        </label>
        <label className="grid gap-1">Картка
          <select className={inputClass} value={selectedId} onChange={event => chooseCandidate(event.target.value)}>
            <option value="">Виберіть кандидата</option>
            {visible.map(item => <option key={item.id} value={item.id}>#{item.id} · {statuses[item.status]} · звернень {item.inquiry_count}</option>)}
          </select>
        </label>
      </div>
      {catalogError && <p role="alert" className="text-sm text-red-300">Не вдалося завантажити кандидатів.</p>}
      {detailError && <p role="alert" className="text-sm text-red-300">Не вдалося завантажити історію кандидата.</p>}
      {feedback && <p role={feedback.error ? 'alert' : 'status'} className={`text-sm ${feedback.error ? 'text-red-300' : 'text-gray-300'}`}>
        {feedback.error ?? feedback.message}
      </p>}
    </Section>
    {candidate && <CandidateProfile key={candidate.id} Section={Section} candidate={candidate} mailingDialogue={mailingDialogue}
      detail={detail?.id === selectedId ? detail : null} request={request} execute={execute} formatDate={formatDate}
      busy={busy} reveal={reveal} setReveal={setReveal} remove={remove} />}
  </div>
}
