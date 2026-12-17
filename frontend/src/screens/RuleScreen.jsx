import { useEffect, useMemo, useRef, useState } from 'react';
import CircularPane from '../components/CircularPane.jsx';
import RuleTree from '../components/RuleTree.jsx';
import TraceLine from '../components/TraceLine.jsx';
import { Direction, Hash, Verdict, commonDirection } from '../components/common.jsx';
import { isRupeeField, groupIndian, longDate, reviewWord, rupees, verdictWord } from '../lib/format.js';
import {
  advisoryNotes, fieldLabel, fieldMeta, nodeAt, opWords, ruleRows, thresholdLines, utf16Spans, valueText,
} from '../lib/rule.js';
import { conditionWords, plainText, reasonLine, reasonWords } from '../lib/wording.js';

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
      const openDates = [item.valid_from && `from ${longDate(item.valid_from)}`, item.valid_to && `to ${longDate(item.valid_to)}`]
        .filter(Boolean).join(' ');
      reasons.push({
        path: null,
        text: `The scheme was not open on ${longDate(item.evaluation_date)}${openDates ? ` (open ${openDates})` : ''}. This comes from the rule's dates, not from a sentence, so there is no line to draw.`,
      });
      continue;
    }
    if (!item || typeof item.field !== 'string') continue;
    const value = valueText(item, registry);
    const negated = item.negated ? ' (under a "not")' : '';
    reasons.push({
      path: item.leaf_path || null,
      text: `${fieldLabel(registry, item.field)} ${opWords(item.op)}${value ? ` ${value}` : ''}${negated}. The book has ${factText(registry, item.field, item.fact)}.`,
      threshold: thresholdLines(item, registry, focus.bankProfile),
      missingPath: !item.leaf_path,
    });
  }
  for (const path of focus.unknownPaths || []) {
    const node = rule ? nodeAt(rule, path) : null;
    if (node && 'discretion' in node) {
      reasons.push({ path, text: `An officer decides: ${plainText(node.discretion, registry, rule)}`, quote: node.source, discretion: true });
    } else if (node && 'field' in node) {
      reasons.push({ path, text: `${fieldLabel(registry, node.field)}: the book has no value for this condition.` });
    } else {
      reasons.push({ path, text: 'A condition of this rule could not be decided.' });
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
            <p>{reviewWord(details.review_state)}.</p>
            {details.author && <p>Written by {details.author}.</p>}
            {details.envelope?.source_hash && <p>Source <Hash value={details.envelope.source_hash} /></p>}
          </div>

          {activeFocus && (
            <AccountHero
              focus={activeFocus}
              reasons={reasons}
              selectedPath={selectedPath}
              onChoose={choose}
              registry={registry}
            />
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
                    markedPaths={reasons.map((reason) => reason.path).filter(Boolean)}
                  />
                ) : <p className="empty">This revision has no rule to show.</p>}
                <Findings details={details} registry={registry} present={present} />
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

function Findings({ details, registry, present }) {
  const verification = details.verification || {};
  const rule = details.envelope?.rule;
  const records = Array.isArray(details.attested_reasons) ? details.attested_reasons
    : Array.isArray(verification.attested_reasons) ? verification.attested_reasons : null;
  const reasons = Array.isArray(verification.review_reasons) ? verification.review_reasons : [];
  const open = records ? records.filter((record) => !record.attested).map((record) => record.reason) : reasons;
  const confirmed = records ? records.filter((record) => record.attested) : [];
  const notes = advisoryNotes(details);
  let status = 'The verifier has not reported on this revision.';
  if (verification.status === 'live') {
    status = confirmed.length ? 'Every point the verifier raised was confirmed by an officer.' : 'Every check passed.';
  } else if (verification.status === 'quarantined') {
    status = 'The verifier held this rule back for the points below.';
  }
  return (
    <div className="findings">
      <h3>Verifier</h3>
      <p>{status}</p>
      {open.length > 0 && (
        <ul>{open.map((reason, index) => <li key={index}>{reasonLine(reason, registry, rule)}</li>)}</ul>
      )}
      {confirmed.length > 0 && (
        <ul>
          {confirmed.flatMap((record, index) => (record.attestations || []).map((item, inner) => (
            <li key={`${index}.${inner}`}>
              {reasonWords(record.reason, registry, rule).heading}.{' '}
              Confirmed by {item.attested_by}: {item.justification}
            </li>
          )))}
        </ul>
      )}
      {!present && notes.length > 0 && (
        <details className="reviewer-notes">
          <summary>{notes.length} {notes.length === 1 ? 'note' : 'notes'} for reviewers</summary>
          <ul>
            {notes.map((note, index) => {
              const node = note.path ? nodeAt(rule, note.path) : null;
              return (
                <li key={index}>
                  {node && <span className="note-condition">{conditionWords(node, registry)}. </span>}
                  {plainText(note.message, registry, rule)}
                </li>
              );
            })}
          </ul>
        </details>
      )}
    </div>
  );
}

/** The hero when a Book row opened this screen: account, verdict, then the reason as one plain line. */
function AccountHero({ focus, reasons, selectedPath, onChoose, registry }) {
  const primary = reasons.find((reason) => reason.path && reason.path === selectedPath) || reasons[0] || null;
  const line = primary ? (primary.threshold?.line || primary.text) : (focus.missing?.length
    ? `The book lacks ${focus.missing.map((name) => fieldLabel(registry, name)).join(', ')}.`
    : 'The server gave no condition for this row.');
  return (
    <section className="account-hero" aria-label="Why this account was flagged">
      <p className="hero-account">Account {focus.accountId}</p>
      <p className="hero-verdict">
        <Verdict verdict={focus.verdict}>{verdictWord(focus.verdict)}</Verdict>
        {' '}under {focus.schemeId} v{focus.version}
        {focus.evaluationDate ? ` on ${longDate(focus.evaluationDate)}` : ''}.
      </p>
      <p className="hero-line">{line}</p>
      {primary?.threshold && <p className="hero-sub">{primary.threshold.sub}</p>}
      {primary?.quote && <q className="quote">{primary.quote}</q>}
      {primary?.missingPath && (
        <p className="server-line">The server gave no leaf path for this condition, so it cannot be traced.</p>
      )}
      {(focus.bankMissing || []).map((name) => (
        <p key={name} className="tone-refusal">
          The bank profile lacks {fieldLabel(registry, name).toLowerCase()}. Add it and screen the book again.
        </p>
      ))}
      {reasons.length > 1 && (
        <div className="hero-others">
          <p>This verdict rests on {reasons.length} conditions. Show another:</p>
          <ul>
            {reasons.map((reason, index) => (reason.path ? (
              <li key={index}>
                <button type="button" className="plain" aria-pressed={reason === primary}
                  onClick={() => onChoose(reason.path)}>{reason.threshold?.line || reason.text}</button>
              </li>
            ) : <li key={index}>{reason.text}</li>))}
          </ul>
        </div>
      )}
      {(focus.info || []).length > 0 && (
        <ul className="info-lines">{focus.info.map((info) => <li key={info}>{plainText(info, registry, null)}</li>)}</ul>
      )}
    </section>
  );
}
