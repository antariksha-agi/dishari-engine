// Reading a stored rule: its nodes with the server's leaf paths, plain-words operators, and each
// leaf's review state. Paths follow the server's format: "rule", "rule.all[1]", "rule.all[1].not".

import {
  compareDecimal, groupIndian, humanize, isRupeeField, lowerFirst, percentText, rupees,
} from './format.js';

export function fieldMeta(registry, name) {
  if (!registry || typeof name !== 'string') return null;
  const direct = registry.fields?.[name];
  if (direct) return direct;
  const [namespace, document] = name.split('.');
  const template = document ? registry.document_fields?.[namespace] : null;
  if (!template) return null;
  const label = String(template.label || humanize(namespace)).replace('{document}', humanize(document).toLowerCase());
  return { ...template, label };
}

export function fieldLabel(registry, name) {
  const meta = fieldMeta(registry, name);
  return meta?.label || humanize(name);
}

/** Flatten a rule into display rows in document order. */
export function ruleRows(rule) {
  const rows = [];
  const walk = (node, path, depth) => {
    if (!node || typeof node !== 'object') {
      rows.push({ kind: 'other', path, depth, node });
      return;
    }
    if ('needs_human_review' in node) {
      rows.push({ kind: 'review', path, depth, node });
    } else if ('all' in node || 'any' in node) {
      const group = 'all' in node ? 'all' : 'any';
      rows.push({ kind: 'group', group, path, depth, node });
      (Array.isArray(node[group]) ? node[group] : []).forEach((child, index) =>
        walk(child, `${path}.${group}[${index}]`, depth + 1));
    } else if ('not' in node && Object.keys(node).length === 1) {
      rows.push({ kind: 'not', path, depth, node });
      walk(node.not, `${path}.not`, depth + 1);
    } else if ('field' in node && 'op' in node) {
      rows.push({ kind: 'leaf', path, depth, node });
    } else if ('discretion' in node) {
      rows.push({ kind: 'discretion', path, depth, node });
    } else if ('preference' in node) {
      rows.push({ kind: 'preference', path, depth, node });
    } else {
      rows.push({ kind: 'other', path, depth, node });
    }
  };
  walk(rule, 'rule', 0);
  return rows;
}

export function nodeAt(rule, path) {
  if (typeof path !== 'string' || !path.startsWith('rule')) return null;
  let node = rule;
  const steps = path.slice(4).match(/\.(all|any)\[\d+\]|\.not/g) || [];
  if (steps.join('') !== path.slice(4)) return null;
  for (const step of steps) {
    if (!node || typeof node !== 'object') return null;
    if (step === '.not') node = node.not;
    else {
      const [, key, index] = /\.(all|any)\[(\d+)\]/.exec(step);
      node = Array.isArray(node[key]) ? node[key][Number(index)] : undefined;
    }
  }
  return node ?? null;
}

export const GROUP_WORDS = { all: 'All of these', any: 'Any one of these' };

const OP_WORDS = {
  eq: 'is',
  in: 'is one of',
  not_in: 'is not one of',
  lt: 'is below',
  lte: 'is at most',
  gt: 'is more than',
  gte: 'is at least',
  between: 'is between',
  is_true: 'is yes',
  issued_within: 'was issued within',
};

export function opWords(op) {
  return OP_WORDS[op] || op;
}

export function mulParts(value) {
  if (!value || typeof value !== 'object' || Array.isArray(value) || !Array.isArray(value.mul)) return null;
  const [coef, bankField] = value.mul;
  return typeof coef === 'number' && typeof bankField === 'string' ? { coef, bankField } : null;
}

function scalarText(value, meta) {
  if (typeof value === 'boolean') return value ? 'yes' : 'no';
  if (typeof value === 'string') {
    // An enum value shows its registry label when the registry gives one, else the value as is.
    const labels = meta?.value_labels || meta?.labels;
    return labels && typeof labels[value] === 'string' ? labels[value] : value;
  }
  if (typeof value === 'number' && isRupeeField(meta)) return rupees(value);
  if (typeof value === 'number') return `${groupIndian(value)}${meta?.unit === 'percent' ? '%' : ''}`;
  return String(value);
}

export function valueText(leaf, registry) {
  const meta = fieldMeta(registry, leaf.field);
  const { op, value } = leaf;
  if (op === 'is_true' || !('value' in leaf)) return '';
  const mul = mulParts(value);
  if (mul) return `${percentText(mul.coef)}% of ${lowerFirst(fieldLabel(registry, mul.bankField))}`;
  if (op === 'issued_within') return `${value} months of the evaluation date`;
  if (op === 'between' && Array.isArray(value)) return `${scalarText(value[0], meta)} and ${scalarText(value[1], meta)}`;
  if (Array.isArray(value)) return value.map((item) => scalarText(item, meta)).join(', ');
  return scalarText(value, meta);
}

