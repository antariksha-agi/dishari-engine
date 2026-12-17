import { useEffect, useMemo, useRef, useState } from 'react';
import CircularPane from '../components/CircularPane.jsx';
import RuleTree from '../components/RuleTree.jsx';
import TraceLine from '../components/TraceLine.jsx';
import { Direction, Verdict, commonDirection } from '../components/common.jsx';
import { isRupeeField, groupIndian, reviewWord, rupees, verdictWord } from '../lib/format.js';
import {
  arithmeticText, fieldLabel, fieldMeta, nodeAt, opWords, ruleRows, utf16Spans, valueText,
} from '../lib/rule.js';

function revisionDirection(error) {
  if (error.status === 404 && /route not found/i.test(error.message)) {
    return 'This server cannot return a single revision. Run a Dishari API build that serves GET /schemes/{id}/{version}.';
  }
  if (error.status === 404) return 'That revision does not exist. Choose another version.';
  if (error.status === 422) return 'That scheme identifier is not valid. Choose a scheme from the list.';
  return commonDirection(error) || 'The rule could not be loaded. Give the operator the line below.';
}

function factText(registry, field, fact) {
  if (fact === undefined || fact === null) return 'no value';
  if (typeof fact === 'boolean') return fact ? 'yes' : 'no';
  if (typeof fact === 'number') return isRupeeField(fieldMeta(registry, field)) ? rupees(fact) : groupIndian(fact);
  return String(fact);
}

/** The reasons a flagged row gives, each with the path it lights (or null). */
function traceReasons(focus, rule, registry) {
  const reasons = [];
  for (const item of focus.items || []) {
    if (item && typeof item.reason === 'string') {
      const openDates = [item.valid_from && `from ${item.valid_from}`, item.valid_to && `to ${item.valid_to}`]
        .filter(Boolean).join(' ');
      reasons.push({
        path: null,
        text: `The scheme was not open on ${item.evaluation_date}${openDates ? ` (open ${openDates})` : ''}. This comes from the rule's dates, not from a sentence, so there is no line to draw.`,
      });
      continue;
    }
    if (!item || typeof item.field !== 'string') continue;
    const value = valueText(item, registry);
    const negated = item.negated ? ' (under a "not")' : '';
    reasons.push({
      path: item.leaf_path || null,
      text: `${fieldLabel(registry, item.field)} ${opWords(item.op)}${value ? ` ${value}` : ''}${negated}. The book has ${factText(registry, item.field, item.fact)}.`,
      sum: arithmeticText(item, registry, focus.bankProfile),
      missingPath: !item.leaf_path,
    });
  }
  for (const path of focus.unknownPaths || []) {
    const node = rule ? nodeAt(rule, path) : null;
    if (node && 'discretion' in node) {
      reasons.push({ path, text: `An officer decides: ${node.discretion}`, quote: node.source, discretion: true });
    } else if (node && 'field' in node) {
      reasons.push({ path, text: `${fieldLabel(registry, node.field)}: the book has no value for this condition.` });
    } else {
      reasons.push({ path, text: `Condition ${path} could not be decided.` });
    }
  }
  return reasons;
}

