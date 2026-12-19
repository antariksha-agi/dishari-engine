// Formatting. Rupee amounts use Indian grouping and are handled as text, so an exact decimal from
// the server (a threshold) is never turned into a float.

const RUPEE_UNITS = new Set(['rupees', 'rupees_per_year']);

/** "1680000" -> "16,80,000"; "-1234567.5" -> "-12,34,567.5". Input is decimal text or an integer. */
export function groupIndian(value) {
  const text = typeof value === 'number' ? numberText(value) : String(value).trim();
  const match = /^(-?)(\d+)(\.\d+)?$/.exec(text);
  if (!match) return text;
  const [, sign, whole, fraction = ''] = match;
  if (whole.length <= 3) return sign + whole + fraction;
  const last = whole.slice(-3);
  let rest = whole.slice(0, -3);
  const pairs = [];
  while (rest.length > 2) {
    pairs.unshift(rest.slice(-2));
    rest = rest.slice(0, -2);
  }
  if (rest) pairs.unshift(rest);
  return `${sign}${pairs.join(',')},${last}${fraction}`;
}

/** A JSON number as plain digits (no exponent), as JSON wrote it. */
export function numberText(value) {
  if (Number.isInteger(value)) return value.toLocaleString('en-US', { useGrouping: false, maximumFractionDigits: 0 });
  return value.toLocaleString('en-US', { useGrouping: false, maximumFractionDigits: 20 });
}

export function rupees(value) {
  return `\u20B9${groupIndian(value)}`;
}

export function isRupeeField(meta) {
  return Boolean(meta && RUPEE_UNITS.has(meta.unit));
}

/** A coefficient such as 0.15 as the percentage text "15", by moving the decimal point (no float maths). */
export function percentText(coef) {
  const text = numberText(coef);
  const [whole, fraction = ''] = text.split('.');
  const padded = fraction.padEnd(2, '0');
  const integer = `${whole}${padded.slice(0, 2)}`.replace(/^0+(?=\d)/, '');
  const rest = padded.slice(2).replace(/0+$/, '');
  return rest ? `${integer}.${rest}` : integer;
}

export function humanize(name) {
  const text = String(name).replace(/_/g, ' ');
  return text.charAt(0).toUpperCase() + text.slice(1);
}

export function lowerFirst(text) {
  return text ? text.charAt(0).toLowerCase() + text.slice(1) : text;
}

export const VERDICT_WORDS = {
  eligible: 'Eligible',
  not_eligible: 'Not eligible',
  insufficient_data: 'Insufficient data',
};

export function verdictWord(verdict) {
  return VERDICT_WORDS[verdict] || humanize(verdict || 'unknown');
}

export const REVIEW_WORDS = {
  approved: 'Signed off',
  awaiting_approval: 'Awaiting sign-off',
  rejected: 'Rejected',
  quarantined: 'Held back by the verifier',
};

export function reviewWord(state) {
  return REVIEW_WORDS[state] || humanize(state || 'unknown');
}

export function todayIso() {
  const now = new Date();
  const pad = (n) => String(n).padStart(2, '0');
  return `${now.getFullYear()}-${pad(now.getMonth() + 1)}-${pad(now.getDate())}`;
}

const MONTHS = ['January', 'February', 'March', 'April', 'May', 'June', 'July', 'August', 'September',
  'October', 'November', 'December'];

/** "2026-03-31" -> "31 March 2026", read from the text (no time zone). Anything else is returned as is. */
export function longDate(iso) {
  const match = /^(\d{4})-(\d{2})-(\d{2})$/.exec(String(iso || ''));
  if (!match) return iso || '';
  const month = MONTHS[Number(match[2]) - 1];
  return month ? `${Number(match[3])} ${month} ${match[1]}` : iso;
}

/** "sha256:99435d53..." -> the first 8 hex characters and an ellipsis. */
export function shortHash(hash) {
  const hex = String(hash || '').replace(/^[a-z0-9]+:/i, '');
  return hex.length > 8 ? `${hex.slice(0, 8)}\u2026` : hex;
}

/**
 * Compare two exact decimals given as text (or JSON numbers): -1, 0 or 1. Never goes through a
 * float, so a threshold such as "1500000" or "1234.5678" compares exactly.
 */
export function compareDecimal(a, b) {
  const parse = (value) => {
    const text = typeof value === 'number' ? numberText(value) : String(value).trim();
    const match = /^(-?)(\d+)(?:\.(\d+))?$/.exec(text);
    if (!match) return null;
    const whole = match[2].replace(/^0+(?=\d)/, '');
    const fraction = (match[3] || '').replace(/0+$/, '');
    const zero = whole === '0' && fraction === '';
    return { negative: match[1] === '-' && !zero, whole, fraction };
  };
  const x = parse(a);
  const y = parse(b);
  if (!x || !y) return null;
  if (x.negative !== y.negative) return x.negative ? -1 : 1;
  const sign = x.negative ? -1 : 1;
  if (x.whole.length !== y.whole.length) return (x.whole.length > y.whole.length ? 1 : -1) * sign;
  if (x.whole !== y.whole) return (x.whole > y.whole ? 1 : -1) * sign;
  const width = Math.max(x.fraction.length, y.fraction.length);
  const fx = x.fraction.padEnd(width, '0');
  const fy = y.fraction.padEnd(width, '0');
  if (fx === fy) return 0;
  return (fx > fy ? 1 : -1) * sign;
}
