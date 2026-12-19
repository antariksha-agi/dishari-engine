// The console's few icons, drawn on a 16px grid in the current text colour. Always decorative:
// the words beside them carry the meaning.

const PATHS = {
  check: 'M3.5 8.5l3 3 6-7',
  cross: 'M4.5 4.5l7 7M11.5 4.5l-7 7',
  clock: 'M8 4.5V8l2.5 1.5M8 14A6 6 0 1 0 8 2a6 6 0 0 0 0 12z',
  hold: 'M6 5.5v5M10 5.5v5M8 14A6 6 0 1 0 8 2a6 6 0 0 0 0 12z',
  alert: 'M8 5v3.5M8 11v.01M8 14A6 6 0 1 0 8 2a6 6 0 0 0 0 12z',
  lock: 'M4 7.5h8v6H4zM5.75 7.5V5.25a2.25 2.25 0 0 1 4.5 0V7.5',
  right: 'M6 3.5L10.5 8 6 12.5',
  left: 'M10 3.5L5.5 8l4.5 4.5',
  file: 'M4 2h5l3 3v9H4zM9 2v3h3',
  screen: 'M2 3h12v8H2zM6 14h4M8 11v3',
};

export default function Icon({ name, size = 16 }) {
  return (
    <svg className="icon" style={{ width: `${size / 16}rem`, height: `${size / 16}rem` }} viewBox="0 0 16 16" aria-hidden="true" focusable="false">
      <path d={PATHS[name]} fill="none" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" strokeLinejoin="round" />
    </svg>
  );
}

export function BrandMark() {
  return (
    <svg className="brand-mark" viewBox="0 0 32 32" aria-hidden="true" focusable="false">
      <path d="M5 8h13M5 16h8M5 24h13" stroke="currentColor" strokeWidth="2.75" fill="none" strokeLinecap="round" />
      <path className="brand-trace" d="M18 8c9 0 9 16 0 16" strokeWidth="2.75" fill="none" />
    </svg>
  );
}
