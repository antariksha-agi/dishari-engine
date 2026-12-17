// Prebuild check, no dependencies: fail the build if frontend/src contains words the console must
// never use, or browser storage APIs a key could leak into.
import { readdirSync, readFileSync, statSync } from 'node:fs';
import { join, relative } from 'node:path';
import { fileURLToPath } from 'node:url';

const root = fileURLToPath(new URL('../src', import.meta.url));
const banned = /certif|complian|localStorage|sessionStorage/i;
const found = [];

function walk(dir) {
  for (const name of readdirSync(dir)) {
    const path = join(dir, name);
    if (statSync(path).isDirectory()) walk(path);
    else {
      readFileSync(path, 'utf8').split('\n').forEach((line, index) => {
        const match = banned.exec(line);
        if (match) found.push(`${relative(root, path)}:${index + 1}: ${match[0]}`);
      });
    }
  }
}

walk(root);
if (found.length) {
  console.error('frontend/src uses words or APIs the console must not:');
  for (const line of found) console.error(`  ${line}`);
  process.exit(1);
}
console.log('Word and storage check passed.');
