// Turning verifier text into the console's words. Server reasons and notes carry reason codes
// ("boundary_unconfirmed: ..."), leaf paths ("rule.all[0]"), field names and op codes ("age lte 40").
// None of these is shown as UI text: codes become headings, paths become the condition in words,
// fields become registry labels and ops become words.

import { fieldLabel, fieldMeta, nodeAt, opWords, valueText } from './rule.js';
import { humanize } from './format.js';

const REASON_WORDS = {
  quote_in_source: 'A quote is not found in the circular',
  boundary_unconfirmed: 'The circular does not confirm whether this limit includes its end',
  unit_mismatch: 'A number is in a different unit from its field',
  field_unit: 'A number may sit on the wrong field or in the wrong unit',
  value_mismatch: 'A yes/no or category value does not match its quote',
  number_grounding: 'A number in the rule is not found in its quote',
  respectively_unconfirmed: 'A "respectively" list could not be matched item by item',
  respectively_mismatch: 'A number is paired with the wrong item of a "respectively" list',
  unread_exclusion: 'The circular has exclusions outside the parts the compiler read',
  needs_human_review: 'Needs human review',
  not_executable: 'The engine cannot run this rule as written',
  schema: 'The rule is not in the expected shape',
  direction: 'A limit may point the wrong way',
  coverage: 'Part of the circular is not covered by the rule',
  structural_sanity: 'The rule has a structural problem',
};

const OPS = 'not_in|issued_within|is_true|between|lte|gte|lt|gt|eq|in';
// A path has at least one step, or is the whole rule ("rule: ..."); the plain word "rule" is not a path.
const PATH = '\\brule(?:(?:\\.(?:all|any)\\[\\d+\\]|\\.not)+|(?=:))';
// "rule.all[0]: field op value" as the server writes a leaf (value is a Python repr).
const DESCRIPTOR = new RegExp(
  `${PATH}(?::\\s+[a-z][a-z0-9_]*(?:\\.[a-z0-9_]+)?\\s+(?:${OPS})\\b(?:\\s*(?:\\{[^}]*\\}|\\[[^\\]]*\\]|'[^']*'|"[^"]*"|-?\\d[\\d.]*))?)?`,
  'g',
);
const FIELD_OP = new RegExp(`\\b([a-z][a-z0-9_]*(?:\\.[a-z0-9_]+)?)\\s+(${OPS})\\b`, 'g');
const TOKEN = /\b[a-z][a-z0-9]*(?:_[a-z0-9]+)+(?:\.[a-z0-9_]+)?\b|\b[a-z][a-z0-9]*\.[a-z0-9_]+\b/g;

/** A condition in words: "Total sanctioned to this borrower group is more than 15% of ...". */
export function conditionWords(node, registry) {
  if (!node || typeof node !== 'object') return 'a condition';
  if ('field' in node && 'op' in node) {
    const value = valueText(node, registry);
    return `${fieldLabel(registry, node.field)} ${opWords(node.op)}${value ? ` ${value}` : ''}`;
  }
  if ('discretion' in node) return 'the condition an officer decides';
  if ('all' in node || 'any' in node || 'not' in node) return 'a group of conditions';
  return 'a condition';
}

/** Rewrite server text so no path, field name or op code is left. */
export function plainText(text, registry, rule) {
  if (typeof text !== 'string') return '';
  const known = (name) => fieldMeta(registry, name) !== null;
  return text
    .replace(DESCRIPTOR, (match) => {
      const [path] = match.split(':', 1);
      const node = rule ? nodeAt(rule, path) : null;
      return node ? `"${conditionWords(node, registry)}"` : 'a condition';
    })
    .replace(FIELD_OP, (match, field, op) => (known(field) ? `${fieldLabel(registry, field)} ${opWords(op)}` : match))
    .replace(TOKEN, (token) => (known(token) ? fieldLabel(registry, token) : token));
}

/** A review reason "code: detail" as {heading, detail}, both in words. */
export function reasonWords(reason, registry, rule) {
  const text = String(reason || '');
  const match = /^([a-z][a-z_]*):\s*(.*)$/s.exec(text);
  if (!match) return { heading: plainText(text, registry, rule), detail: '' };
  const [, code, rest] = match;
  return {
    heading: REASON_WORDS[code] || humanize(code),
    detail: plainText(rest, registry, rule),
  };
}

export function reasonLine(reason, registry, rule) {
  const { heading, detail } = reasonWords(reason, registry, rule);
  return detail ? `${heading}: ${detail}` : heading;
}
