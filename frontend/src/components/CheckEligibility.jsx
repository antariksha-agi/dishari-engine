import { useEffect, useMemo, useRef, useState } from 'react';
import { api, DEMO_NO_MATCH, MOCK_EVALUATION_DATE, MOCK_MODE } from '../api.js';
import { formatDate, todayISO } from '../lib/format.js';
import { errorText } from '../lib/messages.js';
import { formFields } from '../lib/rule.js';
import { ErrorNote, Spinner, StatusBadge } from './common.jsx';
import { buildFacts, FactForm } from './FactForm.jsx';
import { VerdictCard } from './VerdictCard.jsx';

/** /schemes lists every revision; keep the latest per scheme. */
function latestRevisions(list) {
  const byId = new Map();
  for (const s of list ?? []) {
    const prev = byId.get(s.scheme_id);
    if (!prev || s.version > prev.version) byId.set(s.scheme_id, s);
  }
  return [...byId.values()].sort((a, b) => a.name.localeCompare(b.name));
}

function quarantineReasons(verification) {
  if (!verification) return [];
  const reasons = [...(verification.review_reasons ?? [])];
  for (const c of verification.checks ?? []) {
    if (!c.passed && c.detail && !reasons.includes(c.detail)) reasons.push(c.detail);
  }
  return reasons;
}

