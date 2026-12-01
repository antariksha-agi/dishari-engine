import { useState } from 'react';
import { excludedSentence, leafSentence } from '../lib/phrases.js';
import { nodeKind } from '../lib/rule.js';

const GROUP_LABELS = {
  all: 'All of these',
  any: 'Any one of these',
  not: 'Not',
};

function Expandable({ className, tag, text, source }) {
  const [open, setOpen] = useState(false);
  return (
    <li className={`rule-leaf ${className}`}>
      <button type="button" className="rule-leaf-btn" aria-expanded={open} onClick={() => setOpen(!open)}>
        <span className="rule-leaf-main">
          {tag && <span className="rule-tag">{tag}</span>}
          <span className="rule-leaf-text">{text}</span>
        </span>
        <svg className="chev" width="16" height="16" viewBox="0 0 16 16" aria-hidden="true">
          <path d="M4 6l4 4 4-4" fill="none" stroke="currentColor" strokeWidth="1.6" strokeLinecap="round" strokeLinejoin="round" />
        </svg>
      </button>
      {open && (
        <blockquote className="source-quote">
          <span className="source-quote-label">As read from:</span> {source || 'No source sentence recorded.'}
        </blockquote>
      )}
    </li>
  );
}

function Node({ node, registry, underNot = false }) {
  const kind = nodeKind(node);
  if (kind === 'all' || kind === 'any' || kind === 'not') {
    const children = kind === 'not' ? [node.not] : node[kind];
    const singleNotLeaf = kind === 'not' && nodeKind(node.not) === 'leaf';
    return (
      <li className={`rule-group rule-group-${kind}`}>
        <p className="rule-group-label">
          {GROUP_LABELS[kind]}
          {kind === 'not' && !singleNotLeaf && <span className="rule-group-sub"> · this excludes the applicant</span>}
        </p>
        <ul className="rule-children">
          {children.map((c, i) => (
            <Node key={i} node={c} registry={registry} underNot={singleNotLeaf} />
          ))}
        </ul>
      </li>
    );
  }
  if (kind === 'leaf') {
    return (
      <Expandable
        className="kind-leaf"
        text={underNot ? excludedSentence(registry, node) : leafSentence(registry, node)}
        source={node.source}
      />
    );
  }
  if (kind === 'preference') {
    return (
      <Expandable
        className="kind-preference"
        tag="Preference · doesn’t affect the verdict"
        text={node.preference}
        source={node.source}
      />
    );
  }
  if (kind === 'discretion') {
    return (
      <Expandable
        className="kind-discretion"
        tag="Decided by the issuing authority"
        text={node.discretion}
        source={node.source}
      />
    );
  }
  if (kind === 'needs_human_review') {
    return (
      <Expandable
        className="kind-review"
        tag="Needs human review · blocks going live"
        text={node.needs_human_review}
        source={node.source}
      />
    );
  }
  return (
    <li className="rule-leaf kind-review">
      <span className="rule-leaf-text">Unrecognised rule part</span>
    </li>
  );
}

export function RuleTree({ rule, registry }) {
  return (
    <ul className="rule-tree">
      <Node node={rule} registry={registry} />
    </ul>
  );
}
