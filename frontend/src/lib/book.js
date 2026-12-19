// Reading screening results: which accounts were flagged, and what the book held for each.

import { groupIndian, isRupeeField, rupees } from './format.js';
import { fieldMeta, mulParts, shortLabel } from './rule.js';

/** A number (or exact decimal text) with its field's unit: rupees, percent or plain. */
function numberWords(meta, value) {
  if (isRupeeField(meta)) return rupees(value);
  return `${groupIndian(value)}${meta?.unit === 'percent' ? '%' : ''}`;
}

/** A fact as the book holds it, in words. */
export function factText(registry, field, fact) {
  if (fact === undefined || fact === null) return 'no value';
  if (typeof fact === 'boolean') return fact ? 'yes' : 'no';
  if (typeof fact === 'number') return numberWords(fieldMeta(registry, field), fact);
  return String(fact);
}

/**
 * Distinct accounts over every rule screened, each under its worst verdict:
 * {screened, flagged, notEligible, insufficient, errors}, or null when no rule gave a result.
 */
export function bookTotals(results) {
  const answered = (results || []).filter((result) => result.data);
  if (!answered.length) return null;
  const worst = new Map();
  for (const { data } of answered) {
    for (const row of data.rows || []) {
      if (row.verdict_a === 'eligible') continue;
      if (worst.get(row.account_id) !== 'not_eligible') worst.set(row.account_id, row.verdict_a);
    }
  }
  const verdicts = [...worst.values()];
  return {
    screened: Math.max(...answered.map(({ data }) => data.summary?.total ?? 0)),
    flagged: verdicts.length,
    notEligible: verdicts.filter((verdict) => verdict === 'not_eligible').length,
    insufficient: verdicts.filter((verdict) => verdict !== 'not_eligible').length,
    errors: Math.max(...answered.map(({ data }) => data.summary?.errors ?? 0)),
  };
}

/** One short line on what the book shows for a flagged row: "Farmer total ₹3,50,000". */
export function bookFinding(row, registry) {
  const parts = [];
  for (const item of row.decided_by_a || []) {
    if (!item || typeof item.field !== 'string') continue;
    const text = `${shortLabel(registry, item.field)}: ${factText(registry, item.field, item.fact)}`;
    if (!parts.includes(text)) parts.push(text);
  }
  return parts.join('; ');
}

/**
 * A figure against its limit, for the comparison bar: {fact, limit, factText, limitText, ceiling}.
 * Null unless the condition is a one-sided limit on a number. The widths are drawn from floats;
 * the texts are the exact values.
 */
export function comparison(item, registry) {
  if (!item || typeof item.fact !== 'number') return null;
  const ceiling = item.op === 'lte' || item.op === 'lt';
  const floor = item.op === 'gte' || item.op === 'gt';
  if ((!ceiling && !floor) || item.negated) return null;
  const exact = mulParts(item.value) ? item.threshold : item.value;
  const limit = Number(exact);
  if (exact === undefined || exact === null || !Number.isFinite(limit) || limit <= 0 || item.fact < 0) return null;
  const meta = fieldMeta(registry, item.field);
  return {
    fact: item.fact,
    limit,
    factText: numberWords(meta, item.fact),
    limitText: numberWords(meta, exact),
    ceiling,
  };
}
