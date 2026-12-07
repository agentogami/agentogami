/** 05.59 page choice: a site as the host's `GET /designer/page-choice` answers it. Built here so every spec counts from the same list. */
export type FixturePage = { url: string; title: string; path: string; noise: string[]; suggested: boolean };
export type FixtureSection = { route: string; total: number; suggested: number; pages: FixturePage[] };
export type FixtureChoice = ReturnType<typeof choiceOf>;

export const SITE = 'https://shop.example.com';
/** The host's card title: the slug read as words, a Latin title starting with a capital (Persian is left as it is). */
const titleOf = (slug: string) => { const words = slug.replace(/[-_+]+/g, ' ').split(' ').map(word => (word === 'ai' || word === 'llm' ? word.toUpperCase() : word)).join(' '); return /^[a-zA-Z]/.test(words) ? words[0].toUpperCase() + words.slice(1) : words; };
export const page = (path: string, suggested = false, noise: string[] = [], title?: string): FixturePage => {
  const slug = decodeURIComponent(path.split('/').filter(Boolean).at(-1) ?? '');
  return { url: SITE + path, title: title ?? titleOf(slug), path: decodeURIComponent(path), noise, suggested };
};
const section = (route: string, pages: FixturePage[]): FixtureSection =>
  ({ route, total: pages.length, suggested: pages.filter(p => p.suggested).length, pages });

const EN = ['ai-applications-in-business', 'ai-applications-in-industrial-organizations', 'best-ai-image-generator-apps', 'llm-memory', 'agent-price', 'llm-price',
  'prompt_chaining', 'meta-prompting', 'vibe_coding', 'academic-ai-models', 'gemini', 'few-shot-prompting', 'what-is-mcp'];
const FA = ['دما-در-هوش-مصنوعی؛-چرا-گرمتر-یعنی-خلا', 'چرا-مدلهای-چندمودالی-اهمیت-دارند؟', 'قسمت-اول-پرامپت-نویسی-چیست؟', 'دستیارهای-هوشمند-ایجنتهای-هوش-مصنوع'];

/** The card for the sample site of the approved mock-up: 4 sections, the brain suggests everything but the blog. */
export function choiceOf(over: Record<string, unknown> = {}, sections?: FixtureSection[]) {
  const all = sections ?? [
    section('/', ['/', '/contact-us', '/pricing', '/model-pricing', '/privacy', '/terms'].map(p => page(p, true, [], p === '/' ? '' : undefined))),
    section('/tools', ['ai-agents', 'image-restyle', 'object-recolor', 'remove-background', 'text-to-image'].map(s => page(`/tools/${s}`, true))),
    section('/landing', ['developers', 'organizations', 'tutorial'].map(s => page(`/landing/${s}`, true))),
    section('/blog', [...EN, ...FA].map(s => page(`/blog/${s}`))),
  ];
  const total = all.reduce((sum, s) => sum + s.total, 0);
  return { run_id: 'run_a', call_id: 'call_1', site: SITE, host: 'shop.example.com', total, brain_pick: all.reduce((sum, s) => sum + s.suggested, 0),
    source: 'sitemap' as 'sitemap' | 'links', note: '', truncated: false, per_page: { tokens: 1000, amount: 3000, currency: 'USD', estimated: true },
    sections: all, selection: null as null | { job_id: string; run_id: string; state: string; urls: string[] }, ...over };
}

/** One section of `n` pages, for the "never render thousands of rows" check. */
export const bigSection = (n: number) => section('/blog', Array.from({ length: n }, (_, i) => page(`/blog/post-${i + 1}`, i < 3)));
