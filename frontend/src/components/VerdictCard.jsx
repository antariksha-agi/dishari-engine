import { formatDate, fingerprint } from '../lib/format.js';
import {
  clearedExclusionSentence,
  excludedSentence,
  fieldLabel,
  formatValue,
  leafSentence,
} from '../lib/phrases.js';
import { nodeKind } from '../lib/rule.js';
import { CheckIcon, CrossIcon, QuestionIcon } from './common.jsx';

const sameLeaf = (a, b) => a.field === b.field && a.op === b.op && a.source === b.source;

/**
 * True when every failed item is a direct leaf of one "any one of these" group,
 * so the applicant failed the group as a whole, not each condition separately.
 */
function failedOneAnyGroup(rule, items) {
  if (items.length < 2 || !items.every(isLeaf) || items.some((i) => i.negated)) return false;
  let found = false;
  const walk = (node) => {
    const kind = nodeKind(node);
    if (kind === 'any') {
      const leaves = node.any.filter((c) => nodeKind(c) === 'leaf');
      if (items.every((i) => leaves.some((l) => sameLeaf(l, i)))) found = true;
      node.any.forEach(walk);
    } else if (kind === 'all') node.all.forEach(walk);
    else if (kind === 'not') walk(node.not);
  };
  walk(rule);
  return found;
}

function isLeaf(item) {
  return item && typeof item === 'object' && 'field' in item;
}

function yourAnswer(registry, item) {
  return formatValue(registry, item.field, item.fact);
}

function EligibleBody({ result, registry }) {
  return (
    <>
      <h3 className="verdict-title">Meets the conditions</h3>
      <ul className="condition-list">
        {result.decided_by.map((item, i) =>
          isLeaf(item) ? (
            <li key={i} className="condition">
              <CheckIcon />
              <div>
                <p className="condition-text">
                  {item.negated ? clearedExclusionSentence(registry, item) : leafSentence(registry, item)}
                </p>
                <p className="condition-fact">Your answer: {yourAnswer(registry, item)}</p>
              </div>
            </li>
          ) : (
            <li key={i} className="condition">
              <CheckIcon />
              <p className="condition-text">{item.reason}</p>
            </li>
          ),
        )}
      </ul>
    </>
  );
}

function GroupedUnmet({ items, registry }) {
  const sources = [...new Set(items.map((i) => i.source))];
  return (
    <div className="unmet">
      <h3 className="verdict-title">
        <CrossIcon />
        <span>Does not meet: any one of these</span>
      </h3>
      <ul className="grouped-unmet">
        {items.map((item, i) => (
          <li key={i}>
            {leafSentence(registry, item)}
            <span className="condition-fact"> · Your answer: {yourAnswer(registry, item)}</span>
          </li>
        ))}
      </ul>
      {sources.map((src) => (
        <blockquote key={src} className="source-quote">
          <span className="source-quote-label">As read from:</span> {src}
        </blockquote>
      ))}
    </div>
  );
}

function NotEligibleBody({ result, registry, rule }) {
  if (failedOneAnyGroup(rule, result.decided_by)) {
    return (
      <>
        <GroupedUnmet items={result.decided_by} registry={registry} />
        <p className="screening-note">This is a screening result, not an official decision.</p>
      </>
    );
  }
  return (
    <>
      {result.decided_by.map((item, i) =>
        isLeaf(item) ? (
          <div key={i} className="unmet">
            <h3 className="verdict-title">
              <CrossIcon />
              <span>
                Does not meet:{' '}
                {item.negated ? excludedSentence(registry, item) : leafSentence(registry, item)}
              </span>
            </h3>
            <p className="condition-fact">Your answer: {yourAnswer(registry, item)}</p>
            <blockquote className="source-quote">
              <span className="source-quote-label">As read from:</span> {item.source}
            </blockquote>
          </div>
        ) : (
          <div key={i} className="unmet">
            <h3 className="verdict-title">
              <CrossIcon />
              <span>Does not meet: {item.reason}</span>
            </h3>
            {(item.valid_from || item.valid_to) && (
              <p className="condition-fact">
                Open {item.valid_from ? `from ${formatDate(item.valid_from)}` : ''}
                {item.valid_to ? ` until ${formatDate(item.valid_to)}` : ''}
              </p>
            )}
          </div>
        ),
      )}
      <p className="screening-note">This is a screening result, not an official decision.</p>
    </>
  );
}

function InsufficientBody({ result, registry }) {
  return (
    <>
      <h3 className="verdict-title">We need more information</h3>
      <p className="verdict-lede">Answer these to get a result:</p>
      <ul className="condition-list">
        {result.missing.map((field) => (
          <li key={field} className="condition">
            <QuestionIcon />
            <p className="condition-text">{fieldLabel(registry, field)}</p>
          </li>
        ))}
      </ul>
    </>
  );
}

const TONES = {
  eligible: { cls: 'verdict-eligible', tag: 'Eligible' },
  not_eligible: { cls: 'verdict-not', tag: 'Not eligible on this screening' },
  insufficient_data: { cls: 'verdict-more', tag: 'Need more information' },
};

export function VerdictCard({ result, registry, schemeName, envelope, evaluationDate }) {
  const tone = TONES[result.verdict] ?? TONES.insufficient_data;
  return (
    <section className={`card verdict ${tone.cls}`} aria-live="polite">
      <p className="verdict-tag">{tone.tag}</p>
      {result.verdict === 'eligible' && <EligibleBody result={result} registry={registry} />}
      {result.verdict === 'not_eligible' && <NotEligibleBody result={result} registry={registry} rule={envelope?.rule} />}
      {result.verdict === 'insufficient_data' && <InsufficientBody result={result} registry={registry} />}

      {result.info?.length > 0 && (
        <ul className="info-notes">
          {result.info.map((note, i) => (
            <li key={i}>{note}</li>
          ))}
        </ul>
      )}

      <dl className="verdict-footer">
        <div>
          <dt>Scheme</dt>
          <dd>{schemeName}</dd>
        </div>
        <div>
          <dt>Rule version</dt>
          <dd>v{envelope?.version ?? '—'}</dd>
        </div>
        <div>
          <dt>Source fingerprint</dt>
          <dd className="mono">{fingerprint(envelope?.source_hash)}</dd>
        </div>
        <div>
          <dt>Checked as of</dt>
          <dd>{formatDate(evaluationDate)}</dd>
        </div>
      </dl>
    </section>
  );
}
