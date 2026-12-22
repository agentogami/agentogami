// After `npm run build`: English is in the main bundle and every other language is its own chunk, fetched only when it is chosen.
// A language's words must not be in any other chunk (the entry chunk and the chunks it loads on every visit), and must be in its own.
// Run with `npm run test:i18n-bundle`.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { existsSync, readFileSync, readdirSync } from 'node:fs';
import { resolve } from 'node:path';

const root = resolve(import.meta.dirname, '..');
const assets = resolve(root, 'dist/assets');
assert.ok(existsSync(assets), 'dist/assets is missing: run `npm run build` first');
const chunks = Object.fromEntries(readdirSync(assets).filter(name => name.endsWith('.js')).map(name => [name, readFileSync(resolve(assets, name), 'utf8')]));
const read = path => JSON.parse(readFileSync(resolve(root, path), 'utf8'));
const surfaces = [
  { name: 'Studio', dir: 'src/i18n/messages', prefix: 'lang-' },
  { name: 'chat page', dir: 'src/chat/messages', prefix: 'chat-lang-' },
];

for (const { name, dir, prefix } of surfaces) {
  const folder = resolve(root, dir);
  const english = Object.assign({}, ...readdirSync(folder).filter(file => file === 'en.json' || file.endsWith('.en.json')).map(file => read(`${dir}/${file}`)));
  const codes = readdirSync(folder).filter(file => file.endsWith('.json') && !file.slice(0, -5).includes('.') && file !== 'en.json').map(file => file.slice(0, -5));
  for (const code of codes) {
    test(`${name}: ${code} is its own chunk, and no other chunk holds its words`, () => {
      const own = Object.assign({}, ...readdirSync(folder).filter(file => file === `${code}.json` || file.endsWith(`.${code}.json`)).map(file => read(`${dir}/${file}`)));
      // The longest message that differs from English: a string no other file can hold by chance.
      const probe = Object.entries(own).filter(([key, text]) => text !== english[key]).map(([, text]) => text).sort((a, b) => b.length - a.length)[0];
      assert.ok(probe, `${code} has no message of its own`);
      const holders = Object.keys(chunks).filter(file => chunks[file].includes(probe));
      assert.deepEqual(holders.filter(file => !file.startsWith(`${prefix}${code}-`)), [], `${code}'s words are outside its own chunk`);
      assert.equal(holders.length, 1, `${prefix}${code}-*.js holds ${code}'s words, in one chunk`);
    });
  }
}

test('English is in the main bundle', () => {
  const probe = read('src/i18n/messages/en.json')['blueprint.region'];
  assert.ok(Object.keys(chunks).some(file => !file.startsWith('lang-') && !file.startsWith('chat-lang-') && chunks[file].includes(probe)));
});