// Short subjects for the account hero, where the registry label is too long for one large line.
// A registry "short_label" wins when one exists; otherwise the registry label is used.
const SHORT_SUBJECTS = {
  group_total_sanctioned_inr: 'Group total',
  farmer_total_sanctioned_inr: 'Farmer total',
  capital_funds_inr: 'capital funds',
};

export function shortLabel(registry, name) {
  const meta = fieldMeta(registry, name);
  if (typeof meta?.short_label === 'string' && meta.short_label) return meta.short_label;
  return SHORT_SUBJECTS[name] || fieldLabel(registry, name);
}

/**
 * The two hero lines for a mul threshold, from a /batch leaf item (threshold is exact decimal text,
 * fact the account's value) and the bank profile sent: {line, sub}, or null when the item has no
 * threshold. The words come from the op (gt/lte guard a ceiling, lt/gte a floor) and the actual
 * comparison of fact and threshold, done exactly on the decimal text.
 *   line: "Group total \u20B916,80,000 is above the limit of \u20B915,00,000"
 *   sub:  "Limit = 15% of capital funds \u20B91,00,00,000."
 */
export function thresholdLines(item, registry, bankProfile) {
  const mul = mulParts(item?.value);
  if (!mul || typeof item.threshold !== 'string' || item.fact === undefined) return null;
  const ceiling = item.op === 'gt' || item.op === 'lte';
  const floor = item.op === 'lt' || item.op === 'gte';
  if (!ceiling && !floor) return null;
  const order = compareDecimal(item.fact, item.threshold);
  if (order === null) return null;
  const noun = ceiling ? 'limit' : 'minimum';
  let relation;
  if (ceiling) relation = order > 0 ? 'is above' : 'is at or below';
  else relation = order < 0 ? 'is below' : 'is at or above';
  const fact = rupees(item.fact);
  const line = `${shortLabel(registry, item.field)} ${fact} ${relation} the ${noun} of ${rupees(item.threshold)}`;
  const bankValue = bankProfile?.facts?.[mul.bankField];
  const base = lowerFirst(shortLabel(registry, mul.bankField));
  const sub = `${noun.charAt(0).toUpperCase()}${noun.slice(1)} = ${percentText(mul.coef)}% of ${base}`
    + `${bankValue === undefined ? '' : ` ${rupees(bankValue)}`}.`;
  return { line, sub };
}

/**
 * What officers and the verifier said about one leaf path, as raw material for the tree:
 * {tone, confirmed: [{author, justification}], open: [reason strings]}. tone is 'clear',
 * 'attested' or 'open'. Advisories are not here: they are notes for reviewers, shown apart.
 */
export function leafReview(details, path) {
  const confirmed = [];
  const open = [];
  const verification = details?.verification || {};
  const records = Array.isArray(details?.attested_reasons) ? details.attested_reasons
    : Array.isArray(verification.attested_reasons) ? verification.attested_reasons : null;
  if (records) {
    for (const record of records) {
      if (!Array.isArray(record.leaf_paths) || !record.leaf_paths.includes(path)) continue;
      if (record.attested) {
        for (const item of record.attestations || []) {
          if (item.leaf_path === path) confirmed.push({ author: item.attested_by, justification: item.justification });
        }
      } else {
        open.push(record.reason);
      }
    }
  } else {
    for (const reason of verification.review_reasons || []) {
      if (typeof reason === 'string' && reason.includes(` ${path}:`)) open.push(reason);
    }
  }
  return { tone: open.length ? 'open' : confirmed.length ? 'attested' : 'clear', confirmed, open };
}

/** Every advisory item that is not a pass, as {path, message} (raw server text). */
export function advisoryNotes(details) {
  const notes = [];
  for (const advisory of Array.isArray(details?.advisories) ? details.advisories : []) {
    for (const item of advisory.detail || []) {
      if (item.status === 'passed') continue;
      const path = typeof item.path === 'string' ? item.path
        : typeof item.leaf === 'string' ? item.leaf.split(':', 1)[0] : null;
      notes.push({ path, message: item.message || '' });
    }
  }
  return notes;
}

/**
 * The server gives [start, end) offsets in code points (Python string indices). Convert them to
 * JavaScript string indices, which count UTF-16 units, so text outside the BMP stays aligned.
 */
export function utf16Spans(text, spans) {
  if (!Array.isArray(spans)) return [];
  const valid = spans.filter((span) => Array.isArray(span) && span.length === 2
    && Number.isInteger(span[0]) && Number.isInteger(span[1]) && span[0] < span[1]);
  if (!/[\uD800-\uDBFF]/.test(text)) {
    return valid.filter(([, end]) => end <= text.length).sort((a, b) => a[0] - b[0]);
  }
  const map = [];
  let unit = 0;
  for (const char of text) {
    map.push(unit);
    unit += char.length;
  }
  map.push(unit);
  return valid.filter(([, end]) => end < map.length)
    .map(([start, end]) => [map[start], map[end]])
    .sort((a, b) => a[0] - b[0]);
}
