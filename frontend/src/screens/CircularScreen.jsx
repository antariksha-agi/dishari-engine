import { useEffect, useMemo, useState } from 'react';
import { api, hasKey, onKeyCleared } from '../api.js';
import { Direction, ReviewBadge, commonDirection } from '../components/common.jsx';
import Icon from '../components/Icon.jsx';
import { paragraphRanges } from '../lib/circular.js';
import { groupIndian } from '../lib/format.js';
import { reasonLine } from '../lib/wording.js';
import { inPack } from '../pack.js';

// Compile an approved circular live. The model drafts a rule; the verifier checks it against this
// exact text; nothing goes live without two officers. The list is the approved sources the build
// copied byte for byte from sources/ (scripts/copy-circulars.mjs).

const CHECK_WORDS = {
  schema: 'Every field is one the bank holds',
  number_grounding: 'Every number appears in its own sentence',
  direction: 'Limits point the way the wording says',
  coverage: 'Exclusions are read the right way round',
  structural_sanity: 'No condition contradicts another',
  quote_in_source: 'Every quoted sentence is in the circular',
};

function compileDirection(error) {
  const message = error.message || '';
  if (error.status === 401) return 'That key was not accepted. Paste your officer key again.';
  if (error.status === 409 && /does not match/i.test(message)) {
    return 'This text is not the approved copy of the circular, so it was not compiled.';
  }
  if (error.status === 409) return 'This circular is not approved for compiling.';
  if (error.status === 502) return 'The model\'s answer could not be used. Compile again: the model does not answer the same way twice.';
  if (error.status === 504 || error.status === 0) return 'The model took too long. Compile again in a moment.';
  if (error.status === 503) return 'Compiling is switched off on this server. Tell the operator.';
  return commonDirection(error) || 'The circular was not compiled. Give the operator the line below.';
}

