import { useLayoutEffect, useRef } from 'react';
import {
  fieldLabel, fieldMeta, GROUP_WORDS, leafReview, opWords, valueText,
} from '../lib/rule.js';
import { plainText, reasonLine } from '../lib/wording.js';
import Icon from './Icon.jsx';

// The rule as a keyboard-navigable tree: Up/Down/Home/End move, Enter or Space chooses.
// Each condition shows its field label, the operator in words, the value and its review state.

function RowBody({ row, registry, details, selected }) {
  const { node, kind } = row;
  const rule = details?.envelope?.rule;
  const words = (text) => plainText(text, registry, rule);
  if (kind === 'group') return <span className={`group-word group-${row.group}`}>{GROUP_WORDS[row.group]}</span>;
  if (kind === 'not') return <span className="group-word group-not">Not this</span>;
  if (kind === 'review') {
    return (
      <>
        <span className="leaf-text">Needs human review</span>
        <span className="leaf-review tone-open">{words(node.needs_human_review)}</span>
      </>
    );
  }
  if (kind === 'discretion') {
    return (
      <>
        <span className="leaf-text">An officer decides</span>
        <span className="leaf-review">{words(node.discretion)}</span>
      </>
    );
  }
  if (kind === 'preference') {
    return (
      <>
        <span className="leaf-text">Preference, not a condition</span>
        <span className="leaf-review">{words(node.preference)}</span>
      </>
    );
  }
  if (kind !== 'leaf') return <span className="leaf-text">A part of the rule the console cannot read</span>;

  const known = fieldMeta(registry, node.field) !== null;
  const review = leafReview(details, row.path);
  const value = valueText(node, registry);
  return (
    <>
      <span className="leaf-text">
        <strong>{fieldLabel(registry, node.field)}</strong> {opWords(node.op)}{value ? ' ' : ''}
        {value && <span className="leaf-value">{value}</span>}
      </span>
      {!known && registry && (
        <span className="leaf-review tone-open">
          This field is not in the registry. Propose it to the registry owner before using it.
        </span>
      )}
      {/* The officer's reasoning opens with the condition; the Verifier section lists it all. */}
      {selected ? review.confirmed.map((item, index) => (
        <span key={`c${index}`} className="leaf-review tone-attested">
          Confirmed by {item.author}: {item.justification}
        </span>
      )) : review.confirmed.length > 0 && (
        <span className="leaf-review tone-attested">
          Confirmed by {[...new Set(review.confirmed.map((item) => item.author))].join(', ')}
        </span>
      )}
      {review.open.map((reason, index) => (
        <span key={`o${index}`} className="leaf-review tone-open">
          Not yet resolved. {reasonLine(reason, registry, rule)}
        </span>
      ))}
      {review.tone === 'clear' && <span className="visually-hidden">No open point.</span>}
      <span className={`leaf-state tone-${review.tone}`}>
        <Icon name={review.tone === 'open' ? 'alert' : 'check'} size={14} />
      </span>
    </>
  );
}

export default function RuleTree({
  rows, registry, details, selectedPath, onSelect, markedPaths,
}) {
  const listRef = useRef(null);
  const focusIndex = Math.max(0, rows.findIndex((row) => row.path === selectedPath));

  // Keep the chosen condition in view, so the trace line has both ends (no scroll animation).
  useLayoutEffect(() => {
    const row = listRef.current?.querySelector('[aria-selected="true"]');
    const pane = row?.closest('[data-pane]');
    if (!row || !pane) return;
    const top = row.offsetTop;
    if (top < pane.scrollTop || top + row.offsetHeight > pane.scrollTop + pane.clientHeight) {
      pane.scrollTop = Math.max(0, top - pane.clientHeight / 3);
    }
  }, [selectedPath]);

  const move = (event, index) => {
    const last = rows.length - 1;
    let next = null;
    if (event.key === 'ArrowDown') next = Math.min(last, index + 1);
    else if (event.key === 'ArrowUp') next = Math.max(0, index - 1);
    else if (event.key === 'Home') next = 0;
    else if (event.key === 'End') next = last;
    else if (event.key === 'Enter' || event.key === ' ') {
      event.preventDefault();
      onSelect(rows[index].path);
      return;
    }
    if (next === null) return;
    event.preventDefault();
    listRef.current?.querySelectorAll('[role="treeitem"]')[next]?.focus();
  };

  return (
    <ul className="rule-tree" role="tree" aria-label="Rule conditions" ref={listRef}>
      {rows.map((row, index) => {
        const selected = row.path === selectedPath;
        const marked = markedPaths?.includes(row.path);
        return (
          <li
            key={row.path}
            role="treeitem"
            aria-level={row.depth + 1}
            aria-selected={selected}
            tabIndex={index === focusIndex ? 0 : -1}
            className={`tree-row kind-${row.kind}${selected ? ' selected' : ''}${marked ? ' marked' : ''}`}
            style={{ '--depth': row.depth }}
            onClick={() => onSelect(row.path)}
            onKeyDown={(event) => move(event, index)}
            data-trace-from={selected ? '' : undefined}
          >
            <RowBody row={row} registry={registry} details={details} selected={selected} />
          </li>
        );
      })}
    </ul>
  );
}
