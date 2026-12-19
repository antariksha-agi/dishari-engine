import { useCallback, useEffect, useRef, useState } from 'react';
import { api, clearKey, CONFIGURED, hasKey, onKeyCleared, setKey } from './api.js';
import Icon, { BrandMark } from './components/Icon.jsx';
import { bookTotals } from './lib/book.js';
import { groupIndian } from './lib/format.js';
import BookScreen, { initialBook } from './screens/BookScreen.jsx';
import CircularScreen from './screens/CircularScreen.jsx';
import ReportScreen from './screens/ReportScreen.jsx';
import SignoffScreen from './screens/SignoffScreen.jsx';
import RuleScreen from './screens/RuleScreen.jsx';
import { inPack } from './pack.js';

const STEPS = [
  { id: 'circular', label: 'Circular' },
  { id: 'rule', label: 'Rule' },
  { id: 'signoff', label: 'Sign-off' },
  { id: 'book', label: 'Book' },
  { id: 'report', label: 'Report' },
];

const KEY_NOTES = {
  rejected: 'That key was not accepted. Paste it again.',
  hidden: 'The key was cleared after 15 minutes away from this tab. Paste it again to sign.',
  cleared: 'Key cleared.',
};

export default function App() {
  if (!CONFIGURED) {
    return <p className="unconfigured">Set VITE_API_BASE to the Dishari API address and rebuild</p>;
  }
  return <Console />;
}

function Console() {
  const [step, setStep] = useState('rule');
  const [present, setPresent] = useState(false);
  const [registry, setRegistry] = useState(null);
  const [schemes, setSchemes] = useState(null);
  const [schemesError, setSchemesError] = useState(null);
  const [selection, setSelection] = useState(null);
  const [revisions, setRevisions] = useState({});
  const [focus, setFocus] = useState(null);
  const [book, setBook] = useState(initialBook);
  const [keyNote, setKeyNote] = useState(null);
  const inflight = useRef(new Set());

  const loadSchemes = useCallback(() => {
    api.listSchemes().then(
      (list) => { setSchemes(Array.isArray(list) ? list : []); setSchemesError(null); },
      (error) => setSchemesError(error),
    );
  }, []);

  useEffect(() => {
    api.registry().then(setRegistry, () => setRegistry(null));
    loadSchemes();
  }, [loadSchemes]);

  useEffect(() => {
    document.documentElement.classList.toggle('present', present);
  }, [present]);

  const loadRevision = useCallback((schemeId, version) => {
    const key = `${schemeId}@${version}`;
    if (inflight.current.has(key)) return;
    inflight.current.add(key);
    setRevisions((current) => ({ ...current, [key]: { loading: true } }));
    api.getRevision(schemeId, version).then(
      (data) => setRevisions((current) => ({ ...current, [key]: { data } })),
      (error) => {
        inflight.current.delete(key); // allow a retry on the next visit
        setRevisions((current) => ({ ...current, [key]: { error } }));
      },
    );
  }, []);

  // After a sign-off decision the revision's review state changed: reload the list and that revision.
  const afterDecision = useCallback((schemeId, version) => {
    loadSchemes();
    if (!schemeId) return;
    const key = `${schemeId}@${version}`;
    inflight.current.delete(key);
    setRevisions((current) => {
      const next = { ...current };
      delete next[key];
      return next;
    });
    loadRevision(schemeId, version);
  }, [loadSchemes, loadRevision]);

  const trace = (request) => {
    setSelection({ schemeId: request.schemeId, version: request.version });
    setFocus({ ...request, nonce: Date.now() });
    setStep('rule');
  };

  const reachable = {
    circular: true,
    rule: Boolean(schemes && schemes.length),
    signoff: Boolean(schemes),
    book: Boolean(schemes && schemes.some((item) => inPack(item.scheme_id) && item.review_state === 'approved')),
    report: book.results.length > 0,
  };

  const status = stepStatus({ schemes, schemesError, selection, book });

  return (
    <div className="app">
      <header className="top">
        <p className="brand">
          <BrandMark />
          <span className="brand-name">Dishari</span>
          <span className="brand-role">Officer console</span>
        </p>
        <div className="header-tools">
          {!present && <KeyField onNote={setKeyNote} />}
          <button type="button" className="toggle" aria-pressed={present} onClick={() => setPresent((on) => !on)}>
            <Icon name="screen" />
            {present ? 'Exit present' : 'Present'}
          </button>
        </div>
      </header>

      {!present && (
        <nav className="step-rail" aria-label="Steps">
          <ol className="steps">
            {STEPS.map((item, index) => (
              <li key={item.id}>
                <button
                  type="button"
                  className={`step${step === item.id ? ' current' : ''}`}
                  aria-current={step === item.id ? 'step' : undefined}
                  disabled={!reachable[item.id]}
                  onClick={() => setStep(item.id)}
                >
                  <span className="step-number">{reachable[item.id] ? index + 1 : <Icon name="lock" size={14} />}</span>
                  <span className="step-text">
                    <span className="step-label">{item.label}</span>
                    <span className="step-status">{status[item.id]}</span>
                  </span>
                </button>
              </li>
            ))}
          </ol>
        </nav>
      )}

      {keyNote && !present && <p className="key-banner" role="status">{keyNote}</p>}

      <main>
        {(present || focus) && step === 'rule' && book.results.length > 0 && (
          <button type="button" className="link back" onClick={() => setStep('book')}>
            <Icon name="left" />Back to flagged accounts
          </button>
        )}
        {step === 'rule' && (
          <RuleScreen
            schemes={schemes}
            schemesError={schemesError}
            registry={registry}
            selection={selection}
            onSelect={(next) => { setSelection(next); setFocus(null); }}
            revisions={revisions}
            loadRevision={loadRevision}
            focus={focus}
            present={present}
          />
        )}
        {step === 'book' && (
          <BookScreen
            schemes={schemes}
            schemesError={schemesError}
            registry={registry}
            revisions={revisions}
            loadRevision={loadRevision}
            book={book}
            setBook={setBook}
            onTrace={trace}
            present={present}
          />
        )}
        {step === 'signoff' && (
          <SignoffScreen
            registry={registry}
            revisions={revisions}
            loadRevision={loadRevision}
            onDecided={afterDecision}
            onOpenRule={(schemeId, version) => {
              setSelection({ schemeId, version });
              setFocus(null);
              setStep('rule');
            }}
          />
        )}
        {step === 'report' && (
          <ReportScreen schemes={schemes} registry={registry} revisions={revisions} book={book} onGo={setStep} />
        )}
        {step === 'circular' && (
          <CircularScreen
            schemes={schemes}
            registry={registry}
            onCompiled={loadSchemes}
            onOpenRule={(schemeId, version) => {
              setSelection({ schemeId, version });
              setFocus(null);
              setStep('rule');
            }}
            onGo={setStep}
          />
        )}
      </main>
    </div>
  );
}

