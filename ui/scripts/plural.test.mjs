// Which message a count reads (src/i18n/plural.ts): `<key>.<category>` first, then `<key>.one` for exactly one, then the plain key.
import { test, after } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync, readdirSync, writeFileSync, mkdirSync, rmSync } from 'node:fs';
import { resolve } from 'node:path';
import { pathToFileURL } from 'node:url';
import ts from 'typescript';

const directory = resolve(import.meta.dirname, '../.cache/plural');
mkdirSync(directory, { recursive: true });
const compiled = resolve(directory, 'plural.mjs');
writeFileSync(compiled, ts.transpileModule(readFileSync(resolve(import.meta.dirname, '../src/i18n/plural.ts'), 'utf8'), {
  compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.ESNext },
}).outputText);
after(() => rmSync(directory, { recursive: true }));
const { pluralTemplate, pluralKeys, countOf, pluralCategories } = await import(pathToFileURL(compiled).href);

/** What the lookup picks, as the name of the key it found (every message here says its own key). */
const pick = (words, language, key, count) => pluralTemplate(words, language, key, count) ?? words[key];
const counts = [0, 1, 2, 3, 11, 100];

test('Arabic: each count reads in the message of its own plural category', () => {
  const words = { k: 'other', 'k.zero': 'zero', 'k.one': 'one', 'k.two': 'two', 'k.few': 'few', 'k.many': 'many' };
  assert.deepEqual(counts.map(count => pick(words, 'ar', 'k', count)), ['zero', 'one', 'two', 'few', 'many', 'other']);
});

test('Arabic: a category with no message of its own uses the plain one (11 reads as 100 when there is no `.many`)', () => {
  const words = { k: 'other', 'k.one': 'one', 'k.two': 'two', 'k.few': 'few' };
  assert.deepEqual(counts.map(count => pick(words, 'ar', 'k', count)), ['other', 'one', 'two', 'few', 'other', 'other']);
});

test('English: only a count of one has its own message; 0, 2, 3, 11 and 100 read the plain one, whatever extra keys exist', () => {
  const words = { k: 'other', 'k.one': 'one', 'k.few': 'few', 'k.two': 'two', 'k.zero': 'zero' };
  assert.deepEqual(counts.map(count => pick(words, 'en', 'k', count)), ['other', 'one', 'other', 'other', 'other', 'other']);
});

test('a language whose rules call 0 "one" (French, Persian) keeps the plain message for 0, because a `.one` message may spell out "1"', () => {
  const words = { k: '{n} conversations', 'k.one': '1 conversation' };
  for (const language of ['fr', 'fa']) assert.deepEqual([0, 1, 2].map(count => pick(words, language, 'k', count)), ['{n} conversations', '1 conversation', '{n} conversations'], language);
});

test('a language with only "other" (Japanese, Korean, Chinese) still reads `.one` for exactly one when it has one, else the plain message', () => {
  for (const language of ['ja', 'ko', 'zh-CN']) {
    assert.deepEqual(pluralCategories(language), ['other'], language);
    assert.equal(pick({ k: 'many', 'k.one': 'one' }, language, 'k', 1), 'one');
    assert.equal(pick({ k: 'many' }, language, 'k', 1), 'many');
    assert.equal(pick({ k: 'many', 'k.one': 'one' }, language, 'k', 2), 'many');
  }
});

test('a message written as an explicit pair is looked up under its base key (`pageChoice.pages.other` for 3 reads `pageChoice.pages.few`)', () => {
  const words = { 'p.one': 'one', 'p.other': 'other', 'p.few': 'few', 'p.two': 'two' };
  assert.deepEqual([2, 3, 11].map(count => pick(words, 'ar', 'p.other', count)), ['two', 'few', 'other']);
  assert.deepEqual(pluralKeys('ar', 'c.count', 3), ['c.few']);
});

test('the count is read from `n`, else `count`, in any digits the page may have formatted it in', () => {
  assert.equal(countOf({ n: 3 }), 3);
  assert.equal(countOf({ count: '٣' }), 3);       // Arabic-Indic
  assert.equal(countOf({ count: '۱۲' }), 12);     // Persian
  assert.equal(countOf({ n: '1,234' }), 1234);
  assert.equal(countOf({ n: '١٬٢٣٤' }), 1234);
  assert.equal(countOf({ n: 2, count: 9 }), 2);
  assert.equal(countOf({ label: 'x' }), undefined);
  assert.equal(countOf({ n: 'many' }), undefined);
  assert.equal(pluralTemplate({ k: 'plain', 'k.one': 'one' }, 'en', 'k', undefined), undefined);
});

test('the real Arabic messages: a counted message reads right at 0, 1, 2, 3, 11 and 100', () => {
  const dir = resolve(import.meta.dirname, '../src/i18n/messages');
  const words = {};
  for (const name of readdirSync(dir).filter(name => name === 'ar.json' || name.endsWith('.ar.json'))) Object.assign(words, JSON.parse(readFileSync(resolve(dir, name), 'utf8')));
  const line = count => pick(words, 'ar', 'conversations.strip.lineBare', count);
  assert.deepEqual(counts.map(line), ['{n} محادثات', '{n} محادثة', 'محادثتان', '{n} محادثات', '{n} محادثة', '{n} محادثة']);
  assert.deepEqual([0, 1, 2, 3, 11].map(count => pick(words, 'ar', 'pageChoice.pages.other', count)), ['{n} صفحات', '{n} صفحة', 'صفحتان', '{n} صفحات', '{n} صفحة']);
});

/** Every message of a language, as Studio reads it (all its files together). */
const real = language => Object.assign({}, ...readdirSync(resolve(import.meta.dirname, '../src/i18n/messages'))
  .filter(name => name === `${language}.json` || name.endsWith(`.${language}.json`))
  .map(name => JSON.parse(readFileSync(resolve(import.meta.dirname, '../src/i18n/messages', name), 'utf8'))));

// "1 people wait for your team": the status line had one message for every count.
test('the people waiting for the team read right for one and for several in every language, and the line says the agent keeps answering the others', () => {
  const answers = { en: 'your live agent keeps answering', es: 'sigue respondiendo', fr: 'continue de répondre', fa: 'پاسخ می‌دهد', ar: 'يواصل الرد',
    ja: '応答を続けています', ko: '계속 답합니다', 'zh-CN': '继续回答' };
  for (const [language, words] of Object.entries(answers)) {
    const messages = real(language);
    for (const count of [0, 1, 2, 3, 11, 100]) assert.ok(pick(messages, language, 'strip.waiting', count).includes(words), `${language} at ${count}`);
  }
  const line = (language, count) => pick(real(language), language, 'strip.waiting', count);
  for (const language of ['en', 'es', 'fr', 'ar']) assert.notEqual(line(language, 1), line(language, 2), `${language}: one person has its own message`);
  assert.match(line('en', 1), /^\{n\} person waits /);
  assert.match(line('en', 2), /^\{n\} people wait /);
  assert.equal(new Set([1, 2, 3, 11].map(count => line('ar', count))).size, 4, 'Arabic: one, two, a few and many each in their own form');
});
