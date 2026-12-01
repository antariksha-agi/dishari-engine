import { useEffect, useState } from 'react';
import { api } from '../api.js';
import { fingerprint } from '../lib/format.js';
import { errorText } from '../lib/messages.js';
import { CheckIcon, CrossIcon, ErrorNote, Spinner, StatusBadge } from './common.jsx';
import { RuleTree } from './RuleTree.jsx';

const CHECK_LABELS = {
  schema: 'Matches the rule format',
  number_grounding: 'Every number appears in the source',
  direction: 'Comparisons point the right way',
  coverage: 'Every condition in the source is covered',
  structural_sanity: 'The rule’s structure is sound',
};

const CHECK_ORDER = Object.keys(CHECK_LABELS);

function VerifierReport({ verification }) {
  const checks = [...(verification.checks ?? [])].sort(
    (a, b) => CHECK_ORDER.indexOf(a.check) - CHECK_ORDER.indexOf(b.check),
  );
  const passed = checks.filter((c) => c.passed).length;
  return (
    <section className="card">
      <div className="card-head">
        <h3 className="card-title">Verifier report</h3>
        <span className="muted small">
          {passed} of {checks.length} checks passed
        </span>
      </div>
      <ul className="check-list">
        {checks.map((c) => (
          <li key={c.check} className={`check ${c.passed ? 'check-pass' : 'check-fail'}`}>
            {c.passed ? <CheckIcon /> : <CrossIcon />}
            <div>
              <p className="check-name">
                {CHECK_LABELS[c.check] ?? c.check}
                <span className="check-state">{c.passed ? 'Pass' : 'Fail'}</span>
              </p>
              {!c.passed && c.detail && <p className="check-detail">{c.detail}</p>}
            </div>
          </li>
        ))}
      </ul>
      {verification.review_reasons?.length > 0 && (
        <div className="review-reasons">
          <p className="review-reasons-title">Why it is held for review</p>
          <ul>
            {verification.review_reasons.map((r, i) => (
              <li key={i}>{r}</li>
            ))}
          </ul>
        </div>
      )}
    </section>
  );
}

function ElapsedNote() {
  const [secs, setSecs] = useState(0);
  useEffect(() => {
    const t = setInterval(() => setSecs((s) => s + 1), 1000);
    return () => clearInterval(t);
  }, []);
  return (
    <div className="loading-panel" role="status">
      <Spinner />
      <div>
        <p className="loading-title">Reading the text and building the rule…</p>
        <p className="muted small">
          This usually takes 5 to 30 seconds. Then five checks run against the source. {secs > 0 && `${secs}s`}
        </p>
      </div>
    </div>
  );
}

export function AddScheme({ registry, onCompiled }) {
  const [name, setName] = useState('');
  const [text, setText] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState(null);
  const [outcome, setOutcome] = useState(null);

  async function submit(e) {
    e.preventDefault();
    if (!name.trim() || !text.trim()) {
      setError({
        title: !name.trim() ? 'Please give the scheme a name' : 'Please paste the scheme text',
        body: '',
      });
      return;
    }
    setBusy(true);
    setError(null);
    setOutcome(null);
    try {
      const r = await api.compile({ name: name.trim(), source_text: text });
      setOutcome({ ...r, name: name.trim() });
      onCompiled?.();
    } catch (err) {
      setError(errorText(err, 'compile', registry));
    } finally {
      setBusy(false);
    }
  }

  const status = outcome?.verification?.status ?? (outcome ? 'quarantined' : null);

  return (
    <div className="stack">
      <form className="card" onSubmit={submit} noValidate>
        <h2 className="card-title">Add a scheme</h2>
        <p className="muted small">
          Paste the official eligibility text. Dishari turns it into a rule, then checks every part
          of the rule against your text before it can go live.
        </p>
        <div className="field">
          <label htmlFor="scheme-name">Scheme name</label>
          <input
            id="scheme-name"
            type="text"
            value={name}
            disabled={busy}
            placeholder="e.g. Atal Pension Yojana"
            onChange={(e) => setName(e.target.value)}
          />
        </div>
        <div className="field">
          <label htmlFor="scheme-text">
            Scheme text
            <span className="field-hint">Exactly as published</span>
          </label>
          <textarea
            id="scheme-text"
            rows={12}
            value={text}
            disabled={busy}
            placeholder="Paste the eligibility section of the official notice here…"
            onChange={(e) => setText(e.target.value)}
          />
        </div>
        {busy && <ElapsedNote />}
        {error && <ErrorNote error={error} />}
        <button type="submit" className="btn btn-primary" disabled={busy}>
          {busy ? <Spinner label="Compiling…" /> : 'Compile and verify'}
        </button>
      </form>

      {outcome && (
        <>
          <section className={`card outcome ${status === 'live' ? 'outcome-live' : 'outcome-quarantined'}`}>
            <div className="card-head">
              <h3 className="card-title">{outcome.name}</h3>
              <StatusBadge status={status} />
            </div>
            <p className="small">
              {status === 'live'
                ? 'All checks passed. This scheme can now be used to check eligibility.'
                : 'Held for review. It can’t be used to check eligibility until a person resolves the issues below.'}
            </p>
            <p className="muted small">
              Rule v{outcome.envelope?.version} · source fingerprint{' '}
              <span className="mono">{fingerprint(outcome.envelope?.source_hash)}</span>
            </p>
          </section>
          <VerifierReport verification={outcome.verification} />
          <section className="card">
            <h3 className="card-title">The rule, in plain words</h3>
            <p className="muted small">Tap any condition to see the sentence it was read from.</p>
            <RuleTree rule={outcome.envelope.rule} registry={registry} />
          </section>
        </>
      )}
    </div>
  );
}
