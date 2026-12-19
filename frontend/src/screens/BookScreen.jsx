import { useMemo, useRef, useState } from 'react';
import { api, BOOK_LIMIT_BYTES, byteLength, jsonBody } from '../api.js';
import { Direction, Hash, Verdict, commonDirection } from '../components/common.jsx';
import Icon from '../components/Icon.jsx';
import { bookFinding, bookTotals } from '../lib/book.js';
import { groupIndian, longDate, todayIso, verdictWord } from '../lib/format.js';
import { fieldLabel, nodeAt } from '../lib/rule.js';
import { plainText } from '../lib/wording.js';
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

/**
 * What a flagged row is grouped under: {text, quote, note}. quote is true when text is the
 * circular's own wording (shown in Literata). Discretion and missing-data rows group under the
 * quote of the condition that could not be decided.
 */
export function rowClause(row, rule, registry) {
  const sources = [];
  let closed = null;
  for (const item of row.decided_by_a || []) {
    if (typeof item?.reason === 'string') closed = item.reason;
    else if (item?.source && !sources.includes(item.source)) sources.push(item.source);
  }
  if (sources.length) return { text: sources.join(' | '), parts: sources, quote: true, note: null };
  if (closed) return { text: 'The scheme was not open on the evaluation date.', quote: false, note: null };

  const nodes = (row.unknown_paths_a || []).map((path) => (rule ? nodeAt(rule, path) : null)).filter(Boolean);
  const discretion = nodes.find((node) => 'discretion' in node);
  if (discretion?.source) return { text: discretion.source, parts: [discretion.source], quote: true, note: 'An officer decides.' };
  const unknown = [];
  for (const node of nodes) if (node.source && !unknown.includes(node.source)) unknown.push(node.source);
  if (unknown.length) return { text: unknown.join(' | '), parts: unknown, quote: true, note: 'The book has no value for this condition.' };

  const info = Array.isArray(row.info_a) ? row.info_a : [];
  if (info.includes(DISCRETION_NOTE)) return { text: 'An officer decides.', quote: false, note: null };
  const labels = (names) => names.map((name) => fieldLabel(registry, name)).join(', ');
  if (row.missing?.length) return { text: `The book lacks ${labels(row.missing)}.`, quote: false, note: null };
  if (row.bank_profile_missing?.length) {
    return { text: `The bank profile lacks ${labels(row.bank_profile_missing)}.`, quote: false, note: null };
  }
  return { text: 'The server gave no clause for these accounts.', quote: false, note: null };
}

