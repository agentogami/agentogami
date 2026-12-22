// Copies the documentation into the site. The Markdown under ../docs (and CONTRIBUTING, CHANGELOG and SECURITY at the
// repository root) stays the only source: this script writes the Starlight pages from it on every dev and build run, and
// what it writes is git-ignored. Translations under docs/i18n/<code>/ are copied the same way into the language's folder.
// It adds front matter, rewrites links between docs to site links and links to other
// repository files to GitHub, turns GitHub callouts into Starlight asides, copies the images the pages and the site use,
// and builds the sidebar from the groups in docs/README.md.
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { BASE, REPO_URL, REPO_BRANCH } from '../site.config.mjs';
import { LOCALES, STATUS_CHECKED, NOT_TRANSLATED } from '../locales.mjs';
import { ROOT, sourceHash, splitTranslation, translationFolders } from './translations.mjs';

const SITE_DIR = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const CONTENT = path.join(SITE_DIR, 'src/content/docs');
const SYNCED_ASSETS = path.join(SITE_DIR, 'src/assets/synced');
const GENERATED = path.join(SITE_DIR, 'src/generated');

// repository path -> site slug ('' is the site's home page, which replaces docs/README.md)
const ROOT_PAGES = { 'CONTRIBUTING.md': 'contributing', 'CHANGELOG.md': 'changelog', 'SECURITY.md': 'security' };
const PROJECT_GROUP = [
  { label: 'Contributing', slug: 'contributing' },
  { label: 'Changelog', slug: 'changelog' },
  { label: 'Security', slug: 'security' },
];
// Files the site itself uses (logo, favicon, home page screenshots), copied from docs/assets.
const SITE_ASSETS = [
  'lockup-light.svg',
  'lockup-dark.svg',
  'screenshots/studio-designer.png',
  'screenshots/studio-use-your-agent.png',
  'screenshots/public-chat.png',
];
const CALLOUTS = { NOTE: 'note', TIP: 'tip', IMPORTANT: 'note', WARNING: 'caution', CAUTION: 'danger' };

const posix = (p) => p.split(path.sep).join('/');
const read = (rel) => fs.readFileSync(path.join(ROOT, rel), 'utf8').replace(/\r\n/g, '\n');

function pages() {
  const map = new Map([['docs/README.md', '']]);
  for (const name of fs.readdirSync(path.join(ROOT, 'docs')).sort()) {
    if (name.endsWith('.md') && name !== 'README.md') map.set(`docs/${name}`, name.slice(0, -3).toLowerCase());
  }
  for (const [rel, slug] of Object.entries(ROOT_PAGES)) if (fs.existsSync(path.join(ROOT, rel))) map.set(rel, slug);
  return map;
}

// Translated pages: docs/i18n/<folder>/<NAME>.md -> { code, folder, slug: '<code>/<name>', english: 'docs/<NAME>.md' }.
// Problems found while listing them are added to `problems`.
function translations(map, problems) {
  const result = new Map();
  for (const { code, dir, name } of translationFolders()) {
    if (!(code in LOCALES)) {
      problems.push(`docs/i18n/${name}/: no such language (the site knows ${Object.keys(LOCALES).join(', ')}; see docs-site/locales.mjs)`);
      continue;
    }
    for (const file of fs.readdirSync(dir).sort()) {
      if (!file.endsWith('.md')) continue;
      const rel = posix(path.join('docs/i18n', name, file));
      const english = `docs/${file}`;
      if (file in NOT_TRANSLATED) {
        problems.push(`${rel}: this page is not translated (${NOT_TRANSLATED[file]})`);
      } else if (!map.get(english)) {
        problems.push(`${rel}: there is no ${english} to translate`);
      } else {
        result.set(rel, { code, folder: name, english, slug: `${code}/${map.get(english)}` });
      }
    }
  }
  return result;
}

