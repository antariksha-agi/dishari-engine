import { useMemo, useRef, useState } from 'react';
import { api, BOOK_LIMIT_BYTES, byteLength, jsonBody } from '../api.js';
import { Direction, Verdict, commonDirection } from '../components/common.jsx';
import { groupIndian, reviewWord, todayIso, verdictWord } from '../lib/format.js';
import { fieldLabel, nodeAt } from '../lib/rule.js';
import { PACK, PACK_LABEL } from '../pack.js';

const DISCRETION_NOTE = 'decided by the issuing authority';

function batchDirection(error) {
  const message = error.message || '';
  if (error.status === 413) {
    return 'This book is over 5 MB. Split it by branch and screen each part. Totals across the whole book will then be understated, and the report will say so.';
  }
  if (error.status === 415) return 'Send the book as CSV.';
  if (error.status === 422 && /^Row \d+/.test(message)) return 'Fix the cell named below in the export and drop it again.';
  if (error.status === 422 && /bank_profile/.test(message)) return 'Fix the bank profile named below. It must be {as_of, source, facts} with as_of on or before the evaluation date.';
  if (error.status === 422) return 'The server refused this book. Fix what the line below names and screen again.';
  if (error.status === 409 && /quarantined/.test(message)) return 'This rule was held back by the verifier. Choose another signed-off revision.';
  if (error.status === 409) return 'This rule was built on an older registry. Compile it again on the Circular step.';
  if (error.status === 404) return 'That revision is no longer on the server. Refresh the page and choose again.';
  if (error.status === 500 && /unsupported/i.test(message)) return 'The engine cannot run this stored rule. Tell the operator. Nothing was screened.';
  return commonDirection(error) || 'The book could not be screened. Give the operator the line below.';
}

function readProfile(text) {
  let parsed;
  try {
    parsed = JSON.parse(text);
  } catch {
    return { error: 'The bank profile is not valid JSON. Export it again as {as_of, source, facts}.' };
  }
  // A file that wraps the profile (as data/loan_book/bank_profile.json does) is unwrapped.
  if (parsed && typeof parsed === 'object' && parsed.bank_profile && typeof parsed.bank_profile === 'object') {
    parsed = parsed.bank_profile;
  }
  if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
    return { error: 'The bank profile must be a JSON object {as_of, source, facts}.' };
  }
  return { profile: parsed };
}

function rowClause(row, rule) {
  const sources = [];
  for (const item of row.decided_by_a || []) {
    const sentence = item?.source || item?.reason;
    if (sentence && !sources.includes(sentence)) sources.push(sentence);
  }
  if (sources.length) return sources.join(' | ');
  const info = Array.isArray(row.info_a) ? row.info_a : [];
  const discretion = (row.unknown_paths_a || []).some((path) => {
    const node = rule ? nodeAt(rule, path) : null;
    return node && 'discretion' in node;
  }) || info.includes(DISCRETION_NOTE);
  if (discretion) return 'An officer decides';
  return null;
}

