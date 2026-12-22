// The language files, checked against English. Adding a language is adding its message files (and its line in
// src/i18n/languages.json); this test then holds the new files to the same rules as every other language.
// Based on the Spanish checks contributed by chandrasahith in agentogami/agentogami#8.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync, readdirSync, existsSync } from 'node:fs';
import { resolve } from 'node:path';

const root = resolve(import.meta.dirname, '..');
const studioDir = resolve(root, 'src/i18n/messages');
const chatDir = resolve(root, 'src/chat/messages');
const supported = JSON.parse(readFileSync(resolve(root, 'src/i18n/languages.json'), 'utf8'));
const codes = supported.map(language => language.code);
const read = path => JSON.parse(readFileSync(path, 'utf8')); // a file that is not valid JSON fails here, naming the file

/** Language and area of each message file in a folder: `es.json` is ['es', ''], `shell.es.json` is ['es', 'shell']. */
function filesIn(dir) {
  return readdirSync(dir).filter(name => name.endsWith('.json')).map(name => {
    const parts = name.slice(0, -5).split('.');
    return { name, code: parts[parts.length - 1], area: parts.length > 1 ? parts[0] : '' };
  });
}
/** The languages with a base file: the ones Studio (or the chat page) offers. */
const shipped = dir => filesIn(dir).filter(file => file.area === '').map(file => file.code);
/** All messages of a language, parts merged; `partsOf` lists the file names so that a parity failure can say which. */
function messages(dir, code) {
  const merged = {}; const owner = {};
  for (const file of filesIn(dir).filter(file => file.code === code)) {
    for (const [key, value] of Object.entries(read(resolve(dir, file.name)))) { merged[key] = value; owner[key] = file.name; }
  }
  return { merged, owner };
}
const placeholders = text => [...text.matchAll(/\{(\w+)\}/g)].map(match => match[1]).sort();
/** A plural sibling (`key.one`) is optional: a language that does not inflect the noun (Persian, Chinese, Japanese, Korean) leaves it out. */
const optional = key => key.endsWith('.one');
/** A plural category message (`key.few`) for a counted message, a language writes only for the categories its own rules have (Arabic:
 * zero, two, few, many; French and Spanish have `many` for millions). `en` is the language's English messages; the counted message is
 * known by its `.one` sibling in English. Returns the English messages it must stay in step with (the plain one and the pair), or null. */
const COUNT_NAMES = ['n', 'count', 'documents'];
function categoryOf(key, code, en) {
  const found = /^(.+)\.(zero|two|few|many)$/.exec(key);
  if (!found || !(`${found[1]}.one` in en)) return null;
  if (!new Intl.PluralRules(code).resolvedOptions().pluralCategories.includes(found[2])) return null;
  return [found[1], `${found[1]}.one`, `${found[1]}.other`, `${found[1]}.count`].filter(name => name in en).map(name => en[name]);
}

const surfaces = [['Studio', studioDir], ['chat page', chatDir]];

test('the supported languages are the eight, each named in its own words', () => {
  assert.deepEqual(codes, ['en', 'fa', 'es', 'ko', 'ja', 'zh-CN', 'fr', 'ar']);
  assert.deepEqual(supported.map(language => language.name), ['English', 'فارسی', 'Español', '한국어', '日本語', '简体中文', 'Français', 'العربية']);
});

test('Arabic and Persian read right to left, the others left to right', () => {
  for (const language of supported) assert.equal(language.dir, ['fa', 'ar'].includes(language.code) ? 'rtl' : 'ltr', language.code);
  const source = readFileSync(resolve(root, 'src/i18n/languages.ts'), 'utf8');
  const set = /rtlLanguages[^=]*= new Set\(\[([^\]]*)\]/.exec(source)?.[1] ?? '';
  for (const code of ['fa', 'ar']) assert.match(set, new RegExp(`'${code}'`), `${code} is in the right-to-left set`);
});

