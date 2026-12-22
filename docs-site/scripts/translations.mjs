// Shared by sync-docs.mjs and check-translations.mjs: where translations live, how a page's freshness is recorded.
import crypto from 'node:crypto';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { NOT_TRANSLATED } from '../locales.mjs';

export const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../..');
export const I18N_DIR = path.join(ROOT, 'docs/i18n');

export const readText = (file) => fs.readFileSync(file, 'utf8').replace(/\r\n/g, '\n');

// The first 12 hex digits of the SHA-256 of an English page's text. A translation records this value; when the English
// page changes, the value no longer matches and the page is listed as out of date.
export function sourceHash(englishFile) {
  return crypto.createHash('sha256').update(readText(englishFile)).digest('hex').slice(0, 12);
}

// The English pages that have a translation slot: docs/*.md except the ones in NOT_TRANSLATED.
export function translatablePages() {
  return fs
    .readdirSync(path.join(ROOT, 'docs'))
    .filter((n) => n.endsWith('.md') && !(n in NOT_TRANSLATED))
    .sort();
}

// The folders of docs/i18n/, as { code (lower case), dir }. Files directly in docs/i18n/ are the README translations.
export function translationFolders() {
  if (!fs.existsSync(I18N_DIR)) return [];
  return fs
    .readdirSync(I18N_DIR, { withFileTypes: true })
    .filter((e) => e.isDirectory())
    .map((e) => ({ code: e.name.toLowerCase(), dir: path.join(I18N_DIR, e.name), name: e.name }));
}

// Split a translated file into its `translation` front matter and the rest. `translation` is null when absent.
export function splitTranslation(text) {
  const m = text.match(/^---\n([\s\S]*?)\n---\n?/);
  if (!m) return { translation: null, body: text };
  const block = m[1];
  const source = block.match(/\bsource:\s*["']?([0-9a-f]{12})["']?/i)?.[1]?.toLowerCase() ?? null;
  const status = block.match(/\bstatus:\s*"([^"]*)"/)?.[1] ?? block.match(/\bstatus:\s*([^\n},]+)/)?.[1]?.trim() ?? null;
  const has = /^translation:/m.test(block);
  return { translation: has ? { source, status } : null, body: text.slice(m[0].length).replace(/^\n+/, '') };
}
