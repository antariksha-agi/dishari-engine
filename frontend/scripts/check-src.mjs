// Prebuild check, no dependencies: fail the build if a frontend/src file is not plain UTF-8 (no BOM),
// or contains words the console must never use, or browser storage APIs a key could leak into.
import { readdirSync, readFileSync, statSync } from 'node:fs';
import { join, relative } from 'node:path';
import { fileURLToPath } from 'node:url';

const root = fileURLToPath(new URL('../src', import.meta.url));
const banned = /certif|complian|localStorage|sessionStorage/i;
const found = [];

function walk(dir) {
  for (const name of readdirSync(dir)) {
    const path = join(dir, name);
    if (statSync(path).isDirectory()) {
      walk(path);
      continue;
    }
    let text;
    try {
      text = new TextDecoder('utf-8', { fatal: true, ignoreBOM: true }).decode(readFileSync(path));
    } catch {
      found.push(`${relative(root, path)}: not valid UTF-8`);
      continue;
    }
    if (text.charCodeAt(0) === 0xfeff) found.push(`${relative(root, path)}: starts with a byte-order mark`);
    text.split('\n').forEach((line, index) => {
      const match = banned.exec(line);
      if (match) found.push(`${relative(root, path)}:${index + 1}: ${match[0]}`);
    });
  }
}

walk(root);
if (found.length) {
  console.error('frontend/src fails the prebuild check:');
  for (const line of found) console.error(`  ${line}`);
  process.exit(1);
}
console.log('Word and storage check passed.');
