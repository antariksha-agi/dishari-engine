// Copies the approved circulars the console can compile from sources/ into public/circulars/.
// The text is copied byte for byte: the API compiles only text whose hash matches the approved
// source, so nothing here may change a character. Runs before dev and build; the output is generated.
import { copyFileSync, mkdirSync, readFileSync, writeFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';

const ROOT = fileURLToPath(new URL('../../', import.meta.url));
const OUT = fileURLToPath(new URL('../public/circulars/', import.meta.url));
const CHOSEN = ['RBI-11', 'RBI-12-A1', 'FIN-04', 'BANK-01', 'JS-18', 'FIN-06'];

/** A small RFC 4180 reader: quoted fields, doubled quotes, commas and newlines inside quotes. */
function parseCsv(text) {
  const rows = [];
  let row = [];
  let field = '';
  let quoted = false;
  for (let i = 0; i < text.length; i += 1) {
    const ch = text[i];
    if (quoted) {
      if (ch === '"' && text[i + 1] === '"') { field += '"'; i += 1; } else if (ch === '"') quoted = false;
      else field += ch;
    } else if (ch === '"') quoted = true;
    else if (ch === ',') { row.push(field); field = ''; } else if (ch === '\n' || ch === '\r') {
      if (ch === '\r' && text[i + 1] === '\n') i += 1;
      row.push(field); rows.push(row); row = []; field = '';
    } else field += ch;
  }
  if (field !== '' || row.length) { row.push(field); rows.push(row); }
  return rows.filter((r) => r.length > 1);
}

const [header, ...body] = parseCsv(readFileSync(`${ROOT}sources/index.csv`, 'utf8'));
const col = (name) => header.indexOf(name);
const byId = new Map(body.map((r) => [r[col('source_id')], r]));

mkdirSync(OUT, { recursive: true });
const list = [];
for (const id of CHOSEN) {
  const row = byId.get(id);
  if (!row) throw new Error(`copy-circulars: ${id} is not in sources/index.csv`);
  if (row[col('use')] !== 'compile_now') throw new Error(`copy-circulars: ${id} is not approved for compiling`);
  copyFileSync(`${ROOT}sources/text/${id}.txt`, `${OUT}${id}.txt`);
  list.push({
    sourceId: id,
    schemeId: id.toLowerCase(),
    title: row[col('title')],
    issuer: row[col('issuer')],
    domain: row[col('domain')],
  });
}
writeFileSync(`${OUT}index.json`, `${JSON.stringify(list, null, 2)}\n`);
console.log(`Copied ${list.length} approved circulars to public/circulars.`);
