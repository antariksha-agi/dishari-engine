export function CompassMark({ size = 28 }) {
  return (
    <svg width={size} height={size} viewBox="0 0 32 32" aria-hidden="true" className="compass">
      <circle cx="16" cy="16" r="14" fill="none" stroke="currentColor" strokeWidth="2" />
      <circle cx="16" cy="16" r="10.5" fill="none" stroke="currentColor" strokeWidth="0.75" opacity="0.35" />
      <path d="M16 5.5 L19.2 16 L16 26.5 L12.8 16 Z" fill="currentColor" opacity="0.25" />
      <path d="M16 5.5 L19.2 16 L12.8 16 Z" fill="currentColor" />
      <circle cx="16" cy="16" r="1.6" fill="#fff" />
    </svg>
  );
}

export function StatusBadge({ status }) {
  const live = status === 'live';
  return (
    <span className={`badge ${live ? 'badge-live' : 'badge-quarantined'}`}>
      <span className="badge-dot" aria-hidden="true" />
      {live ? 'Live' : 'Quarantined'}
    </span>
  );
}

export function ErrorNote({ error }) {
  if (!error) return null;
  return (
    <div className="error-note" role="alert">
      <svg width="20" height="20" viewBox="0 0 20 20" aria-hidden="true">
        <circle cx="10" cy="10" r="8.5" fill="none" stroke="currentColor" strokeWidth="1.6" />
        <path d="M10 5.5v5.5" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" />
        <circle cx="10" cy="14" r="1.1" fill="currentColor" />
      </svg>
      <div>
        <p className="error-title">{error.title}</p>
        {error.body && <p className="error-body">{error.body}</p>}
      </div>
    </div>
  );
}

export function Spinner({ label }) {
  return (
    <span className="spinner-wrap">
      <span className="spinner" aria-hidden="true" />
      {label && <span>{label}</span>}
    </span>
  );
}

export function CheckIcon() {
  return (
    <svg width="18" height="18" viewBox="0 0 18 18" aria-hidden="true" className="icon-check">
      <circle cx="9" cy="9" r="8" fill="currentColor" opacity="0.12" />
      <path d="M5.2 9.3l2.4 2.4 5.2-5.4" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round" />
    </svg>
  );
}

export function CrossIcon() {
  return (
    <svg width="18" height="18" viewBox="0 0 18 18" aria-hidden="true" className="icon-cross">
      <circle cx="9" cy="9" r="8" fill="currentColor" opacity="0.12" />
      <path d="M6.2 6.2l5.6 5.6M11.8 6.2l-5.6 5.6" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" />
    </svg>
  );
}

export function QuestionIcon() {
  return (
    <svg width="18" height="18" viewBox="0 0 18 18" aria-hidden="true" className="icon-question">
      <circle cx="9" cy="9" r="8" fill="currentColor" opacity="0.14" />
      <path d="M7 7.1a2 2 0 1 1 2.6 1.9c-.4.2-.6.5-.6.9v.6" fill="none" stroke="currentColor" strokeWidth="1.6" strokeLinecap="round" />
      <circle cx="9" cy="12.9" r="0.95" fill="currentColor" />
    </svg>
  );
}