export function CheckEligibility({ registry, schemesVersion }) {
  const today = useMemo(() => todayISO(), []);
  // Demo results were generated for one fixed date, so mock mode starts there.
  const defaultDate = MOCK_MODE ? MOCK_EVALUATION_DATE : today;
  const [schemes, setSchemes] = useState(null);
  const [reasons, setReasons] = useState({});
  const [listError, setListError] = useState(null);

  const [selectedId, setSelectedId] = useState(null);
  const [scheme, setScheme] = useState(null); // { envelope, verification }
  const [schemeLoading, setSchemeLoading] = useState(false);
  const [schemeError, setSchemeError] = useState(null);

  const [values, setValues] = useState({});
  const [evaluationDate, setEvaluationDate] = useState(defaultDate);
  const [submitting, setSubmitting] = useState(false);
  const [result, setResult] = useState(null);
  const [evalError, setEvalError] = useState(null);
  const [demoSamples, setDemoSamples] = useState(null);
  const resultRef = useRef(null);

  useEffect(() => {
    let cancelled = false;
    setListError(null);
    api
      .listSchemes()
      .then(async (list) => {
        if (cancelled) return;
        const latest = latestRevisions(list);
        setSchemes(latest);
        const quarantined = latest.filter((s) => s.status !== 'live');
        const entries = await Promise.all(
          quarantined.map((s) =>
            api
              .getScheme(s.scheme_id)
              .then((d) => [s.scheme_id, quarantineReasons(d.verification)])
              .catch(() => [s.scheme_id, []]),
          ),
        );
        if (!cancelled) setReasons(Object.fromEntries(entries));
      })
      .catch((e) => !cancelled && setListError(errorText(e, 'load', registry)));
    return () => {
      cancelled = true;
    };
  }, [registry, schemesVersion]);

  function pick(id) {
    if (id === selectedId) return;
    setSelectedId(id);
    setScheme(null);
    setValues({});
    setResult(null);
    setEvalError(null);
    setDemoSamples(null);
    setEvaluationDate(defaultDate);
    setSchemeError(null);
    setSchemeLoading(true);
    api
      .getScheme(id)
      .then((d) => setScheme(d))
      .catch((e) => setSchemeError(errorText(e, 'load', registry)))
      .finally(() => setSchemeLoading(false));
  }

  const fields = useMemo(() => (scheme ? formFields(scheme.envelope.rule) : []), [scheme]);
  const selected = schemes?.find((s) => s.scheme_id === selectedId);

  function setValue(field, v) {
    setValues((prev) => ({ ...prev, [field]: v }));
    setResult(null);
    setEvalError(null);
    setDemoSamples(null);
  }

  function fillSample(sample) {
    const next = {};
    for (const [field, v] of Object.entries(sample.facts)) {
      next[field] = typeof v === 'boolean' ? (v ? 'yes' : 'no') : String(v);
    }
    setValues(next);
    setEvaluationDate(sample.evaluation_date);
    setResult(null);
    setEvalError(null);
    setDemoSamples(null);
  }

  async function submit(e) {
    e.preventDefault();
    const { facts, problems } = buildFacts(fields, registry, values);
    if (problems.length) {
      setEvalError({
        title: `Please check “${problems[0]}”`,
        body: 'Enter a whole number of zero or more, or leave it blank if you don’t know.',
      });
      return;
    }
    setSubmitting(true);
    setEvalError(null);
    setDemoSamples(null);
    setResult(null);
    try {
      const r = await api.evaluate({ scheme_id: selectedId, facts, evaluation_date: evaluationDate || today });
      setResult({ ...r, evaluationDate: evaluationDate || today });
      requestAnimationFrame(() => resultRef.current?.scrollIntoView({ behavior: 'smooth', block: 'start' }));
    } catch (err) {
      if (err.status === DEMO_NO_MATCH) setDemoSamples(api.samples(selectedId));
      else setEvalError(errorText(err, 'evaluate', registry));
    } finally {
      setSubmitting(false);
    }
  }

  return (
    <div className="stack">
      <section className="card">
        <h2 className="card-title">Choose a scheme</h2>
        {listError && <ErrorNote error={listError} />}
        {!schemes && !listError && <Spinner label="Loading schemes…" />}
        {schemes && schemes.length === 0 && (
          <p className="muted">No schemes have been added yet. Use “Add scheme” to add one.</p>
        )}
        {schemes && schemes.length > 0 && (
          <div className="scheme-list" role="radiogroup" aria-label="Scheme">
            {schemes.map((s) => {
              const live = s.status === 'live';
              const on = s.scheme_id === selectedId;
              return (
                <button
                  key={s.scheme_id}
                  type="button"
                  role="radio"
                  aria-checked={on}
                  disabled={!live}
                  className={`scheme-option${on ? ' is-on' : ''}${live ? '' : ' is-disabled'}`}
                  onClick={() => live && pick(s.scheme_id)}
                >
                  <span className="scheme-radio" aria-hidden="true" />
                  <span className="scheme-body">
                    <span className="scheme-name">{s.name}</span>
                    <span className="scheme-meta">Rule v{s.version}</span>
                    {!live && (
                      <span className="scheme-reasons">
                        Under review, can’t be used yet
                        {reasons[s.scheme_id]?.length > 0 && (
                          <ul>
                            {reasons[s.scheme_id].map((r, i) => (
                              <li key={i}>{r}</li>
                            ))}
                          </ul>
                        )}
                      </span>
                    )}
                  </span>
                  {!live && <StatusBadge status={s.status} />}
                </button>
              );
            })}
          </div>
        )}
      </section>

      {selectedId && (
        <form className="card" onSubmit={submit} noValidate>
          <h2 className="card-title">About the applicant</h2>
          <p className="muted small">
            Only what this scheme’s rule asks about. Leave anything you don’t know blank; it won’t be
            treated as “no”.
          </p>
          {schemeLoading && <Spinner label="Loading the rule…" />}
          {schemeError && <ErrorNote error={schemeError} />}
          {scheme && (
            <>
              <FactForm fields={fields} registry={registry} values={values} onChange={setValue} today={today} />
              <div className="field field-date">
                <label htmlFor="evaluation-date">
                  Check as of
                  <span className="field-hint">
                    {MOCK_MODE ? 'Demo results are for this date' : 'Defaults to today'}
                  </span>
                </label>
                <input
                  id="evaluation-date"
                  type="date"
                  value={evaluationDate}
                  onChange={(e) => {
                    setEvaluationDate(e.target.value);
                    setResult(null);
                  }}
                />
              </div>
              {evalError && <ErrorNote error={evalError} />}
              {demoSamples && (
                <div className="demo-panel" role="status">
                  <p className="demo-title">In demo mode, try one of the sample applicants</p>
                  <p className="muted small">
                    Demo results were produced by the real evaluator for these answers, as of{' '}
                    {formatDate(MOCK_EVALUATION_DATE)}. Tap one to fill in the form, then check again.
                  </p>
                  <div className="demo-buttons">
                    {demoSamples.map((sample) => (
                      <button
                        key={sample.id}
                        type="button"
                        className="btn btn-secondary"
                        onClick={() => fillSample(sample)}
                      >
                        {sample.label}
                      </button>
                    ))}
                  </div>
                </div>
              )}
              <button type="submit" className="btn btn-primary" disabled={submitting}>
                {submitting ? <Spinner label="Checking…" /> : 'Check eligibility'}
              </button>
            </>
          )}
        </form>
      )}

      <div ref={resultRef}>
        {result && scheme && (
          <VerdictCard
            result={result}
            registry={registry}
            schemeName={selected?.name ?? selectedId}
            envelope={scheme.envelope}
            evaluationDate={result.evaluationDate}
          />
        )}
      </div>
    </div>
  );
}
