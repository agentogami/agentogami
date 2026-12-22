// 05.57: one message file per language (messages/<language>.json), found by file name: adding a language is adding its file (and
// its entry in i18n/languages.json). English is part of the page; every other language is its own chunk, fetched only when the page
// needs it (`loadChatLanguage`, awaited before the page shows). Client content is never translated here: these are the page's own
// words only. A key a language does not have, a language without a file, and a language that could not be fetched use English.
import en from './messages/en.json';
import type { Direction } from './api';
import { baseLanguage, matchLanguage, offeredLanguages, rtlLanguages } from '../i18n/languages';

export type Messages = typeof en;
export { baseLanguage };

const loaders: Record<string, () => Promise<Partial<Messages>>> = {};
for (const [path, load] of Object.entries(import.meta.glob<Partial<Messages>>('./messages/*.json', { import: 'default' }))) {
  const code = path.slice('./messages/'.length, -'.json'.length);
  if (code !== 'en') loaders[code] = load;
}
const files: Record<string, Messages> = { en };
/** The languages this page has words for, in the supported list's order. */
export const chatLanguages = offeredLanguages(['en', ...Object.keys(loaders)]);

/** The page's language: the agent's setting, else the visitor's browser language. A language the page has words for comes back as
 * its code (`zh-TW` gives `zh-CN`); any other comes back as its base code and the page reads in English. */
export function pageLanguage(setting: string, browser: string): string {
  const wanted = setting === 'auto' ? browser : setting;
  return matchLanguage(wanted || 'en', chatLanguages) ?? baseLanguage(wanted || 'en');
}

/** Fetches the words of a language (once). Resolves false, and the page reads English, when it has none or they cannot be fetched. */
const loading: Record<string, Promise<boolean>> = {};
export function loadChatLanguage(language: string): Promise<boolean> {
  const code = matchLanguage(language, chatLanguages) ?? 'en';
  const load = loaders[code];
  if (code in files || !load) return Promise.resolve(code in files);
  return loading[code] ??= load().then(words => { files[code] = { ...en, ...words }; return true; }, () => { delete loading[code]; return false; });
}

export function messagesFor(language: string): Messages { return files[matchLanguage(language, chatLanguages) ?? 'en'] ?? en; }

/** The layout direction. An explicit setting wins; `auto` follows the page's language (a Persian or Arabic visitor gets a
 * right-to-left page), and each message still sets its own direction from its text (`unicode-bidi: plaintext`). */
export function layoutDirection(setting: Direction, language: string): 'ltr' | 'rtl' {
  if (setting === 'ltr' || setting === 'rtl') return setting;
  return rtlLanguages.has(baseLanguage(language)) ? 'rtl' : 'ltr';
}
