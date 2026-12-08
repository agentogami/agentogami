import { test, after } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync, readdirSync, writeFileSync, mkdirSync, rmSync } from 'node:fs';
import { resolve } from 'node:path';
import { pathToFileURL } from 'node:url';
import ts from 'typescript';

// brand.md §15.5 ratchet: every tool that has a `tool.<name>.doing` message maps to a real kind, never 'other'.
// the real file is compiled with the repo's own TypeScript into ui/.cache, where lucide-react resolves.
const here = import.meta.dirname;
const directory = resolve(here, '../.cache/tool-kinds');
mkdirSync(directory, { recursive: true });
const compiled = resolve(directory, 'toolKinds.mjs');
writeFileSync(compiled, ts.transpileModule(readFileSync(resolve(here, '../src/components/toolKinds.ts'), 'utf8'), {
  compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.ESNext },
}).outputText);
after(() => rmSync(compiled));
const { toolKind, KIND_ICONS, KINDS } = await import(pathToFileURL(compiled).href);

const messages = resolve(here, '../src/i18n/messages');
const doing = new Set();
for (const file of readdirSync(messages).filter(name => name.endsWith('.json'))) {
  for (const key of Object.keys(JSON.parse(readFileSync(resolve(messages, file), 'utf8')))) {
    const match = /^tool\.(.+)\.doing$/.exec(key);
    if (match) doing.add(match[1]);
  }
}

test('T15.5 every tool with a doing message maps to a kind other than other', () => {
  assert.ok(doing.size >= 70, `found ${doing.size} doing messages`);
  const stray = [...doing].filter(name => toolKind(name) === 'other');
  assert.deepEqual(stray, [], 'give each new tool its kind in toolKinds.ts');
});

test('T15.5 unknown and MCP tools are other, and every kind has an icon', () => {
  assert.equal(toolKind('mcp__crm__lookup'), 'other');
  assert.equal(toolKind('constructor'), 'other');
  for (const kind of KINDS) assert.ok(KIND_ICONS[kind], kind);
  assert.equal(KINDS.length, 13);
});

test('T15.5 exact names win over prefix rules', () => {
  assert.equal(toolKind('propose_named_query'), 'data');
  assert.equal(toolKind('read_task'), 'task');
  assert.equal(toolKind('list_schedules'), 'task');
  assert.equal(toolKind('propose_something_new'), 'design');
});

// R7b (STUDY-2026-11 5): the six new knowledge-reading tools name their step in both languages and have a kind.
const READING = { list_knowledge: 'read', get_outline: 'read', find_mentions: 'search', read_section: 'read', read_pages: 'read', read_around: 'read' };
test('R7b the six reading tools have a kind and a doing and done line in English and Persian', () => {
  for (const [name, kind] of Object.entries(READING)) {
    assert.equal(toolKind(name), kind, name);
    for (const language of ['en', 'fa']) {
      const words = JSON.parse(readFileSync(resolve(messages, `run.${language}.json`), 'utf8'));
      for (const part of ['doing', 'done']) assert.ok(words[`tool.${name}.${part}`], `${language} tool.${name}.${part}`);
    }
  }
});

test('R7b the build card line for the reading tools exists for one and many documents in both languages', () => {
  for (const language of ['en', 'fa']) {
    const words = JSON.parse(readFileSync(resolve(messages, `${language}.json`), 'utf8'));
    for (const tier of ['basic', 'full']) {
      assert.ok(words[`buildcard.knowledge.${tier}.one`], `${language} ${tier} one`);
      assert.match(words[`buildcard.knowledge.${tier}.other`], /\{documents\}/, `${language} ${tier} other`);
    }
  }
});

test('R7b review: the Persian singular of the document line is a word, not a Latin digit', () => {
  const words = JSON.parse(readFileSync(resolve(messages, 'fa.json'), 'utf8'));
  for (const tier of ['basic', 'full']) {
    const one = words[`buildcard.knowledge.${tier}.one`];
    assert.doesNotMatch(one, /[0-9۰-۹]/, `fa ${tier} one has a digit`);
    assert.ok(one.startsWith('یک سند'), `fa ${tier} one`);
  }
});