export default function CircularScreen({ schemes, registry, onCompiled, onOpenRule, onGo }) {
  const [list, setList] = useState(null);
  const [listError, setListError] = useState(null);
  const [chosen, setChosen] = useState(null);
  const [text, setText] = useState(null);
  const [keyHeld, setKeyHeld] = useState(hasKey());
  const [running, setRunning] = useState(false);
  const [elapsed, setElapsed] = useState(0);
  const [result, setResult] = useState(null);
  const [problem, setProblem] = useState(null);

  useEffect(() => {
    fetch('/circulars/index.json', { cache: 'no-store' })
      .then((response) => (response.ok ? response.json() : Promise.reject(new Error(String(response.status)))))
      .then((items) => { setList(items); setChosen((current) => current || items[0]?.sourceId || null); })
      .catch(() => setListError(true));
  }, []);

  useEffect(() => {
    const timer = setInterval(() => setKeyHeld(hasKey()), 500);
    const stop = onKeyCleared(() => setKeyHeld(false));
    return () => { clearInterval(timer); stop(); };
  }, []);

  useEffect(() => {
    if (!chosen) return;
    setText(null);
    setResult(null);
    setProblem(null);
    fetch(`/circulars/${chosen}.txt`, { cache: 'no-store' })
      .then((response) => (response.ok ? response.text() : Promise.reject(new Error(String(response.status)))))
      .then(setText, () => setText(''));
  }, [chosen]);

  useEffect(() => {
    if (!running) return undefined;
    const started = Date.now();
    const timer = setInterval(() => setElapsed(Math.round((Date.now() - started) / 1000)), 1000);
    return () => clearInterval(timer);
  }, [running]);

  const item = (list || []).find((entry) => entry.sourceId === chosen) || null;
  const stored = useMemo(() => (schemes || []).filter((entry) => entry.scheme_id === item?.schemeId), [schemes, item]);
  const latest = stored.reduce((best, entry) => (!best || entry.version > best.version ? entry : best), null);
  const paragraphs = useMemo(() => (text ? paragraphRanges(text) : []), [text]);

  const compile = async () => {
    if (!item || !text) return;
    setProblem(null);
    setResult(null);
    setElapsed(0);
    setRunning(true);
    try {
      // A circular already stored keeps its stored name; a new one takes the source index title.
      const name = latest?.name || item.title;
      const data = await api.compile(name, text, item.schemeId);
      setResult(data);
      onCompiled();
    } catch (error) {
      setProblem({ text: compileDirection(error), error });
    } finally {
      setRunning(false);
    }
  };

  const groups = [
    ['In the KCC & Agri pack', (list || []).filter((entry) => inPack(entry.schemeId))],
    ['Other approved circulars', (list || []).filter((entry) => !inPack(entry.schemeId))],
  ];

  return (
    <div className="screen circular-screen">
      <header className="page-head">
        <div>
          <h1>Compile a circular</h1>
          <p className="lead">
            The model drafts a rule from the approved text. The verifier then checks every number and quote
            against this exact text, and holds back anything it cannot prove.
          </p>
        </div>
      </header>

      <div className="circular-layout">
        <nav className="panel circular-list" aria-label="Approved circulars">
          {listError && <p className="empty">The list of approved circulars was not found in this build.</p>}
          {groups.map(([label, entries]) => entries.length > 0 && (
            <div key={label} className="circular-group">
              <h2>{label}</h2>
              <ul>
                {entries.map((entry) => {
                  const versions = (schemes || []).filter((scheme) => scheme.scheme_id === entry.schemeId);
                  return (
                    <li key={entry.sourceId}>
                      <button
                        type="button"
                        className={`circular-choice${chosen === entry.sourceId ? ' is-chosen' : ''}`}
                        aria-pressed={chosen === entry.sourceId}
                        onClick={() => setChosen(entry.sourceId)}
                      >
                        <span className="circular-title">{entry.title}</span>
                        <span className="circular-meta">
                          <span className="rule-id">{entry.schemeId}</span>
                          <span>{entry.issuer}</span>
                          <span>{versions.length ? `${groupIndian(versions.length)} stored` : 'Not compiled yet'}</span>
                        </span>
                      </button>
                    </li>
                  );
                })}
              </ul>
            </div>
          ))}
        </nav>

        <section className="circular-main" aria-label="The chosen circular">
          {item && (
            <div className="compile-bar panel">
              <div>
                <p className="compile-title">{item.title}</p>
                <p className="hint">
                  Approved source <span className="rule-id">{item.sourceId}</span>
                  {latest ? `. Latest stored: v${latest.version}.` : '. Not compiled yet.'}
                </p>
              </div>
              <div className="compile-actions">
                {!keyHeld && <p className="hint"><Icon name="lock" size={14} /> Paste an officer key to compile.</p>}
                <button type="button" className="primary" disabled={!keyHeld || running || !text} onClick={compile}>
                  {running ? `The model is reading it (${elapsed} s)` : 'Compile with the model'}
                </button>
              </div>
            </div>
          )}

          {problem && <Direction text={problem.text} error={problem.error} />}
          {result && (
            <CompileResult result={result} registry={registry} onOpenRule={onOpenRule} onGo={onGo} />
          )}

          <div className="panel circular-text" aria-label="Circular text">
            {text === null && chosen && <p className="empty" role="status">Loading the circular.</p>}
            {text === '' && <p className="empty">This circular's text is missing from the build.</p>}
            {paragraphs.map(({ start, end }) => (
              <p key={start} className="circular-paragraph">{text.slice(start, end)}</p>
            ))}
          </div>
        </section>
      </div>
    </div>
  );
}

function CompileResult({ result, registry, onOpenRule, onGo }) {
  const envelope = result.envelope || {};
  const verification = result.verification || {};
  const rule = envelope.rule;
  const checks = Array.isArray(verification.checks) ? verification.checks : [];
  // A bare check name ("schema") repeats a failed check already shown in the list below; keep the details.
  const reasons = (Array.isArray(verification.review_reasons) ? verification.review_reasons : [])
    .filter((reason) => !(typeof reason === 'string' && reason in CHECK_WORDS));
  const failedChecks = checks.filter((check) => !check.passed).length;
  const points = reasons.length + failedChecks;
  const live = verification.status === 'live';
  const model = envelope.compiled_with?.model;
  return (
    <section className={`panel compile-result ${live ? 'is-live' : 'is-held'}`} aria-live="polite">
      <div className="result-head">
        <h2>Compiled as <span className="rule-id">{envelope.scheme_id} v{envelope.version}</span></h2>
        <ReviewBadge state={live ? 'awaiting_approval' : 'quarantined'} />
      </div>
      <p className="result-line">
        {live
          ? 'Every check passed. The draft now waits for two officers: it screens nothing until it is signed off.'
          : `The verifier held this draft back on ${groupIndian(points)} ${points === 1 ? 'point' : 'points'}. An officer settles each one, quoting the circular, before anyone can sign it.`}
      </p>
      {model && <p className="hint">Drafted by {model}. Compiled just now, live.</p>}
      <ul className="check-list">
        {checks.map((check) => (
          <li key={check.check} className={check.passed ? 'passed' : 'failed'}>
            <Icon name={check.passed ? 'check' : 'cross'} size={14} />
            <span>{CHECK_WORDS[check.check] || check.check}</span>
          </li>
        ))}
      </ul>
      {reasons.length > 0 && (
        <details className="reviewer-notes" open={reasons.length <= 4}>
          <summary>What the officer must settle</summary>
          <ul>{reasons.map((reason, index) => <li key={index}>{reasonLine(reason, registry, rule)}</li>)}</ul>
        </details>
      )}
      <div className="sign-buttons">
        <button type="button" onClick={() => onOpenRule(envelope.scheme_id, envelope.version)}>
          Read the draft against the circular<Icon name="right" />
        </button>
        {live && <button type="button" className="link" onClick={() => onGo('signoff')}>Go to Sign-off<Icon name="right" /></button>}
      </div>
    </section>
  );
}
