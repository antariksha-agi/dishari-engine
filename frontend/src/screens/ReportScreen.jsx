import { useMemo } from 'react';
import { Hash, Verdict } from '../components/common.jsx';
import Icon from '../components/Icon.jsx';
import { bookFinding, bookTotals } from '../lib/book.js';
import { groupIndian, longDate, todayIso, verdictWord } from '../lib/format.js';
import { PACK_LABEL } from '../pack.js';
import { rowClause } from './BookScreen.jsx';

// A printable exception report of the last screening held in this tab. Nothing here is stored:
// it is an analysis to act on, not a decision, and it says how to reproduce it.

function csvCell(value) {
  const text = value === null || value === undefined ? '' : String(value);
  return /[",\r\n]/.test(text) ? `"${text.replace(/"/g, '""')}"` : text;
}

export default function ReportScreen({ schemes, registry, revisions, book, onGo }) {
  const results = book.results || [];
  const totals = useMemo(() => bookTotals(results), [results]);
  const nameOf = (id) => (schemes || []).find((item) => item.scheme_id === id)?.name || id;

  const groups = useMemo(() => {
    const byKey = new Map();
    for (const result of results) {
      if (!result.data) continue;
      const rule = revisions[`${result.schemeId}@${result.version}`]?.data?.envelope?.rule;
      for (const row of result.data.rows || []) {
        const clause = rowClause(row, rule, registry);
        const key = `${result.schemeId}@${result.version}|${clause.text}`;
        if (!byKey.has(key)) byKey.set(key, { key, result, clause, rows: [] });
        byKey.get(key).rows.push(row);
      }
    }
    const list = [...byKey.values()];
    for (const group of list) group.rows.sort((a, b) => a.account_id.localeCompare(b.account_id));
    return list.sort((a, b) => a.result.schemeId.localeCompare(b.result.schemeId)
      || b.rows.length - a.rows.length || a.clause.text.localeCompare(b.clause.text));
  }, [results, revisions, registry]);

  if (!results.length) {
    return (
      <div className="screen report-screen">
        <header className="page-head"><div><h1>Exception report</h1></div></header>
        <p className="panel empty">Screen a book first. The report is built from the last screening in this tab.</p>
        <button type="button" className="primary" onClick={() => onGo('book')}>Go to the Book step<Icon name="right" /></button>
      </div>
    );
  }

  const ruleList = results.filter((result) => result.data)
    .map((result) => `${result.schemeId} v${result.version}`).join(' and ');

  const downloadCsv = () => {
    const header = ['rule', 'version', 'account_id', 'verdict', 'what_the_book_shows', 'clause'];
    const lines = [header.join(',')];
    for (const group of groups) {
      for (const row of group.rows) {
        lines.push([
          group.result.schemeId, group.result.version, row.account_id, verdictWord(row.verdict_a),
          bookFinding(row, registry) || group.clause.note || '', group.clause.text,
        ].map(csvCell).join(','));
      }
    }
    const blob = new Blob([`${lines.join('\r\n')}\r\n`], { type: 'text/csv;charset=utf-8' });
    const url = URL.createObjectURL(blob);
    const link = document.createElement('a');
    link.href = url;
    link.download = `exception-report-${book.ranOn || todayIso()}.csv`;
    document.body.appendChild(link);
    link.click();
    link.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  };

  return (
    <div className="screen report-screen">
      <div className="report-actions">
        <button type="button" className="primary" onClick={() => window.print()}><Icon name="file" />Print or save as PDF</button>
        <button type="button" onClick={downloadCsv}>Download CSV</button>
      </div>

      <article className="report panel">
        <header className="report-head">
          <p className="report-kicker">Dishari</p>
          <h1>Exception report: {PACK_LABEL}</h1>
          <dl className="report-facts">
            <div><dt>Book</dt><dd>{book.fileName || 'Uploaded book'}</dd></div>
            <div><dt>Evaluated as of</dt><dd>{longDate(book.ranOn)}</dd></div>
            <div><dt>Prepared on</dt><dd>{longDate(todayIso())}</dd></div>
            {totals && <div><dt>Accounts screened</dt><dd>{groupIndian(totals.screened)}</dd></div>}
            {totals && <div><dt>Accounts flagged</dt><dd>{groupIndian(totals.flagged)}</dd></div>}
          </dl>
        </header>

        <section className="report-section">
          <h2>Rules applied</h2>
          <table className="data-table counts">
            <thead>
              <tr>
                <th scope="col">Rule</th>
                <th scope="col">Review</th>
                <th scope="col" className="num">Screened</th>
                <th scope="col" className="num">Not eligible</th>
                <th scope="col" className="num">Insufficient data</th>
                <th scope="col" className="num">Row errors</th>
                <th scope="col">Source</th>
              </tr>
            </thead>
            <tbody>
              {results.map((result) => {
                const summary = result.data?.summary || {};
                const verdicts = summary.verdicts || {};
                const count = (value) => (typeof value === 'number' ? groupIndian(value) : '');
                const details = revisions[`${result.schemeId}@${result.version}`]?.data;
                return (
                  <tr key={result.schemeId}>
                    <th scope="row">
                      <span className="rule-id">{result.schemeId} v{result.version}</span>
                      <span className="rule-name">{nameOf(result.schemeId)}</span>
                    </th>
                    <td>{result.error ? 'Not screened' : 'Signed off'}</td>
                    <td className="num">{count(summary.total)}</td>
                    <td className="num">{count(verdicts.not_eligible)}</td>
                    <td className="num">{count(verdicts.insufficient_data)}</td>
                    <td className="num">{count(summary.errors)}</td>
                    <td>{details?.envelope?.source_hash ? <Hash value={details.envelope.source_hash} /> : 'Not available'}</td>
                  </tr>
                );
              })}
            </tbody>
          </table>
          {results.flatMap((result) => (result.data?.warnings || []).map((warning) => {
            const partial = /^Partial book:\s*/.exec(warning);
            const body = partial ? warning.slice(partial[0].length) : warning;
            return (
              <div key={`${result.schemeId}|${warning}`} className="book-warning">
                <h4>{partial ? 'Partial book' : 'Before you rely on these counts'} ({result.schemeId})</h4>
                <p>{body.charAt(0).toUpperCase() + body.slice(1)}</p>
              </div>
            );
          }))}
        </section>

        <section className="report-section">
          <h2>Flagged accounts, by the wording that flags them</h2>
          {groups.length === 0 && <p>No account was flagged under these rules on this date.</p>}
          {groups.map((group) => (
            <section key={group.key} className="report-group">
              <p className="clause-meta">
                <span className="rule-id">{group.result.schemeId} v{group.result.version}</span>
                <span>{groupIndian(group.rows.length)} {group.rows.length === 1 ? 'account' : 'accounts'}</span>
              </p>
              {group.clause.quote
                ? (group.clause.parts || [group.clause.text]).map((part) => <p key={part} className="clause-text">{part}</p>)
                : <p className="clause-plain">{group.clause.text}</p>}
              {group.clause.note && <p className="hint">{group.clause.note}</p>}
              <table className="data-table report-accounts">
                <thead>
                  <tr>
                    <th scope="col">Account</th>
                    <th scope="col">What the book shows</th>
                    <th scope="col">Verdict</th>
                  </tr>
                </thead>
                <tbody>
                  {group.rows.map((row) => (
                    <tr key={row.account_id}>
                      <td className="mono">{row.account_id}</td>
                      <td>{bookFinding(row, registry) || '—'}</td>
                      <td><Verdict verdict={row.verdict_a}>{verdictWord(row.verdict_a)}</Verdict></td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </section>
          ))}
        </section>

        <footer className="report-foot">
          <p>
            Draft. This is an analysis to act on, not a decision, and nothing was stored. To reproduce it, screen{' '}
            {book.fileName || 'the same book'} against {ruleList} as of {longDate(book.ranOn)}.
          </p>
        </footer>
      </article>
    </div>
  );
}
