import { test, after } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync, writeFileSync, mkdirSync, rmSync } from 'node:fs';
import { resolve } from 'node:path';
import { pathToFileURL } from 'node:url';
import ts from 'typescript';

// Live check 2026-11-24: the review card's accept button showed the raw gate key ("regressions"). Every gate the host can name
// (agentogami/hosts/brain_designer.py: GATES and the pseudo gate full_test) has its name in both languages, from one map (gateNames.ts).
// A key with no name fails here, not on the page. gateNames.ts is compiled with the repo's own TypeScript; its i18n import is stubbed.
const root = resolve(import.meta.dirname, '..');
const directory = resolve(root, '.cache/gate-names');
mkdirSync(directory, { recursive: true });
const compiled = resolve(directory, 'gateNames.mjs');
writeFileSync(compiled, ts.transpileModule(readFileSync(resolve(root, 'src/components/gateNames.ts'), 'utf8'), {
  compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.ESNext },
}).outputText.replace(/from '\.\.\/i18n'/, `from ${JSON.stringify('data:text/javascript,export {}')}`));
after(() => rmSync(directory, { recursive: true }));
const { gateNameKeys, gateNames } = await import(pathToFileURL(compiled).href);
const read = name => JSON.parse(readFileSync(resolve(root, 'src/i18n/messages', name), 'utf8'));
const en = read('agent.en.json');
const fa = read('agent.fa.json');
const python = readFileSync(resolve(root, '../agentogami/hosts/brain_designer.py'), 'utf8');
// GATES is complete, safety and the report's one list of waivable gates (agentogami/capabilities/quality/reporting.py:
// WaivableGate), so both sources are read; a gate added to either one needs its name here.
const reporting = readFileSync(resolve(root, '../agentogami/capabilities/quality/reporting.py'), 'utf8');
const quoted = text => [...(text ?? '').matchAll(/'(\w+)'/g)].map(match => match[1]);
const gatesLine = /^GATES = \(([^)]*)\)/m.exec(python)?.[1] ?? '';
const hostGates = [...quoted(gatesLine),
  ...(gatesLine.includes('*WAIVABLE') ? quoted(/^WaivableGate = Literal\[([^\]]*)\]/m.exec(reporting)?.[1]) : [])];

test('the host names its gates (the list is read from the host source)', () => {
  assert.ok(hostGates.length >= 7, hostGates.join(','));
  assert.ok(hostGates.includes('regressions') && hostGates.includes('client_requests') && hostGates.includes('grounding'));
});

test('every gate the host can name has a name in English and in Persian', () => {
  for (const key of [...hostGates, 'full_test']) {
    const message = gateNameKeys[key];
    assert.ok(message, `${key} has no entry in gateNameKeys`);
    assert.ok(en[message], `${message} is missing in English`);
    assert.match(fa[message] ?? '', /[؀-ۿ]/, `${message} has no Persian words`);
    assert.notEqual(en[message], key, `${key}: the English name is the raw key`);
  }
});

test('a name is never a raw key: a key this build does not know gets a generic name, not itself', () => {
  const say = key => en[key];
  assert.equal(gateNames(['regressions'], say, 'en'), en[gateNameKeys.regressions]);
  assert.equal(gateNames(['brand_new_gate'], say, 'en'), en['gate.name.other']);
  assert.ok(!gateNames(['regressions', 'brand_new_gate'], say, 'en').includes('brand_new_gate'));
});
