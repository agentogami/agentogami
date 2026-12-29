// Lists, per language, which pages are translated, which translations are out of date (the English page changed since
// the recorded hash) and which pages are not translated yet. It only reports: it always exits 0, so a missing or old
// translation never stops a build or a pull request.
//
//   node scripts/check-translations.mjs                 the report
//   node scripts/check-translations.mjs --hash <file>   print the hash of an English page, to put in a translation's front matter
import fs from 'node:fs';
import path from 'node:path';
import { LOCALES, NOT_TRANSLATED, STATUS_CHECKED, STATUS_DRAFT } from '../locales.mjs';
import { ROOT, readText, sourceHash, splitTranslation, translatablePages, translationFolders } from './translations.mjs';

const arg = process.argv.indexOf('--hash');
if (arg > 0) {
  console.log(sourceHash(path.resolve(process.argv[arg + 1] ?? '')));
  process.exit(0);
}

const pages = translatablePages();
const folders = new Map(translationFolders().map((f) => [f.code, f]));
const warnings = [];
const lines = [];

for (const folder of folders.values()) {
  if (!(folder.code in LOCALES)) warnings.push(`docs/i18n/${folder.name}/ is not a language the site knows (docs-site/locales.mjs)`);
}

for (const code of Object.keys(LOCALES)) {
  const folder = folders.get(code);
  const ok = [];
  const stale = [];
  const draft = [];
  const missing = [];
  for (const name of pages) {
    const file = folder && path.join(folder.dir, name);
    if (!file || !fs.existsSync(file)) {
      missing.push(name);
      continue;
    }
    const where = `docs/i18n/${folder.name}/${name}`;
    const { translation } = splitTranslation(readText(file));
    if (!translation?.source) {
      warnings.push(`${where}: no "translation: source:" in the front matter, so its freshness cannot be checked`);
      stale.push(name);
      continue;
    }
    if (translation.source !== sourceHash(path.join(ROOT, 'docs', name))) stale.push(name);
    else ok.push(name);
    if (translation.status !== STATUS_DRAFT && !STATUS_CHECKED.test(translation.status ?? '')) {
      warnings.push(`${where}: status "${translation.status ?? ''}" is neither "${STATUS_DRAFT}" nor "checked by <name>"`);
    } else if (translation.status === STATUS_DRAFT) {
      draft.push(name);
    }
  }
  // Files in the folder that have no English page or are never translated.
  if (folder) {
    for (const f of fs.readdirSync(folder.dir)) {
      if (!f.endsWith('.md')) continue;
      if (f in NOT_TRANSLATED) warnings.push(`docs/i18n/${folder.name}/${f}: this page is not translated (${NOT_TRANSLATED[f]})`);
      else if (!pages.includes(f)) warnings.push(`docs/i18n/${folder.name}/${f}: there is no docs/${f} to translate`);
    }
  }
  // The language's hand-written home page (docs-site/src/content/docs/<code>/index.mdx).
  const home = path.join(ROOT, 'docs-site/src/content/docs', code, 'index.mdx');
  const englishHome = sourceHash(path.join(ROOT, 'docs-site/src/content/docs/index.mdx'));
  if (!fs.existsSync(home)) warnings.push(`${code}: no home page of its own, the English one is shown`);
  else if (splitTranslation(readText(home)).translation?.source !== englishHome) {
    warnings.push(`docs-site/src/content/docs/${code}/index.mdx: out of date (the English home changed; update it, then set source to ${englishHome})`);
  }
  const have = ok.length + stale.length;
  lines.push(
    `${code.padEnd(6)} ${LOCALES[code].label.padEnd(10)} ${have}/${pages.length} translated, ${stale.length} out of date, ${draft.length} waiting for a native reader`,
  );
  for (const n of stale) lines.push(`         out of date: docs/i18n/${folder.name}/${n} (the English ${n} changed; update it, then set source to ${sourceHash(path.join(ROOT, 'docs', n))})`);
  if (missing.length === pages.length) lines.push('         no page translated yet');
  else if (missing.length) lines.push(`         not translated: ${missing.join(', ')}`);
}

console.log(`check-translations: ${pages.length} pages can be translated (never translated: ${Object.keys(NOT_TRANSLATED).join(', ')}, CHANGELOG.md)`);
console.log(lines.join('\n'));
if (warnings.length) console.warn(`check-translations: ${warnings.length} warnings\n${warnings.join('\n')}`);
