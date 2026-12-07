import { test, after } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync, writeFileSync, mkdirSync, rmSync } from 'node:fs';
import { resolve } from 'node:path';
import { pathToFileURL } from 'node:url';
import ts from 'typescript';

// the build card's diff of one changed part, compiled from the real file with the repo's own TypeScript.
const here = import.meta.dirname;
const directory = resolve(here, '../.cache/change-diff');
mkdirSync(directory, { recursive: true });
const compiled = resolve(directory, 'changeDiff.mjs');
writeFileSync(compiled, ts.transpileModule(readFileSync(resolve(here, '../src/components/changeDiff.ts'), 'utf8'), {
  compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.ESNext },
}).outputText);
after(() => rmSync(compiled));
const { changeView, pieces } = await import(pathToFileURL(compiled).href);

const LONG = Array.from({ length: 32 }, (_, n) => `Rule ${n + 1}: answer questions about order number ${n + 1} with its status.`).join(' ');
const ADDED = 'When the team asks for one email for a named lead, write that email alone.';

test(' one sentence added at the end of 3,000 characters is the one added piece, nothing removed', () => {
  const view = changeView(LONG, `${LONG} ${ADDED}`);
  assert.equal(view.kind, 'text');
  assert.equal(view.added, 1);
  assert.equal(view.removed, 0);
  assert.deepEqual(view.pieces.filter(piece => piece.kind !== 'same').map(piece => piece.text), [ADDED]);
});

test(' a changed sentence in the middle is one removed and one added piece, in place', () => {
  const view = changeView(LONG, LONG.replace('order number 7 with', 'order number 7, and its invoice, with'));
  assert.deepEqual([view.added, view.removed], [1, 1]);
  const changed = view.pieces.filter(piece => piece.kind !== 'same');
  assert.deepEqual(changed.map(piece => piece.kind), ['removed', 'added']);
});

test(' Persian sentences and lines are pieces too; lists and short values are not diffed as text', () => {
  assert.deepEqual(pieces('قانون اول. قانون دوم؟ قانون سوم\nخط دوم'), ['قانون اول.', 'قانون دوم؟', 'قانون سوم', 'خط دوم']);
  assert.deepEqual(changeView(['A.md', 'B.md'], ['B.md', 'C.md']), { kind: 'list', added: ['C.md'], removed: ['A.md'] });
  assert.deepEqual(changeView('assist', 'act'), { kind: 'value', from: 'assist', to: 'act' });
  assert.deepEqual(changeView(null, '0.10'), { kind: 'value', from: null, to: '0.10' });
});
