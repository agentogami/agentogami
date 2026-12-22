// Names the translations that have fallen behind English. For each language in src/i18n/status.json it reads the English message
// files as they were at the recorded `source` commit (git show), and lists
//   stale:   keys whose English text changed since then, so the translation may no longer say the same
//   missing: keys English has and the language does not (the page shows English there)
// It covers Studio (src/i18n/messages) and the chat page (src/chat/messages). It never fails the build; `--strict` exits 1 when
// anything is stale. Usage, from ui/:
//   node scripts/i18n-stale.mjs [lang ...] [--all] [--strict]
//   node scripts/i18n-stale.mjs --mark <lang>   record the commit the English is now at as the language's source (creates the entry for a new language)
// After a translator has brought a language up to date, run --mark so the next report starts from there. The source must be a
// commit on dev, so mark from a branch cut from dev whose English files match dev's.
import { execFileSync } from 'node:child_process';
import { readFileSync, readdirSync, writeFileSync } from 'node:fs';
import { dirname, relative, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

/** Pure: `before` and `now` are English at the source commit and today, `translated` is the language. A plural sibling (`.one`) is optional. */
export function compareWithSource(before, now, translated) {
  const stale = []; const missing = [];
  for (const [key, text] of Object.entries(now)) {
    if (!(key in translated)) { if (!key.endsWith('.one')) missing.push(key); }
    else if (key in before && before[key] !== text) stale.push(key);
  }
  return { stale, missing };
}

const root = resolve(dirname(fileURLToPath(import.meta.url)), '..');
const top = execFileSync('git', ['rev-parse', '--show-toplevel'], { cwd: root, encoding: 'utf8' }).trim(); // git runs from the top so that paths are repo-relative
const surfaces = [{ name: 'Studio', dir: 'src/i18n/messages' }, { name: 'chat page', dir: 'src/chat/messages' }];
const git = (...args) => execFileSync('git', args, { cwd: top, encoding: 'utf8', stdio: ['ignore', 'pipe', 'pipe'], maxBuffer: 1 << 26 });
const read = path => JSON.parse(readFileSync(resolve(root, path), 'utf8'));
const isFile = (name, code) => name === `${code}.json` || name.endsWith(`.${code}.json`);

/** Every message of a language in a folder, merged; `at` reads the files from a commit instead of the working tree. */
function messages(dir, code, at) {
  const prefix = relative(top, resolve(root, dir));
  const names = at ? git('ls-tree', '--name-only', at, `${prefix}/`).split('\n').filter(Boolean).map(path => path.slice(prefix.length + 1))
    : readdirSync(resolve(root, dir));
  if (at && names.length === 0) throw new Error(`no message files at ${at}`);
  const merged = {};
  for (const name of names.filter(name => isFile(name, code))) {
    Object.assign(merged, at ? JSON.parse(git('show', `${at}:${prefix}/${name}`)) : read(`${dir}/${name}`));
  }
  return merged;
}

function main(argv) {
  const statusPath = resolve(root, 'src/i18n/status.json');
  const status = read('src/i18n/status.json');
  const mark = argv.indexOf('--mark');
  if (mark >= 0) {
    const code = argv[mark + 1];
    status[code] ??= { status: 'draft, needs a native reader' }; // a new language gets its entry here
    status[code].source = git('merge-base', 'HEAD', 'origin/dev').trim();
    writeFileSync(statusPath, JSON.stringify(status, null, 2) + '\n');
    console.log(`${code}: source is now ${status[code].source}`);
    return 0;
  }
  const all = argv.includes('--all'); const strict = argv.includes('--strict');
  const wanted = argv.filter(arg => !arg.startsWith('--'));
  let anyStale = false;
  for (const [code, entry] of Object.entries(status).filter(([code]) => wanted.length === 0 || wanted.includes(code))) {
    console.log(`${code}: ${entry.status}`);
    for (const surface of surfaces) {
      let before;
      try { before = messages(surface.dir, 'en', entry.source); }
      catch { console.log(`  ${surface.name}: cannot read English at ${entry.source} (not in this clone's history; fetch dev)`); continue; }
      const { stale, missing } = compareWithSource(before, messages(surface.dir, 'en'), messages(surface.dir, code));
      anyStale ||= stale.length > 0;
      const show = keys => (all ? keys : keys.slice(0, 8)).join(', ') + (all || keys.length <= 8 ? '' : ` … (+${keys.length - 8}, use --all)`);
      console.log(`  ${surface.name}: ${stale.length} stale, ${missing.length} missing`);
      if (stale.length) console.log(`    stale: ${show(stale)}`);
      if (missing.length) console.log(`    missing: ${show(missing)}`);
    }
  }
  return strict && anyStale ? 1 : 0;
}

if (process.argv[1] === fileURLToPath(import.meta.url)) process.exitCode = main(process.argv.slice(2));