export default function BookScreen({
  schemes, schemesError, registry, revisions, loadRevision, book, setBook, onTrace, present,
}) {
  const [file, setFile] = useState(null);
  const [profileFile, setProfileFile] = useState(null);
  const [running, setRunning] = useState(false);
  const [problem, setProblem] = useState(null);
  const [only, setOnly] = useState(null); // a verdict to show alone, or null for all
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
    setOnly(null);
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

  // Flagged rows grouped by rule and clause; within a group, by account. Groups with more accounts first.
  const groups = useMemo(() => {
    const byKey = new Map();
    for (const result of book.results || []) {
      if (!result.data) continue;
      const rule = revisions[`${result.schemeId}@${result.version}`]?.data?.envelope?.rule;
      for (const row of result.data.rows || []) {
        const clause = rowClause(row, rule, registry);
        const key = `${result.schemeId}@${result.version}|${clause.text}`;
        if (!byKey.has(key)) byKey.set(key, { key, result, clause, entries: [] });
        byKey.get(key).entries.push({ result, row });
      }
    }
    const list = [...byKey.values()];
    for (const group of list) group.entries.sort((a, b) => a.row.account_id.localeCompare(b.row.account_id));
    // In Present mode the group decided by a threshold (worked arithmetic) leads.
    const arithmetic = (group) => (present && group.entries.some(({ row }) => (row.decided_by_a || []).some(
      (item) => typeof item?.threshold === 'string'))) ? 0 : 1;
    return list.sort((a, b) => arithmetic(a) - arithmetic(b)
      || a.result.schemeId.localeCompare(b.result.schemeId)
      || b.entries.length - a.entries.length || a.clause.text.localeCompare(b.clause.text));
  }, [book.results, revisions, registry, present]);
  const shown = useMemo(() => (only
    ? groups.map((group) => ({ ...group, entries: group.entries.filter(({ row }) => row.verdict_a === only) }))
      .filter((group) => group.entries.length)
    : groups), [groups, only]);
  const flagged = useMemo(() => shown.flatMap((group) => group.entries), [shown]);
  const totals = useMemo(() => bookTotals(book.results), [book.results]);
  const nameOf = (id) => (schemes || []).find((item) => item.scheme_id === id)?.name;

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
    const rows = tableRef.current?.querySelectorAll('tbody tr[data-row]');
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
        <header className="page-head">
          <div>
            <h1>Screen a loan book</h1>
            <p className="lead">Every account is checked against the signed-off rules of the {PACK_LABEL}.</p>
          </div>
        </header>
      )}
      <div className={present ? undefined : 'book-layout'}>
        {!present && (
          <form className="panel book-form" onSubmit={screen}>
            {schemesError && <Direction text={commonDirection(schemesError) || 'The scheme list could not be loaded.'} error={schemesError} />}
            {schemes && !ready.length && <Direction tone="info" text="No rule is signed off yet. Finish the Sign-off step first." />}
            <FileDrop
              label="Loan book"
              hint="Canonical CSV, up to 5 MB"
              accept=".csv,text/csv"
              file={file}
              onFile={setFile}
            />
            <FileDrop
              label="Bank profile"
              optional
              hint="JSON. Needed for limits set as a share of capital funds"
              accept=".json,application/json"
              file={profileFile}
              onFile={setProfileFile}
            />
            <label>
              <span>Evaluation date</span>
              <input
                type="date"
                required
                value={book.evaluationDate}
                onChange={(event) => setBook((current) => ({ ...current, evaluationDate: event.target.value }))}
              />
            </label>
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
            <button type="submit" className="primary" disabled={running || !ready.length}>
              {running ? 'Screening the book' : 'Screen the book'}
            </button>
            {problem && <Direction text={problem.text} error={problem.error} />}
            <p className="hint form-note">
              <Icon name="lock" size={14} />
              <span>The files are read in this tab and sent only to the Dishari API. Nothing is stored there.</span>
            </p>
          </form>
        )}

        <div className="book-results">
          {!ran && !present && (
            <section className="panel book-empty" aria-label="What screening gives you">
              <h2>Results appear here</h2>
              <p>Add the bank&apos;s book, check the date, then screen it.</p>
              <dl className="points">
                <div><dt>Counts</dt><dd>Accounts screened and flagged under each rule.</dd></div>
                <div><dt>Flagged accounts</dt><dd>Grouped by the clause in the circular they fall under.</dd></div>
                <div><dt>The trace</dt><dd>A line from each account to the sentence that decided it.</dd></div>
              </dl>
              {ready.length > 0 && (
                <>
                  <h3>Rules in this pack</h3>
                  <ul className="pack-list">
                    {ready.map((id) => (
                      <li key={id}><span>{nameOf(id) || id}</span><span className="rule-id">{id} v{versionOf(id)}</span></li>
                    ))}
                  </ul>
                </>
              )}
            </section>
          )}

          {ran && totals && <Totals totals={totals} only={only} onOnly={setOnly} />}
          {ran && !present && (
            <RuleSummaries
              results={book.results}
              revisions={revisions}
              evaluationDate={book.ranOn}
              registry={registry}
              nameOf={nameOf}
            />
          )}

          {ran && totals && (
            <section className="flagged" aria-label="Flagged accounts">
              <div className="section-head">
                <h2>{only ? `${verdictWord(only)} accounts` : 'Flagged accounts'}{book.fileName && !present ? ` in ${book.fileName}` : ''}</h2>
                {flagged.length > 0 && <p className="hint">Choose an account to see the wording behind it.</p>}
              </div>
              {flagged.length === 0 ? (
                <p className="panel empty">
                  No account was flagged under these rules on this date. The counts above show what was screened.
                </p>
              ) : (
                <div className="panel clause-list" ref={tableRef}>
                  {(() => {
                    let index = -1;
                    return shown.map((group) => (
                      <section key={group.key} className="clause-group" aria-label={`${group.entries.length} accounts under one clause`}>
                        <div className="clause">
                          <p className="clause-meta">
                            <span className="rule-id">{group.result.schemeId} v{group.result.version}</span>
                            <span>{groupIndian(group.entries.length)} {group.entries.length === 1 ? 'account' : 'accounts'}</span>
                          </p>
                          {group.clause.quote
                            ? (group.clause.parts || [group.clause.text]).map((part) => (
                              <p key={part} className="clause-text">{part}</p>
                            ))
                            : <p className="clause-plain">{group.clause.text}</p>}
                        </div>
                        <table className="data-table accounts">
                          <colgroup>
                            <col className="col-account" /><col /><col className="col-verdict" /><col className="col-open" />
                          </colgroup>
                          <thead className="visually-hidden">
                            <tr>
                              <th scope="col">Account</th>
                              <th scope="col">What the book shows</th>
                              <th scope="col">Verdict</th>
                              <th scope="col">Open</th>
                            </tr>
                          </thead>
                          <tbody>
                            {group.entries.map((entry) => {
                              index += 1;
                              const at = index;
                              return (
                                <tr
                                  key={entry.row.account_id}
                                  data-row
                                  tabIndex={at === 0 ? 0 : -1}
                                  onClick={() => open(entry)}
                                  onKeyDown={(event) => moveRow(event, at)}
                                  aria-label={`Account ${entry.row.account_id}, ${verdictWord(entry.row.verdict_a)}. Open its trace.`}
                                >
                                  <td className="mono account-id">{entry.row.account_id}</td>
                                  <td className="finding">{bookFinding(entry.row, registry) || group.clause.note}</td>
                                  <td className="verdict-cell"><Verdict verdict={entry.row.verdict_a}>{verdictWord(entry.row.verdict_a)}</Verdict></td>
                                  <td className="row-arrow"><Icon name="right" /></td>
                                </tr>
                              );
                            })}
                          </tbody>
                        </table>
                      </section>
                    ));
                  })()}
                </div>
              )}
            </section>
          )}
        </div>
      </div>
    </div>
  );
}

