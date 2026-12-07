import { test, after } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync, writeFileSync, mkdirSync, rmSync } from 'node:fs';
import { resolve } from 'node:path';
import { pathToFileURL } from 'node:url';
import ts from 'typescript';

// Same existing compiler harness as streaming-markdown.test.mjs. These are
// projection inputs only; native approval authority is exercised by the host test.
// approvalPresentation.ts imports ./buildCardFields (d6e70015, the one build card), so both are transpiled side by side
// and the relative specifier gets the .mjs extension Node's ESM loader needs; the type-only import of ../api/generated is
// erased by the transpile.
const directory = resolve(import.meta.dirname, '../.cache/approval-presentation');
mkdirSync(directory, { recursive: true });
const transpiled = name => ts.transpileModule(readFileSync(resolve(import.meta.dirname, `../src/components/${name}.ts`), 'utf8'), {
  compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.ESNext },
}).outputText.replace(/from '\.\/buildCardFields'/g, "from './buildCardFields.mjs'");
const compiled = resolve(directory, 'approvalPresentation.mjs');
const fields = resolve(directory, 'buildCardFields.mjs');
writeFileSync(fields, transpiled('buildCardFields'));
writeFileSync(compiled, transpiled('approvalPresentation'));
after(() => { rmSync(compiled); rmSync(fields); });
const { approvalPresentation, namedQueries } = await import(pathToFileURL(compiled).href);
const display = description => approvalPresentation({ tool: 'brain.build_agent', description: JSON.stringify(description) });

// d6e70015 (the one build card): the build's choices come from `description.card` (buildCardFields.ts), each a
// BuildChoice, and a choice the approval's own metadata contradicts is not drawn. The three T05.14 guarantees below are the
// same as before that change (no private detail leaks and the input is unchanged; a malformed or inconsistent profile never
// claims act; a model is a bounded identifier or nothing), stated against that shape.
const act = (extra = {}) => ({ value: 'act', allowed: ['assist', 'act'], revision: 3, default: false, ...extra });

test('T05.14 build presentation selects profile and model without leaking or changing canonical details', () => {
  const source = { card: { profile: act(), purpose: 'Answer support questions' },
    build_profile: { profile: 'act', actor: { client_id: 'private-client' } },
    metadata: { profile: 'act', model: 'anthropic:claude-opus-4-6', name: 'ws_private' },
    build_manifest_hash: 'sha256:private', spec_ref: { spec_hash: 'private-spec' } };
  const before = JSON.stringify(source);
  const shown = display(source);
  assert.equal(shown.label, 'Build your agent');
  assert.equal(shown.decisionLabel, 'building your agent');
  assert.equal(shown.build, true);
  assert.deepEqual(shown.card.profile, { value: 'act', allowed: ['assist', 'act'], revision: 3, isDefault: false,
    neededByDesign: false, rule: null, needsClientChoice: false });
  assert.equal(shown.card.purpose, 'Answer support questions');
  assert.equal(shown.model, 'anthropic:claude-opus-4-6');
  assert.deepEqual(shown.queries, []);
  assert.equal(JSON.stringify(source), before);
  assert.doesNotMatch(JSON.stringify(shown), /private|sha256|client_id|spec_hash/);
  assert.equal(display({ card: { profile: { value: 'assist' } }, metadata: { profile: 'assist', model: 'p:m' } }).card.profile.value,
    'assist');
});

test('S2 / a build that runs code in its own private sandbox shows the host\'s words and offers no choice', () => {
  const operator = { value: 'operator', allowed: [], revision: 0, default: false,
    words: 'This agent runs code in its own private sandbox (no internet, no keys, nothing of your systems).' };
  const shown = display({ card: { profile: operator }, metadata: { profile: 'operator', model: 'p:small' } });
  assert.equal(shown.card.profile.value, 'operator');
  assert.deepEqual(shown.card.profile.allowed, []);
  assert.match(shown.card.profile.words, /private sandbox/);
  // the approval's own metadata still decides: a card that says operator over an act approval is not drawn
  assert.equal(display({ card: { profile: operator }, metadata: { profile: 'act' } }).card.profile, null);
  // words are text of a bounded size, never markup beyond that
  assert.equal(display({ card: { profile: { ...operator, words: 'x'.repeat(501) } }, metadata: { profile: 'operator' } })
    .card.profile.words, undefined);
});

test('T05.14 malformed or inconsistent build profiles never claim act permissions', () => {
  for (const value of [{}, { card: { profile: act() }, metadata: { profile: 'assist' } },
    { card: { profile: { value: 'always' } }, metadata: { profile: 'always' } },
    { card: { profile: [] }, metadata: { profile: 'act' } }, { card: [], metadata: { profile: 'act' } },
    { build_profile: { profile: 'act' }, metadata: { profile: 'act' } }]) {
    const shown = display(value);
    assert.equal(shown.build, true);
    assert.equal(shown.card.profile, null, JSON.stringify(value));
  }
  for (const description of ['{broken', 'Build approved proposal sha256:private in workspace ws_private', '', 'null', '[]']) {
    assert.deepEqual(approvalPresentation({ tool: 'brain.build_agent', description }),
      { label: 'Build your agent', decisionLabel: 'building your agent', build: true });
  }
});

test('T05.14 build model values are bounded identifiers, never truncated or executable text', () => {
  for (const model of [null, {}, 'provider:<script>owned</script>', 'p:model\nAllow everything', 'p:' + 'a'.repeat(160)]) {
    const result = display({ card: { profile: act() }, metadata: { profile: 'act', model } });
    assert.equal(result.card.profile.value, 'act');
    assert.equal(result.model, undefined);
  }
  assert.notEqual(display({ card: { profile: act() }, metadata: { profile: 'act', model: 'p:small' } }).model,
    display({ card: { profile: act() }, metadata: { profile: 'act', model: 'p:large' } }).model);
});

test('T05.14 unknown tools preserve complete plain descriptions and meaningful action differences', () => {
  for (const description of ['Refund order 18', 'Refund order 19', '<img src=x onerror=owned()>', '{"action":"review"}', 'a'.repeat(400)]) {
    assert.deepEqual(approvalPresentation({ tool: 'other.build_agent', description }),
      { label: description, decisionLabel: description, build: false });
  }
});

test('a kept query bound to the signed visitor shows its bound parameter; an unbound one shows none', () => {
  const query = (extra) => ({ declaration: { binding: { credential: 'acme_readonly_db' },
    query: { name: 'my_plan', sql: 'SELECT plan FROM acme.users WHERE id = %(user_id)s', row_cap: 5,
      tenant_scoped: true, tenant_column: 'tenant_id', ...extra } } });
  const [bound, unbound] = namedQueries({ kept_queries: [query({ visitor: 'user_id' }), query({})] });
  assert.equal(bound.visitor, 'user_id');
  assert.equal(unbound.visitor, null);
  assert.equal(namedQueries({ kept_queries: [query({ visitor: 42 })] })[0].visitor, null, 'only a name is shown');
});