const siteLink = (slug) => (slug ? `${BASE}${slug}/` : BASE);

function githubLink(rel) {
  const kind = fs.statSync(path.join(ROOT, rel)).isDirectory() ? 'tree' : 'blob';
  return `${REPO_URL}/${kind}/${REPO_BRANCH}/${rel.replace(/\/$/, '')}`;
}

// Rewrite one relative link target of the file at `from` (repository path). External links and pure anchors are kept.
// In a translated page (`ctx.lang` is its { code, folder }) a link to an English page without an #anchor goes to the page
// in the same language when there is one. With an #anchor the path as written decides, because a translated heading has
// its own anchor. A page that is not translated is linked in English.
function rewriteTarget(target, from, ctx, problems) {
  const { map, trans, lang, depth } = ctx;
  if (/^(?:[a-z][a-z0-9+.-]*:|#|\/\/)/i.test(target)) return target;
  const [pathPart, hash = ''] = target.split('#');
  const rel = posix(path.normalize(path.join(path.dirname(from), decodeURIComponent(pathPart))));
  const anchor = hash ? `#${hash}` : '';
  if (trans.has(rel)) return siteLink(trans.get(rel).slug) + anchor;
  if (map.has(rel)) {
    const same = lang && !hash ? trans.get(`docs/i18n/${lang.folder}/${path.basename(rel)}`) : null;
    return siteLink(same ? same.slug : map.get(rel)) + anchor;
  }
  if (!fs.existsSync(path.join(ROOT, rel))) {
    const hint = lang && rel.startsWith('docs/i18n/') ? ' (that page is not translated yet: link to the English file instead)' : '';
    problems.push(`${from}: link to a missing file: ${target}${hint}`);
    return target;
  }
  if (rel.startsWith('docs/assets/') && /\.(png|jpe?g|gif|svg|webp)$/i.test(rel)) {
    const name = rel.slice('docs/assets/'.length);
    copyAsset(name);
    return `${'../'.repeat(depth)}assets/synced/${name}`;
  }
  return githubLink(rel) + anchor;
}

function copyAsset(name) {
  const dest = path.join(SYNCED_ASSETS, name);
  fs.mkdirSync(path.dirname(dest), { recursive: true });
  fs.copyFileSync(path.join(ROOT, 'docs/assets', name), dest);
}

const escapeHtml = (s) => s.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');

function plain(md) {
  return md
    .replace(/!\[[^\]]*\]\([^)]*\)/g, '')
    .replace(/\[([^\]]*)\]\([^)]*\)/g, '$1')
    .replace(/[*_`]/g, '')
    .replace(/\s+/g, ' ')
    .trim();
}

const AUDIENCE_LABELS = ['Who this is for:', ...Object.values(LOCALES).map((l) => l.audience)];
const AUDIENCE_LINE = new RegExp(`^(${AUDIENCE_LABELS.map((l) => l.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')).join('|')})[ \\t]*(.+)$`, 'm');
const startsWithAudience = (text) => AUDIENCE_LABELS.some((label) => text.startsWith(label));

function description(body) {
  for (const block of body.split(/\n\s*\n/)) {
    const text = block.trim();
    if (!text || /^(#|```|~~~|\||[-*+] |\d+\. |>|<|---)/.test(text) || startsWithAudience(text)) continue;
    const words = plain(text);
    if (words.length <= 200) return words;
    const cut = words.slice(0, 200);
    const sentence = cut.lastIndexOf('. ');
    return sentence > 60 ? cut.slice(0, sentence + 1) : `${cut.slice(0, cut.lastIndexOf(' '))}…`;
  }
  return '';
}

// Apply `fn` to the prose of a Markdown text, leaving fenced code blocks unchanged. `onFence(lang, code)` may replace a
// fenced block.
function mapProse(text, fn, onFence) {
  const out = [];
  const fence = /^(```|~~~)([^\n]*)\n([\s\S]*?)^\1[ \t]*$/gm;
  let last = 0;
  for (const m of text.matchAll(fence)) {
    out.push(fn(text.slice(last, m.index)));
    out.push(onFence(m[2].trim(), m[0], m[3]));
    last = m.index + m[0].length;
  }
  out.push(fn(text.slice(last)));
  return out.join('');
}

function convertCallouts(prose) {
  return prose.replace(/^> \[!(NOTE|TIP|IMPORTANT|WARNING|CAUTION)\][ \t]*\n((?:>.*\n?)*)/gm, (_, kind, rest) => {
    const inner = rest.replace(/^> ?/gm, '').trimEnd();
    return `:::${CALLOUTS[kind]}\n${inner}\n:::\n`;
  });
}

// The box at the top of a translated page: what the page is, and whether a native speaker has read it.
function translationNotice(info, record, englishRel, englishSlug, problems) {
  const l = LOCALES[info.code];
  const english = `[${l.notice.english}](${siteLink(englishSlug)})`;
  const rel = `docs/i18n/${info.folder}/${path.basename(englishRel)}`;
  const status = record?.status ?? '';
  const checked = status.match(STATUS_CHECKED);
  const text = checked ? l.notice.checked(english, checked[1]) : l.notice.draft(english);
  const stale = record?.source && record.source !== sourceHash(path.join(ROOT, englishRel));
  return `:::note\n${text}${stale ? ` ${l.notice.stale}` : ''}\n:::\n\n`;
}

function convert(rel, slug, ctx, problems, info = null) {
  let source = read(rel);
  let record = null;
  if (info) ({ translation: record, body: source } = splitTranslation(source));
  const h1 = source.match(/^# (.+)$/m);
  if (!h1) throw new Error(`${rel}: no "# Title" line`);
  let body = source.slice(h1.index + h1[0].length).replace(/^\n+/, '');

  const fixLinks = (prose) =>
    prose
      // inline code spans are examples, not links: protect them while links are rewritten
      .split(/(`[^`\n]*`)/)
      .map((part, i) =>
        i % 2
          ? part
          : part.replace(/(\]\(\s*<?)([^)\s>]+)(>?(?:\s+"[^"]*")?\))/g, (_, a, t, b) => a + rewriteTarget(t, rel, ctx, problems) + b),
      )
      .join('');
  const audience = (prose) =>
    prose.replace(AUDIENCE_LINE, (_, label, rest) => `<p class="audience">${label} ${escapeHtml(rest)}</p>`);
  const onFence = (lang, whole) => {
    if (lang !== 'mermaid') return whole;
    // GitHub draws Mermaid diagrams; the site shows the diagram's source and links to the drawn one.
    return `GitHub draws this diagram: [see it on the GitHub copy of this page](${githubLink(rel)}).\n\n${whole.replace(/^(```|~~~)mermaid/, '$1mermaid title="Diagram (Mermaid source)"')}`;
  };
  body = mapProse(body, (p) => audience(convertCallouts(fixLinks(p))), onFence);

  const front = [
    '---',
    `title: ${JSON.stringify(plain(h1[1]))}`,
    `description: ${JSON.stringify(description(body))}`,
    `editUrl: ${JSON.stringify(`${REPO_URL}/edit/${REPO_BRANCH}/${rel}`)}`,
    '---',
  ];
  if (info) body = translationNotice(info, record, info.english, ctx.map.get(info.english), problems) + body;
  const dest = path.join(CONTENT, `${slug}.md`);
  fs.mkdirSync(path.dirname(dest), { recursive: true });
  fs.writeFileSync(dest, `${front.join('\n')}\n\n${body}`);
}

// The sidebar mirrors the groups of docs/README.md: each "## Group" heading with a table of page links.
// Translated labels come from docs/i18n/<code>/_sidebar.json: { "groups": { "<English group name>": "..." }, "pages": { "<slug>": "..." } }.
// A label that is missing there stays English.
function sidebarLabels() {
  const labels = {};
  for (const { code, dir, name } of translationFolders()) {
    const file = path.join(dir, '_sidebar.json');
    if (code in LOCALES && fs.existsSync(file)) labels[LOCALES[code].lang] = JSON.parse(fs.readFileSync(file, 'utf8'));
  }
  return labels;
}

function sidebar(map) {
  const labels = sidebarLabels();
  const translated = (kind, key) =>
    Object.fromEntries(Object.entries(labels).filter(([, l]) => l[kind]?.[key]).map(([lang, l]) => [lang, l[kind][key]]));
  const withLabels = (entry, kind, key) => {
    const translations = translated(kind, key);
    return Object.keys(translations).length ? { ...entry, translations } : entry;
  };
  const groups = [];
  let current = null;
  for (const line of read('docs/README.md').split('\n')) {
    const heading = line.match(/^## (.+)$/);
    if (heading) {
      current = { label: heading[1].trim(), items: [] };
      groups.push(current);
      continue;
    }
    const row = line.match(/^\|\s*\[([^\]]+)\]\(([^)#\s]+)\)/);
    if (row && current) {
      const rel = posix(path.normalize(path.join('docs', row[2])));
      if (map.has(rel)) current.items.push(withLabels({ label: row[1], slug: map.get(rel) }, 'pages', map.get(rel)));
    }
  }
  const result = groups.filter((g) => g.items.length).map((g) => withLabels(g, 'groups', g.label));
  result.push(
    withLabels(
      {
        label: 'Project',
        items: PROJECT_GROUP.filter((p) => [...map.values()].includes(p.slug)).map((p) => withLabels(p, 'pages', p.slug)),
      },
      'groups',
      'Project',
    ),
  );
  const listed = new Set(result.flatMap((g) => g.items.map((i) => i.slug)));
  const missing = [...map.values()].filter((slug) => slug && !listed.has(slug));
  if (missing.length) {
    throw new Error(`docs/README.md does not list these pages, so the site's sidebar would miss them: ${missing.join(', ')}`);
  }
  return result;
}

function main() {
  for (const dir of [SYNCED_ASSETS, GENERATED]) fs.rmSync(dir, { recursive: true, force: true });
  // The home pages (index.mdx, and <code>/index.mdx for a language) are written by hand; everything else is generated.
  for (const name of fs.readdirSync(CONTENT)) {
    const full = path.join(CONTENT, name);
    if (name === 'index.mdx') continue;
    if (name in LOCALES && fs.statSync(full).isDirectory()) {
      for (const file of fs.readdirSync(full)) if (file !== 'index.mdx') fs.rmSync(path.join(full, file), { recursive: true });
    } else {
      fs.rmSync(full, { recursive: true });
    }
  }
  fs.mkdirSync(GENERATED, { recursive: true });

  const map = pages();
  const problems = [];
  const trans = translations(map, problems);
  const english = { map, trans, lang: null, depth: 2 };
  for (const [rel, slug] of map) if (slug) convert(rel, slug, english, problems);
  for (const [rel, info] of trans) {
    convert(rel, info.slug, { map, trans, lang: info, depth: 3 }, problems, info);
  }
  SITE_ASSETS.forEach(copyAsset);
  fs.mkdirSync(path.join(SITE_DIR, 'public'), { recursive: true });
  fs.copyFileSync(path.join(ROOT, 'docs/assets/crane-light.svg'), path.join(SITE_DIR, 'public/favicon.svg'));
  fs.writeFileSync(path.join(GENERATED, 'sidebar.json'), `${JSON.stringify(sidebar(map), null, 2)}\n`);

  if (problems.length) {
    console.error(problems.join('\n'));
    process.exit(1);
  }
  console.log(`sync-docs: ${map.size - 1} pages from the repository, ${trans.size} translated pages`);
}

main();