export default function RuleScreen({
  schemes, schemesError, registry, selection, onSelect, revisions, loadRevision, focus, present,
}) {
  const [selectedPath, setSelectedPath] = useState(null);
  const [clicks, setClicks] = useState(0);
  const panesRef = useRef(null);

  const key = selection ? `${selection.schemeId}@${selection.version}` : null;
  const entry = key ? revisions[key] : null;
  const details = entry?.data || null;

  useEffect(() => {
    if (selection) loadRevision(selection.schemeId, selection.version);
  }, [key]); // eslint-disable-line react-hooks/exhaustive-deps

  // A trace request from the Book step: open that revision and light its first reason.
  const activeFocus = focus && selection && focus.schemeId === selection.schemeId
    && focus.version === selection.version ? focus : null;
  useEffect(() => {
    if (!focus) return;
    const first = (focus.items || []).find((item) => item?.leaf_path)?.leaf_path
      || (focus.unknownPaths || [])[0] || null;
    setSelectedPath(first);
    setClicks((n) => n + 1);
  }, [focus?.nonce]); // eslint-disable-line react-hooks/exhaustive-deps

  const choose = (path) => {
    setSelectedPath(path);
    setClicks((n) => n + 1);
  };

  const rule = details?.envelope?.rule;
  const rows = useMemo(() => (rule ? ruleRows(rule) : []), [rule]);
  const sourceText = typeof details?.source_text === 'string' ? details.source_text : '';
  const quotes = details && details.leaf_quotes && typeof details.leaf_quotes === 'object' ? details.leaf_quotes : null;
  const spans = useMemo(
    () => (quotes && selectedPath ? utf16Spans(sourceText, quotes[selectedPath]) : []),
    [quotes, selectedPath, sourceText],
  );
  const drawKey = details && selectedPath && spans.length ? `${key}|${selectedPath}|${clicks}` : null;

  const schemeIds = useMemo(() => {
    const seen = new Map();
    for (const item of schemes || []) if (!seen.has(item.scheme_id)) seen.set(item.scheme_id, item.name);
    return [...seen.entries()];
  }, [schemes]);
  const versions = (schemes || []).filter((item) => item.scheme_id === selection?.schemeId);

  const reasons = activeFocus ? traceReasons(activeFocus, rule, registry) : [];
  const selectedRow = rows.find((row) => row.path === selectedPath);

  let paneNote = null;
  if (details && !quotes) paneNote = 'The server sent no quote positions for this revision, so no wording can be lit.';
  else if (details && selectedRow && !spans.length && selectedRow.kind !== 'group' && selectedRow.kind !== 'not') {
    paneNote = 'The server gave no position in the circular for this condition.';
  }

  return (
    <div className="screen rule-screen">
      {!present && (
        <div className="picker" role="group" aria-label="Choose a rule">
          <label>
            <span>Scheme</span>
            <select
              value={selection?.schemeId || ''}
              onChange={(event) => {
                const id = event.target.value;
                const newest = (schemes || []).find((item) => item.scheme_id === id);
                if (newest) onSelect({ schemeId: id, version: newest.version });
                setSelectedPath(null);
              }}
            >
              <option value="" disabled>Choose a scheme</option>
              {schemeIds.map(([id, name]) => <option key={id} value={id}>{name} ({id})</option>)}
            </select>
          </label>
          <label>
            <span>Version</span>
            <select
              value={selection ? String(selection.version) : ''}
              disabled={!versions.length}
              onChange={(event) => {
                onSelect({ schemeId: selection.schemeId, version: Number(event.target.value) });
                setSelectedPath(null);
              }}
            >
              {!versions.length && <option value="">None</option>}
              {versions.map((item) => (
                <option key={item.version} value={item.version}>
                  v{item.version}, {reviewWord(item.review_state).toLowerCase()}
                </option>
              ))}
            </select>
          </label>
        </div>
      )}

      {schemesError && <Direction text={commonDirection(schemesError) || 'The scheme list could not be loaded.'} error={schemesError} />}
      {schemes && !schemes.length && <Direction tone="info" text="Compile a circular first. Its rule appears here." />}
      {schemes && schemes.length > 0 && !selection && (
        <p className="empty">Choose a scheme and version. Its conditions appear here beside the circular.</p>
      )}
      {entry?.error && <Direction text={revisionDirection(entry.error)} error={entry.error} />}
      {entry?.loading && <p className="empty" role="status">Loading the rule.</p>}

      {details && (
        <>
          <div className="revision-line">
            <h1>{details.envelope?.scheme_id || selection.schemeId} v{details.version ?? selection.version}</h1>
            <p>
              {reviewWord(details.review_state)}
              {details.author ? `, written by ${details.author}` : ''}
              {details.envelope?.source_hash && <> Â· <span className="hash">{details.envelope.source_hash}</span></>}
            </p>
          </div>

          {activeFocus && (
            <section className="trace-panel" aria-label="Why this account was flagged">
              <h2>
                Account {activeFocus.accountId}:{' '}
                <Verdict verdict={activeFocus.verdict}>{verdictWord(activeFocus.verdict)}</Verdict>
                {activeFocus.evaluationDate ? ` on ${activeFocus.evaluationDate}` : ''}
              </h2>
              {!reasons.length && (
                <p>
                  The server gave no condition for this row
                  {activeFocus.missing?.length ? `; the book lacks ${activeFocus.missing.map((name) => fieldLabel(registry, name)).join(', ')}` : ''}.
                </p>
              )}
              <ul className="reasons">
                {reasons.map((reason, index) => (
                  <li key={index}>
                    {reason.path ? (
                      <button type="button" className={`link${reason.path === selectedPath ? ' current' : ''}`}
                        onClick={() => choose(reason.path)}>
                        {reason.text}
                      </button>
                    ) : <span>{reason.text}</span>}
                    {reason.sum && <span className="leaf-sum">{reason.sum}</span>}
                    {reason.quote && <q className="quote">{reason.quote}</q>}
                    {reason.missingPath && <span className="server-line">The server gave no leaf path for this item, so it cannot be traced.</span>}
                  </li>
                ))}
              </ul>
              {(activeFocus.bankMissing || []).map((name) => (
                <p key={name} className="tone-refusal">
                  The bank profile lacks {fieldLabel(registry, name).toLowerCase()}. Add it and screen the book again.
                </p>
              ))}
              {(activeFocus.info || []).length > 0 && (
                <ul className="info-lines">
                  {activeFocus.info.map((line) => <li key={line}>{line}</li>)}
                </ul>
              )}
            </section>
          )}

          <div className="panes" ref={panesRef}>
            <section className="tree-pane" aria-label="Rule">
              <div className="pane-head"><h2>Rule</h2></div>
              <div className="tree-scroll" data-pane>
                {rows.length ? (
                  <RuleTree
                    rows={rows}
                    registry={registry}
                    details={details}
                    selectedPath={selectedPath}
                    onSelect={choose}
                    traceItems={activeFocus?.items}
                    bankProfile={activeFocus?.bankProfile}
                    markedPaths={reasons.map((reason) => reason.path).filter(Boolean)}
                  />
                ) : <p className="empty">This revision has no rule to show.</p>}
                <Findings details={details} />
              </div>
            </section>
            <CircularPane
              title="Circular"
              text={sourceText}
              spans={spans}
              scrollKey={drawKey}
              note={paneNote}
            />
            <TraceLine containerRef={panesRef} drawKey={drawKey} />
          </div>
        </>
      )}
    </div>
  );
}

function Findings({ details }) {
  const verification = details.verification || {};
  const reasons = Array.isArray(verification.review_reasons) ? verification.review_reasons : [];
  return (
    <div className="findings">
      <h3>Verifier</h3>
      <p>
        {verification.status === 'live' ? 'Every check passed.' : verification.status === 'quarantined'
          ? 'The verifier held this rule back for the reasons below.' : `Status: ${verification.status || 'not given'}.`}
      </p>
      {reasons.length > 0 && <ul>{reasons.map((reason) => <li key={reason}>{reason}</li>)}</ul>}
    </div>
  );
}
