import { useCallback, useEffect, useRef, useState } from 'react';
import { api, clearKey, CONFIGURED, hasKey, onKeyCleared, setKey } from './api.js';
import BookScreen, { initialBook } from './screens/BookScreen.jsx';
import Placeholder from './screens/Placeholder.jsx';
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
  const inflight = useRef(new Set());

  useEffect(() => {
    api.registry().then(setRegistry, () => setRegistry(null));
    api.listSchemes().then(
      (list) => setSchemes(Array.isArray(list) ? list : []),
      (error) => setSchemesError(error),
    );
  }, []);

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

  const trace = (request) => {
    setSelection({ schemeId: request.schemeId, version: request.version });
    setFocus({ ...request, nonce: Date.now() });
    setStep('rule');
  };

  const reachable = {
    circular: true,
    rule: Boolean(schemes && schemes.length),
    signoff: Boolean(selection),
    book: Boolean(schemes && schemes.some((item) => inPack(item.scheme_id) && item.review_state === 'approved')),
    report: book.results.length > 0,
  };

  return (
    <div className="app">
      <header className="top">
        <div className="brand">
          <span className="name">Dishari</span>
          <span className="tag">Officer console</span>
        </div>
        {!present && (
          <nav aria-label="Steps">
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
                    <span className="step-number">{index + 1}</span> {item.label}
                  </button>
                </li>
              ))}
            </ol>
          </nav>
        )}
        <div className="header-tools">
          {!present && <KeyField />}
          <button type="button" className="toggle" aria-pressed={present} onClick={() => setPresent((on) => !on)}>
            Present
          </button>
        </div>
      </header>

      <main>
        {present && step === 'rule' && book.results.length > 0 && (
          <button type="button" className="link back" onClick={() => setStep('book')}>Back to flagged accounts</button>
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
        {(step === 'circular' || step === 'signoff' || step === 'report') && <Placeholder step={step} />}
      </main>
    </div>
  );
}

function KeyField() {
  const inputRef = useRef(null);
  const [held, setHeld] = useState(hasKey());
  const [note, setNote] = useState(null);

  useEffect(() => onKeyCleared((reason) => {
    if (inputRef.current) inputRef.current.value = '';
    setHeld(false);
    setNote(KEY_NOTES[reason] || null);
  }), []);

  return (
    <div className="key-field">
      <label>
        <span>Officer key</span>
        <input
          ref={inputRef}
          type="password"
          autoComplete="off"
          spellCheck={false}
          onChange={(event) => {
            setKey(event.target.value);
            setHeld(hasKey());
            setNote(null);
          }}
        />
      </label>
      <button type="button" onClick={() => clearKey('cleared')} disabled={!held}>Clear</button>
      <span className="key-note" role="status" aria-live="polite">
        {note || (held ? 'Held in this tab only.' : '')}
      </span>
    </div>
  );
}