/** A file input that also takes a dropped file: the native input covers the whole target. */
function FileDrop({ label, hint, optional, accept, file, onFile }) {
  return (
    <label className={`file-drop${file ? ' has-file' : ''}`}>
      <span>{label}{optional && <em> (optional)</em>}</span>
      <span className="file-target">
        <Icon name={file ? 'check' : 'file'} size={18} />
        <span className="file-words">
          <span className="file-name">{file ? file.name : 'Choose a file or drop it here'}</span>
          <span className="file-hint">{file ? sizeText(file.size) : hint}</span>
        </span>
        <input type="file" accept={accept} onChange={(event) => onFile(event.target.files?.[0] || null)} />
      </span>
    </label>
  );
}

function sizeText(bytes) {
  if (bytes < 1024) return `${bytes} bytes`;
  return bytes < 1024 * 1024 ? `${Math.round(bytes / 1024)} KB` : `${(bytes / 1024 / 1024).toFixed(1)} MB`;
}

/** Distinct accounts over every rule. The flagged figures filter the list below. */
function Totals({ totals, only, onOnly }) {
  const choices = [
    [null, 'Flagged', totals.flagged],
    ['not_eligible', 'Not eligible', totals.notEligible],
    ['insufficient_data', 'Insufficient data', totals.insufficient],
  ];
  return (
    <section className="panel totals" aria-label="Totals over all rules">
      <p className="total">
        <span className="total-label">Accounts screened</span>
        <span className="total-figure">{groupIndian(totals.screened)}</span>
      </p>
      {choices.map(([verdict, label, count]) => (
        <button
          key={label}
          type="button"
          className={`total total-${verdict || 'all'}`}
          aria-pressed={only === verdict}
          disabled={count === 0}
          onClick={() => onOnly(verdict)}
        >
          <span className="total-label">{label}</span>
          <span className="total-figure">{groupIndian(count)}</span>
        </button>
      ))}
    </section>
  );
}

