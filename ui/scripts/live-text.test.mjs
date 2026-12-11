import { test, after } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync, writeFileSync, mkdirSync, rmSync } from 'node:fs';
import { resolve } from 'node:path';
import { pathToFileURL } from 'node:url';
import ts from 'typescript';

// The live card's text (src/components/liveText.ts), compiled with the repo's own TypeScript.
const directory = resolve(import.meta.dirname, '../.cache/live-text');
mkdirSync(directory, { recursive: true });
const compiled = resolve(directory, 'liveText.mjs');
writeFileSync(compiled, ts.transpileModule(readFileSync(resolve(import.meta.dirname, '../src/components/liveText.ts'), 'utf8'), {
  compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.ESNext },
}).outputText);
after(() => rmSync(directory, { recursive: true }));
const { withoutNote } = await import(pathToFileURL(compiled).href);

test('a working note that names the tool starting next leaves the live card, as it leaves the saved conversation', () => {
  const text = 'I will look at your pages.\n\nHand-off: call get_page_selection first.';
  const from = 'I will look at your pages.'.length;
  assert.equal(withoutNote(text, from, 'get_page_selection'), 'I will look at your pages.');
  assert.equal(withoutNote('Hand-off: call get_page_selection first.', 0, 'get_page_selection'), '');
});

test('the designer\'s own words before a tool stay, and so does text that only contains the name inside another word', () => {
  const text = 'I am taking the price list out of what your agent reads.';
  assert.equal(withoutNote(text, 0, 'remove_source'), null);
  assert.equal(withoutNote('See knowledge.remove_source_log.', 0, 'remove_source'), null);
  assert.equal(withoutNote('', 0, 'remove_source'), null);
});
