import { useState } from 'react';
import { API_BASE } from '../api.js';
import { reviewWord, shortHash } from '../lib/format.js';
import Icon from './Icon.jsx';

/** A direction line in the console's words, with the server's own message beneath it. */
export function Direction({ text, error, tone = 'refusal' }) {
  return (
    <div className={`direction tone-${tone}`} role={tone === 'refusal' ? 'alert' : 'status'}>
      <p>{text}</p>
      {error?.message && <p className="server-line">Server said: {error.message}</p>}
    </div>
  );
}

/** Direction for errors any screen can meet; a screen passes its own for the rest. */
export function commonDirection(error) {
  if (!error) return null;
  if (error.status === 0) return `The Dishari API did not answer. Check that it is running at ${API_BASE}.`;
  if (error.status === 503) return 'The Dishari API is up but cannot reach its database. Tell the operator.';
  if (error.status >= 500) return 'The server failed on this request. Try once more; if it repeats, give the operator the line below.';
  return null;
}

export function Verdict({ verdict, children }) {
  return <span className={`verdict verdict-${verdict}`}>{children}</span>;
}

const REVIEW_ICONS = { approved: 'check', awaiting_approval: 'clock', rejected: 'cross', quarantined: 'hold' };

/** A revision's review state as a word, with an icon and colour that repeat it. */
export function ReviewBadge({ state }) {
  return (
    <span className={`badge badge-${state}`}>
      <Icon name={REVIEW_ICONS[state] || 'alert'} size={14} />
      {reviewWord(state)}
    </span>
  );
}

/** A hash shown short, with a button that copies the full value. */
export function Hash({ value, label = 'source hash' }) {
  const [copied, setCopied] = useState(null);
  if (!value) return null;
  const copy = async () => {
    try {
      await navigator.clipboard.writeText(value);
      setCopied('Copied');
    } catch {
      setCopied('failed');
    }
  };
  return (
    <span className="hash">
      <span className="hash-text" title={value}>{shortHash(value)}</span>
      <button type="button" className="copy" onClick={copy} aria-label={`Copy the full ${label}`}>Copy</button>
      {copied === 'Copied' && <span className="copy-note" role="status">Copied</span>}
      {copied === 'failed' && (
        <span className="copy-note" role="status">This browser blocked copying. Select the full value: {value}</span>
      )}
    </span>
  );
}
