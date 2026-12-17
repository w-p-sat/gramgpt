import { linkParts } from './profileCompose'

const initials = name => (name.trim().split(/\s+/).slice(0, 2).map(part => [...part][0] ?? '').join('') || '?').toUpperCase()
const palette = ['#e17076', '#7bc862', '#e5ca77', '#65aadd', '#a695e7', '#ee7aae', '#6ec9cb', '#faa774']

export function AvatarCircle({ src, name, seed = 0, size = 40 }) {
  const style = { width: size, height: size, fontSize: Math.round(size * 0.38) }
  if (src) return <img className="pe-avatar" src={src} alt="" style={style} />
  return <span className="pe-avatar" aria-hidden="true" style={{ ...style, background: palette[Math.abs(seed) % palette.length] }}>
    {initials(name || '')}</span>
}

/** Перегляд профілю в стилі темної теми Telegram Desktop. Лише показ: жодних записів у Telegram. */
export default function ProfilePreviewCard({ plan, photo, seed, fallbackName }) {
  // Поки профіль не прочитано з Telegram, показується локальна назва акаунта.
  const name = [plan.first_name, plan.last_name].filter(Boolean).join(' ') || fallbackName || 'Без імені'
  const parts = linkParts(plan.about)
  return <div className="pe-tg" aria-label="Перегляд профілю Telegram">
    <div className="pe-tg-head">
      <AvatarCircle src={photo} name={name} seed={seed} size={88} />
      <div className="pe-tg-name">
        <strong>{name}</strong>
        <span>був(ла) нещодавно</span>
      </div>
    </div>
    <div className="pe-tg-info">
      <span className="pe-tg-icon" aria-hidden="true">i</span>
      <div className="pe-tg-rows">
        {plan.about ? <div className="pe-tg-row">
          <p className="pe-tg-bio" data-testid="profile-preview-bio">{parts.map((part, index) => part.link
            ? <span key={index} className="pe-tg-link">{part.text}</span> : <span key={index}>{part.text}</span>)}</p>
          <span className="pe-tg-caption">Про себе</span>
        </div> : <div className="pe-tg-row"><p className="pe-tg-empty">Опис порожній</p><span className="pe-tg-caption">Про себе</span></div>}
        {plan.username && <div className="pe-tg-row">
          <p className="pe-tg-link">@{plan.username}</p>
          <span className="pe-tg-caption">Ім’я користувача</span>
        </div>}
      </div>
    </div>
  </div>
}
