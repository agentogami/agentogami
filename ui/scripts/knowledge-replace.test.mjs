import { test, after } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync, writeFileSync, mkdirSync, rmSync } from 'node:fs';
import { resolve } from 'node:path';
import { pathToFileURL } from 'node:url';
import ts from 'typescript';

//  review ratchet: a same-named document of the legacy index (read before the switch) is never offered for replace, because the host
// resolves `replaces` only inside the index the upload goes into. The real file is compiled with the repo's own TypeScript.
const here = import.meta.dirname;
const directory = resolve(here, '../.cache/knowledge-replace');
mkdirSync(directory, { recursive: true });
const compiled = resolve(directory, 'knowledgeReplace.mjs');
writeFileSync(compiled, ts.transpileModule(readFileSync(resolve(here, '../src/components/knowledgeReplace.ts'), 'utf8'), {
  compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.ESNext },
}).outputText);
after(() => rmSync(compiled));
const { replaceable, sameName } = await import(pathToFileURL(compiled).href);

const NEW = 'client-knowledge-m3', OLD = 'client-knowledge';
const row = (source_id, source, index, kind = 'document') => ({ source_id, source, index, kind });

test('only a same-named document of the index the upload goes into is offered for replace', () => {
  const sources = [row('a', 'rules.pdf', OLD), row('b', 'Rules.pdf', NEW), row('c', 'other.pdf', NEW), row('d', 'rules.pdf', NEW, 'page')];
  assert.deepEqual(replaceable(sources, NEW, 'rules.pdf').map(s => s.source_id), ['b']);
  assert.deepEqual(replaceable([row('a', 'rules.pdf', OLD)], NEW, 'rules.pdf'), [], 'an old-index name offers no replace: the upload goes into the new index');
});

test('a host that names no index for a source means the current one', () => {
  assert.deepEqual(replaceable([{ source_id: 'a', source: 'rules.pdf', kind: 'document' }], NEW, 'rules.pdf').map(s => s.source_id), ['a']);
});

test('names compare without case, spacing or Unicode form', () => {
  assert.equal(sameName('Rules  2026.PDF', 'rules 2026.pdf'), true);
  assert.equal(sameName('café.md', 'café.md'), true);
});