function RuleSummaries({ results, revisions, evaluationDate, registry, nameOf }) {
  const words = (text) => plainText(text, registry, null);
  return (
    <section className="summaries" aria-label="Counts per rule">
      <div className="section-head">
        <h2>Counts per rule</h2>
        <p className="hint">Evaluated as of {longDate(evaluationDate)}</p>
      </div>
      <div className="panel table-scroll">
      <table className="data-table counts">
        <thead>
          <tr>
            <th scope="col">Rule</th>
            <th scope="col" className="num">Screened</th>
            <th scope="col" className="num">Eligible</th>
            <th scope="col" className="num">Not eligible</th>
            <th scope="col" className="num">Insufficient data</th>
            <th scope="col" className="num">Row errors</th>
            <th scope="col">Source</th>
          </tr>
        </thead>
        <tbody>
          {results.filter((result) => result.data).map((result) => {
            const summary = result.data.summary || {};
            const verdicts = summary.verdicts || {};
            const count = (value) => (typeof value === 'number' ? groupIndian(value) : '');
            const hash = revisions[`${result.schemeId}@${result.version}`]?.data?.envelope?.source_hash;
            return (
              <tr key={result.schemeId}>
                <th scope="row">
                  <span className="rule-id">{result.schemeId} v{result.version}</span>
                  <span className="rule-name">{nameOf(result.schemeId)}</span>
                </th>
                <td className="num">{count(summary.total)}</td>
                <td className="num">{count(verdicts.eligible)}</td>
                <td className="num">{count(verdicts.not_eligible)}</td>
                <td className="num">{count(verdicts.insufficient_data)}</td>
                <td className="num">{count(summary.errors)}</td>
                <td>{hash ? <Hash value={hash} /> : 'Not available from this server'}</td>
              </tr>
            );
          })}
        </tbody>
      </table>
      </div>

      {results.map((result) => {
        const warnings = result.data?.warnings || [];
        const notes = result.data?.bank_profile_notes || [];
        const errors = result.data?.errors || [];
        if (!result.error && !warnings.length && !notes.length && !errors.length) return null;
        return (
          <div key={result.schemeId} className="rule-result">
            <h3>{result.schemeId} v{result.version}</h3>
            {result.error && <Direction text={batchDirection(result.error)} error={result.error} />}
            {warnings.map((warning) => {
              // "Partial book: ..." becomes the heading; the rest of the server text is shown verbatim.
              const partial = /^Partial book:\s*/.exec(warning);
              return (
                <div key={warning} className="book-warning">
                  <h4>{partial ? 'Partial book' : 'Before you rely on these counts'}</h4>
                  <p>{partial ? capitalise(warning.slice(partial[0].length)) : warning}</p>
                </div>
              );
            })}
            {notes.map((note) => <p key={note} className="note">{words(note)}</p>)}
            {errors.length > 0 && (
              <details>
                <summary>{groupIndian(errors.length)} {errors.length === 1 ? 'row' : 'rows'} could not be read</summary>
                <ul>
                  {errors.map((error) => (
                    <li key={`${error.account_id}|${error.message}`}>
                      <span className="mono">{error.account_id}</span>: {words(error.message)}
                    </li>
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

function capitalise(text) {
  return text ? text.charAt(0).toUpperCase() + text.slice(1) : text;
}

export function initialBook() {
  return { evaluationDate: todayIso(), versions: {}, results: [], bankProfile: null, ranOn: null, fileName: null };
}
