import { API_BASE } from '../api.js';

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