export default function BookScreen({
  schemes, schemesError, registry, revisions, loadRevision, book, setBook, onTrace, present,
}) {
  const [file, setFile] = useState(null);
  const [profileFile, setProfileFile] = useState(null);
  const [running, setRunning] = useState(false);
  const [problem, setProblem] = useState(null);
  const tableRef = useRef(null);

  const approved = useMemo(() => {
    const byScheme = {};
    for (const id of PACK.schemes) {
      byScheme[id] = (schemes || []).filter((item) => item.scheme_id === id && item.review_state === 'approved');
    }
    return byScheme;
  }, [schemes]);
  const ready = PACK.schemes.filter((id) => approved[id].length);
  const versionOf = (id) => book.versions[id] ?? approved[id][0]?.version;

  const screen = async (event) => {
    event.preventDefault();
    setProblem(null);
    if (!book.evaluationDate) return setProblem({ text: 'Choose the evaluation date the book is screened on.' });
    if (!file) return setProblem({ text: 'Choose the bank\'s book (CSV, up to 5 MB).' });
    if (!ready.length) return setProblem({ text: 'No rule is signed off yet. Finish the Sign-off step first.' });

    let bankProfile = null;
    if (profileFile) {
      const read = readProfile(await profileFile.text());
      if (read.error) return setProblem({ text: read.error });
      bankProfile = read.profile;
    }
    const text = await file.text();
    const body = jsonBody(bankProfile ? { book: text, bank_profile: bankProfile } : { book: text });
    if (byteLength(body) > BOOK_LIMIT_BYTES) {
      return setProblem({ text: batchDirection({ status: 413 }) });
    }

    setRunning(true);
    const rules = ready.map((id) => ({ schemeId: id, version: versionOf(id) }));
    rules.forEach((ruleRef) => loadRevision(ruleRef.schemeId, ruleRef.version));
    const results = await Promise.all(rules.map(async (ruleRef) => {
      try {
        const data = await api.batch(ruleRef.schemeId, ruleRef.version, book.evaluationDate, body);
        return { ...ruleRef, data };
      } catch (error) {
        return { ...ruleRef, error };
      }
    }));
    setRunning(false);
    setBook((current) => ({
      ...current,
      results,
      bankProfile,
      ranOn: current.evaluationDate,
      fileName: file.name,
    }));
  };

  const flagged = useMemo(() => {
    const out = [];
    for (const result of book.results || []) {
      if (!result.data) continue;
      const rule = revisions[`${result.schemeId}@${result.version}`]?.data?.envelope?.rule;
      for (const row of result.data.rows || []) {
        out.push({ result, row, clause: rowClause(row, rule) });
      }
    }
    return out.sort((a, b) => (a.row.account_id < b.row.account_id ? -1 : a.row.account_id > b.row.account_id ? 1
      : a.result.schemeId.localeCompare(b.result.schemeId)));
  }, [book.results, revisions]);

  const open = ({ result, row }) => onTrace({
    schemeId: result.schemeId,
    version: result.version,
    accountId: row.account_id,
    verdict: row.verdict_a,
    items: row.decided_by_a || [],
    unknownPaths: row.unknown_paths_a || [],
    info: row.info_a || [],
    missing: row.missing || [],
    bankMissing: row.bank_profile_missing || [],
    bankProfile: book.bankProfile,
    evaluationDate: book.ranOn,
  });

  const moveRow = (event, index) => {
    const rows = tableRef.current?.querySelectorAll('tbody tr');
    if (!rows) return;
    let next = null;
    if (event.key === 'ArrowDown') next = Math.min(rows.length - 1, index + 1);
    else if (event.key === 'ArrowUp') next = Math.max(0, index - 1);
    else if (event.key === 'Home') next = 0;
    else if (event.key === 'End') next = rows.length - 1;
    else if (event.key === 'Enter' || event.key === ' ') {
      event.preventDefault();
      open(flagged[index]);
      return;
    }
    if (next === null) return;
    event.preventDefault();
    rows[next].focus();
  };

  const ran = (book.results || []).length > 0;

  return (
    <div className="screen book-screen">
      {!present && (
        <>
          <h1>Screen a book against the {PACK_LABEL}</h1>
          {schemesError && <Direction text={commonDirection(schemesError) || 'The scheme list could not be loaded.'} error={schemesError} />}
          {schemes && !ready.length && <Direction tone="info" text="No rule is signed off yet. Finish the Sign-off step first." />}

          <form className="book-form" onSubmit={screen}>
            <fieldset>
              <legend>Rules</legend>
              {PACK.schemes.map((id) => (
                <div key={id} className="rule-choice">
                  {approved[id].length ? (
                    <label>
                      <span>{id}</span>
                      <select
                        value={versionOf(id)}
                        onChange={(event) => setBook((current) => ({
                          ...current, versions: { ...current.versions, [id]: Number(event.target.value) },
                        }))}
                      >
                        {approved[id].map((item) => (
                          <option key={item.version} value={item.version}>v{item.version}, signed off</option>
                        ))}
                      </select>
                    </label>
                  ) : (
                    <p><span className="rule-id">{id}</span> has no signed-off revision yet, so it is left out.</p>
                  )}
                </div>
              ))}
            </fieldset>
            <label>
              <span>Evaluation date</span>
              <input
                type="date"
                required
                value={book.evaluationDate}
                onChange={(event) => setBook((current) => ({ ...current, evaluationDate: event.target.value }))}
              />
            </label>
            <label>
              <span>Book (canonical CSV, up to 5 MB)</span>
              <input type="file" accept=".csv,text/csv" onChange={(event) => setFile(event.target.files?.[0] || null)} />
            </label>
            <label>
              <span>Bank profile (JSON, optional; needed for limits that are a share of capital funds)</span>
              <input type="file" accept=".json,application/json"
                onChange={(event) => setProfileFile(event.target.files?.[0] || null)} />
            </label>
            <p className="hint">
              The files are read in this tab and sent only to the Dishari API. Nothing is stored there.
            </p>
            <div>
              <button type="submit" className="primary" disabled={running || !ready.length}>
                {running ? 'Screening the book' : 'Screen the book'}
              </button>
            </div>
            {problem && <Direction text={problem.text} error={problem.error} />}
          </form>

          {!ran && !problem && (
            <p className="empty">
              Choose the evaluation date, then the bank&apos;s book (CSV, up to 5 MB). The file stays in this tab and
              goes only to the Dishari API.
            </p>
          )}

          {ran && <RuleSummaries results={book.results} revisions={revisions} evaluationDate={book.ranOn} />}
        </>
      )}

      {ran && (
        <section className="flagged" aria-label="Flagged accounts">
          <h2>Flagged accounts{book.fileName && !present ? ` in ${book.fileName}` : ''}</h2>
          {flagged.length === 0 ? (
            <p className="empty">
              No account was flagged under these rules on this date. The counts above show what was screened.
            </p>
          ) : (
            <>
              <p className="hint">Choose a row to see the condition and the circular&apos;s wording behind it.</p>
              <table ref={tableRef} className="data-table">
                <thead>
                  <tr>
                    <th scope="col">Account</th>
                    <th scope="col">Rule</th>
                    <th scope="col">Verdict</th>
                    <th scope="col">Clause</th>
                  </tr>
                </thead>
                <tbody>
                  {flagged.map((entry, index) => (
                    <tr
                      key={`${entry.result.schemeId}|${entry.row.account_id}`}
                      tabIndex={index === 0 ? 0 : -1}
                      onClick={() => open(entry)}
                      onKeyDown={(event) => moveRow(event, index)}
                      aria-label={`Account ${entry.row.account_id}, ${entry.result.schemeId}, ${verdictWord(entry.row.verdict_a)}. Open its trace.`}
                    >
                      <td className="mono">{entry.row.account_id}</td>
                      <td>{entry.result.schemeId} v{entry.result.version}</td>
                      <td><Verdict verdict={entry.row.verdict_a}>{verdictWord(entry.row.verdict_a)}</Verdict></td>
                      <td className="clause">
                        {entry.clause || (entry.row.missing?.length
                          ? `Book lacks ${entry.row.missing.map((name) => fieldLabel(registry, name)).join(', ')}`
                          : entry.row.bank_profile_missing?.length
                            ? `Bank profile lacks ${entry.row.bank_profile_missing.map((name) => fieldLabel(registry, name)).join(', ')}`
                            : 'No clause given')}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </>
          )}
        </section>
      )}
    </div>
  );
}

function RuleSummaries({ results, revisions, evaluationDate }) {
  return (
    <section className="summaries" aria-label="Counts per rule">
      <h2>Counts per rule</h2>
      <table className="data-table counts">
        <thead>
          <tr>
            <th scope="col">Rule</th>
            <th scope="col" className="num">Screened</th>
            <th scope="col" className="num">Eligible</th>
            <th scope="col" className="num">Not eligible</th>
            <th scope="col" className="num">Insufficient data</th>
            <th scope="col" className="num">Row errors</th>
          </tr>
        </thead>
        <tbody>
          {results.filter((result) => result.data).map((result) => {
            const summary = result.data.summary || {};
            const verdicts = summary.verdicts || {};
            const count = (value) => (typeof value === 'number' ? groupIndian(value) : '');
            return (
              <tr key={result.schemeId}>
                <th scope="row">{result.schemeId} v{result.version}</th>
                <td className="num">{count(summary.total)}</td>
                <td className="num">{count(verdicts.eligible)}</td>
                <td className="num">{count(verdicts.not_eligible)}</td>
                <td className="num">{count(verdicts.insufficient_data)}</td>
                <td className="num">{count(summary.errors)}</td>
              </tr>
            );
          })}
        </tbody>
      </table>

      {results.map((result) => {
        const revision = revisions[`${result.schemeId}@${result.version}`]?.data;
        const scheme = result.data?.scheme_a;
        return (
          <div key={result.schemeId} className="rule-result">
            <h3>{result.schemeId} v{result.version}</h3>
            <p className="provenance">
              {reviewWord(scheme?.review_state || 'approved')} · evaluated on {evaluationDate} · source{' '}
              <span className="hash">{revision?.envelope?.source_hash || 'hash not available from this server'}</span>
            </p>
            {result.error && <Direction text={batchDirection(result.error)} error={result.error} />}
            {(result.data?.warnings || []).map((warning) => (
              <p key={warning} className="warning">{warning}</p>
            ))}
            {(result.data?.bank_profile_notes || []).map((note) => (
              <p key={note} className="note">{note}</p>
            ))}
            {(result.data?.errors || []).length > 0 && (
              <details>
                <summary>{result.data.errors.length} rows could not be read</summary>
                <ul>
                  {result.data.errors.map((error) => (
                    <li key={`${error.account_id}|${error.message}`}><span className="mono">{error.account_id}</span>: {error.message}</li>
                  ))}
                </ul>
              </details>
            )}
          </div>
        );
      })}
      <p className="hint">Analysis, not a decision. Nothing was stored, so there is no proof entry to cite.</p>
    </section>
  );
}

export function initialBook() {
  return { evaluationDate: todayIso(), versions: {}, results: [], bankProfile: null, ranOn: null, fileName: null };
}