for (const [surface, dir] of surfaces) {
  test(`${surface}: every message file belongs to a supported language that has its base file`, () => {
    const base = shipped(dir);
    for (const file of filesIn(dir)) {
      assert.ok(codes.includes(file.code), `${file.name}: ${file.code} is not in languages.json`);
      assert.ok(base.includes(file.code), `${file.name}: ${file.code} has no base file (${file.code}.json)`);
    }
    assert.ok(base.includes('en'));
  });

  for (const code of shipped(dir).filter(code => code !== 'en')) {
    test(`${surface}: ${code} has English's keys, none empty, with the same placeholders`, () => {
      const en = messages(dir, 'en'); const other = messages(dir, code);
      const missing = Object.keys(en.merged).filter(key => !(key in other.merged) && !optional(key));
      const unknown = Object.keys(other.merged).filter(key => !(key in en.merged) && !categoryOf(key, code, en.merged));
      assert.deepEqual(missing, [], `${code} lacks keys English has`);
      assert.deepEqual(unknown, [], `${code} has keys English does not`);
      for (const [key, value] of Object.entries(other.merged)) {
        assert.equal(typeof value, 'string', `${key} must be a string`);
        assert.ok(value.trim().length > 0, `${key} must not be empty`);
        const forms = categoryOf(key, code, en.merged);
        if (forms) {
          // A message for one plural category: no placeholder English does not have, and every one English keeps in all its forms, except that
          // the count itself may go (a dual reads "two conversations" without the digit).
          const every = forms.map(placeholders); const all = new Set(every.flat());
          const needed = every[0].filter(name => every.every(list => list.includes(name)) && !COUNT_NAMES.includes(name));
          const here = placeholders(value);
          assert.deepEqual(here.filter(name => !all.has(name)), [], `${key} (${other.owner[key]}) has a placeholder English does not`);
          assert.deepEqual(needed.filter(name => !here.includes(name)), [], `${key} (${other.owner[key]}) must keep English's placeholders`);
        } else {
          assert.deepEqual(placeholders(value), placeholders(en.merged[key]), `${key} (${other.owner[key]}) must keep English's placeholders`);
        }
        assert.equal((value.match(/\{/g) ?? []).length, (value.match(/\}/g) ?? []).length, `${key}: braces must balance`);
      }
    });
    test(`${surface}: ${code} keeps each area in the same file as English`, () => {
      const en = messages(dir, 'en'); const other = messages(dir, code);
      const strays = Object.keys(other.merged).filter(key => key in en.merged && other.owner[key].replace(`.${code}.`, '.en.').replace(`${code}.json`, 'en.json') !== en.owner[key]);
      assert.deepEqual(strays, []);
    });
  }
}

test('a plural category message is allowed only for a category the language has, on a message English counts', () => {
  const en = { 'k.one': '1 thing', k: '{n} things' };
  assert.ok(categoryOf('k.few', 'ar', en) && categoryOf('k.two', 'ar', en) && categoryOf('k.zero', 'ar', en) && categoryOf('k.many', 'ar', en));
  for (const code of ['en', 'fa', 'ja', 'ko', 'zh-CN']) assert.equal(categoryOf('k.few', code, en), null, code);
  assert.equal(categoryOf('k.two', 'fr', en), null, 'French has no dual');
  assert.equal(categoryOf('other.few', 'ar', en), null, 'a message English does not count has no categories');
});

test('Studio: English has no key in two parts, so the order of the parts never matters', () => {
  const seen = new Map();
  for (const file of filesIn(studioDir).filter(file => file.code === 'en')) {
    for (const key of Object.keys(read(resolve(studioDir, file.name)))) {
      assert.ok(!seen.has(key), `${key} is in ${seen.get(key)} and ${file.name}`);
      seen.set(key, file.name);
    }
  }
});

test('Spanish ships in Studio and on the chat page', () => {
  assert.ok(shipped(studioDir).includes('es'));
  assert.ok(shipped(chatDir).includes('es'));
});

test('every shipped language has its status and the English commit it was written from', () => {
  const status = read(resolve(root, 'src/i18n/status.json'));
  const every = new Set([...shipped(studioDir), ...shipped(chatDir)].filter(code => code !== 'en'));
  for (const code of every) {
    assert.ok(status[code], `${code} needs an entry in src/i18n/status.json`);
    assert.ok(typeof status[code].status === 'string' && status[code].status.length > 0, `${code}: status`);
    assert.match(status[code].source, /^[0-9a-f]{40}$/, `${code}: source is a full commit hash of the English files`);
  }
  for (const code of Object.keys(status)) assert.ok(codes.includes(code) && code !== 'en', `${code} is not a translated supported language`);
});

test('the glossary names every shipped language', () => {
  const path = resolve(root, 'src/i18n/GLOSSARY.md');
  assert.ok(existsSync(path));
  const header = readFileSync(path, 'utf8').split('\n').find(line => line.startsWith('| English'));
  for (const code of shipped(studioDir).filter(code => code !== 'en')) assert.match(header ?? '', new RegExp(`\\b${code}\\b`), `${code} has a column in the glossary`);
});

test('the stale report names a translation that fell behind its English, and a key it lacks', async () => {
  const { compareWithSource } = await import('./i18n-stale.mjs');
  const before = { a: 'Save', b: 'Delete {n} files', c: 'Close', 'd.one': '{n} file' };
  const now = { a: 'Save', b: 'Delete {n} files now', c: 'Close', e: 'New words', 'd.one': '{n} file' };
  const translated = { a: 'Guardar', b: 'Borrar {n} archivos', c: 'Cerrar' };
  assert.deepEqual(compareWithSource(before, now, translated), { stale: ['b'], missing: ['e'] });
  // A key that changed in English but was never translated is missing, not stale; a plural sibling is optional.
  assert.deepEqual(compareWithSource({ x: 'One' }, { x: 'Two' }, {}), { stale: [], missing: ['x'] });
});
