import { test, after } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync, writeFileSync, mkdirSync, rmSync } from 'node:fs';
import { resolve } from 'node:path';
import { pathToFileURL } from 'node:url';
import ts from 'typescript';

// brand.md 15.4: the pure decision behind useTabStatus, compiled with the repo's own TypeScript.
const directory = resolve(import.meta.dirname, '../.cache/tab-status');
mkdirSync(directory, { recursive: true });
const compiled = resolve(directory, 'useStatusFavicon.mjs');
writeFileSync(compiled, ts.transpileModule(readFileSync(resolve(import.meta.dirname, '../../packages/brand/useStatusFavicon.ts'), 'utf8'), {
  compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.ESNext },
}).outputText.replace('from "react"', `from ${JSON.stringify(pathToFileURL(resolve(import.meta.dirname, '../node_modules/react/index.js')).href)}`));
after(() => rmSync(directory, { recursive: true }));
const { tabStatusView } = await import(pathToFileURL(compiled).href);
const prefixes = { done: 'Done · ', attention: 'Needs you · ' };

test('a visible tab or an idle status changes nothing', () => {
  assert.deepEqual(tabStatusView('done', false, prefixes), { icon: '/icon.svg', prefix: '' });
  assert.deepEqual(tabStatusView('attention', false, prefixes), { icon: '/icon.svg', prefix: '' });
  assert.deepEqual(tabStatusView('idle', true, prefixes), { icon: '/icon.svg', prefix: '' });
});

test('a hidden tab shows the done or attention icon with its title prefix', () => {
  assert.deepEqual(tabStatusView('done', true, prefixes), { icon: '/icon-done.svg', prefix: 'Done · ' });
  assert.deepEqual(tabStatusView('attention', true, prefixes), { icon: '/icon-attention.svg', prefix: 'Needs you · ' });
});

test('icon-attention.svg exists with the amber dot and the dark warning colour', () => {
  const svg = readFileSync(resolve(import.meta.dirname, '../public/icon-attention.svg'), 'utf8');
  assert.match(svg, /\.a\{fill:#C28400\}/);
  assert.match(svg, /prefers-color-scheme:dark\)\{[^}]*\}\.a\{fill:#FCBA43\}|\.a\{fill:#FCBA43\}/);
});

test('review finding 1: once the person has seen the tab while done, hiding it again says nothing', () => {
  assert.deepEqual(tabStatusView('done', true, prefixes, true), { icon: '/icon.svg', prefix: '' });
  // "Needs you" still waits, so it is not latched.
  assert.deepEqual(tabStatusView('attention', true, prefixes, true), { icon: '/icon-attention.svg', prefix: 'Needs you · ' });
});
