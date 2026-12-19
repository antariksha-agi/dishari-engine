// Display layout of a circular's stored text. pdftotext leaves hard line breaks inside paragraphs, so
// lines are grouped into paragraphs (see paragraphRanges) and each paragraph is shown with
// white-space: normal, so the newlines inside it flow as spaces. The characters themselves are never
// changed: every piece is a slice of the raw text with its raw offsets, so leaf_quotes offsets map
// exactly. Line breaks between paragraphs, and blank lines, are the only characters not shown.

const LINE_BREAK = /\r?\n/g;
const CLAUSE_MARKER = /^(?:\d+\.\s|\([ivxlc]+\)\s|\([a-z]\)\s|[A-Z]\.\d+\s|Illustration)/;
const CLOSING = /[.:;,]$/;

/** [{start, end}] of every line, \r\n treated as \n (the break is not part of the line). */
function lines(text) {
  const out = [];
  let cursor = 0;
  LINE_BREAK.lastIndex = 0;
  for (let match = LINE_BREAK.exec(text); match; match = LINE_BREAK.exec(text)) {
    out.push({ start: cursor, end: match.index });
    cursor = match.index + match[0].length;
  }
  out.push({ start: cursor, end: text.length });
  return out;
}

/**
 * [{start, end}] ranges of the raw text that are paragraphs. Lines are walked in order, and a line
 * starts a new paragraph when:
 *   1. it follows a blank line (blank lines are separators and are not shown);
 *   2. it contains " | ", or the line before it did (a table row is always its own paragraph);
 *   3. it starts with a clause marker: "2. ", "(iv) ", "(b) ", "A.1 " or "Illustration";
 *   4. the line before it ends with . : ; or , (after trimming).
 * Otherwise it continues the current paragraph. Markers are matched after the line's indentation.
 */
export function paragraphRanges(text) {
  const ranges = [];
  let current = null;
  let previous = null; // the last non-blank line's text
  for (const line of lines(text)) {
    const raw = text.slice(line.start, line.end);
    const trimmed = raw.trim();
    if (!trimmed) {
      current = null;
      continue;
    }
    const startsNew = current === null
      || raw.includes(' | ')
      || previous.includes(' | ')
      || CLAUSE_MARKER.test(raw.trimStart())
      || CLOSING.test(previous.trim());
    if (startsNew) {
      current = { start: line.start, end: line.end };
      ranges.push(current);
    } else {
      current.end = line.end;
    }
    previous = raw;
  }
  return ranges;
}

/**
 * Paragraphs, each a list of pieces {start, end, lit, first}. spans are sorted [start, end) pairs in
 * the same index space as text; a span crossing a paragraph break is lit on both sides. Overlapping
 * spans keep the earlier one. first marks the opening piece of the first span (the trace line's end).
 */
export function layoutCircular(text, spans) {
  const kept = [];
  let last = 0;
  for (const [start, end] of spans || []) {
    if (start < last) continue;
    kept.push([start, end]);
    last = end;
  }
  let firstPlaced = false;
  return paragraphRanges(text).map(({ start: pStart, end: pEnd }) => {
    const pieces = [];
    let cursor = pStart;
    kept.forEach(([start, end], index) => {
      const from = Math.max(start, pStart);
      const to = Math.min(end, pEnd);
      if (from >= to) return;
      if (from > cursor) pieces.push({ start: cursor, end: from, lit: false });
      const first = index === 0 && !firstPlaced;
      if (first) firstPlaced = true;
      pieces.push({ start: from, end: to, lit: true, first });
      cursor = to;
    });
    if (cursor < pEnd) pieces.push({ start: cursor, end: pEnd, lit: false });
    return { start: pStart, end: pEnd, pieces };
  });
}
