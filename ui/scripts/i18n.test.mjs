import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';

const root = resolve(import.meta.dirname, '..');
const messages = resolve(root, 'src/i18n/messages');

// Keep this order identical to the merge order in src/i18n/index.tsx.
const parts = [
  'en.json',
  'shell.en.json',
  'agent.en.json',
  'run.en.json',
  'home.en.json',
  'console.en.json',
  'admin.en.json',
  'connect.en.json',
  'billing.en.json',
  'webhooks.en.json',
  'redesign.en.json',
  'team.en.json',
];

function loadMessages(language) {
  return Object.assign(
    {},
    ...parts.map(file => {
      const translatedFile = language === 'en'
        ? file
        : file === 'en.json'
          ? `${language}.json`
          : file.replace('.en.json', `.${language}.json`);

      const path = resolve(messages, translatedFile);
      const content = readFileSync(path, 'utf8');
      return JSON.parse(content);
    }),
  );
}

function placeholders(value) {
  return [...value.matchAll(/\{(\w+)\}/g)]
    .map(match => match[1])
    .sort();
}

test('Spanish has exactly the same message keys as English', () => {
  const en = loadMessages('en');
  const es = loadMessages('es');

  assert.deepEqual(
    Object.keys(es).sort(),
    Object.keys(en).sort(),
    'Spanish and English must contain the same message keys',
  );
});

test('Spanish messages are non-empty and preserve English placeholders', () => {
  const en = loadMessages('en');
  const es = loadMessages('es');

  for (const [key, englishValue] of Object.entries(en)) {
    const spanishValue = es[key];

    assert.equal(typeof spanishValue, 'string', `${key} must be a string`);
    assert.ok(spanishValue.trim().length > 0, `${key} must not be empty`);

    assert.deepEqual(
      placeholders(spanishValue),
      placeholders(englishValue),
      `${key} must preserve its placeholders`,
    );
  }
});

test('Spanish is registered in the Studio language system', () => {
  const source = readFileSync(resolve(root, 'src/i18n/index.tsx'), 'utf8');

  assert.match(source, /import esBase from '\.\/messages\/es\.json'/);
  assert.match(source, /export const messageSets = \{ en, fa, es \}/);
  assert.match(source, /const files:.*= \{ en, fa, es \}/);
});