/** One short line under each step: what it holds now. */
function stepStatus({ schemes, schemesError, selection, book }) {
  const ids = new Set((schemes || []).map((item) => item.scheme_id));
  const waiting = (schemes || []).filter((item) => item.review_state === 'awaiting_approval').length;
  const signed = new Set((schemes || [])
    .filter((item) => inPack(item.scheme_id) && item.review_state === 'approved').map((item) => item.scheme_id)).size;
  const totals = bookTotals(book.results);
  const loading = schemesError ? 'Not available' : 'Loading';
  return {
    circular: schemes ? `${groupIndian(ids.size)} stored` : loading,
    rule: selection ? `${selection.schemeId} v${selection.version}` : 'None open',
    signoff: schemes ? (waiting ? `${groupIndian(waiting)} waiting` : 'None waiting') : loading,
    book: totals ? `${groupIndian(totals.flagged)} of ${groupIndian(totals.screened)} flagged`
      : (schemes ? `${signed} ${signed === 1 ? 'rule' : 'rules'} ready` : loading),
    report: totals ? `${groupIndian(totals.flagged)} exceptions` : 'After screening',
  };
}

function KeyField({ onNote }) {
  const inputRef = useRef(null);
  const [held, setHeld] = useState(hasKey());

  useEffect(() => onKeyCleared((reason) => {
    if (inputRef.current) inputRef.current.value = '';
    setHeld(false);
    onNote(KEY_NOTES[reason] || null);
  }), [onNote]);

  return (
    <div className="key-field">
      <label htmlFor="officer-key">Officer key</label>
      <input
        id="officer-key"
        ref={inputRef}
        type="password"
        autoComplete="off"
        spellCheck={false}
        placeholder="Held in this tab only"
        onChange={(event) => {
          setKey(event.target.value);
          setHeld(hasKey());
          onNote(null);
        }}
      />
      <button type="button" onClick={() => clearKey('cleared')} disabled={!held}>Clear</button>
    </div>
  );
}
