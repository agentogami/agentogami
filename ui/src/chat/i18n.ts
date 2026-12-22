// 05.57: one message file per language (messages/<language>.json), found by file name: adding a language is adding its file (and
// its entry in i18n/languages.json). Client content is never translated here: these are the page's own words only. A key a
// language does not have, and a language without a file, use English.
import en from './messages/en.json';
import type { Direction } from './api';
import { baseLanguage, matchLanguage, offeredLanguages, rtlLanguages } from '../i18n/languages';

export type Messages = typeof en;
export { baseLanguage };

const found = import.meta.glob<Partial<Messages>>('./messages/*.json', { eager: true, import: 'default' });
const files: Record<string, Messages> = {};
for (const [path, words] of Object.entries(found)) {
  const code = path.slice('./messages/'.length, -'.json'.length);
  files[code] = code === 'en' ? en : { ...en, ...words };
}
/** The languages this page has words for, in the supported list's order. */
export const chatLanguages = offeredLanguages(Object.keys(files));

/** The page's language: the agent's setting, else the visitor's browser language. A language the page has words for comes back as
 * its code (`zh-TW` gives `zh-CN`); any other comes back as its base code and the page reads in English. */
export function pageLanguage(setting: string, browser: string): string {
  const wanted = setting === 'auto' ? browser : setting;
  return matchLanguage(wanted || 'en', chatLanguages) ?? baseLanguage(wanted || 'en');
}

export function messagesFor(language: string): Messages { return files[matchLanguage(language, chatLanguages) ?? 'en'] ?? en; }

/** The layout direction. An explicit setting wins; `auto` follows the page's language (a Persian or Arabic visitor gets a
 * right-to-left page), and each message still sets its own direction from its text (`unicode-bidi: plaintext`). */
export function layoutDirection(setting: Direction, language: string): 'ltr' | 'rtl' {
  if (setting === 'ltr' || setting === 'rtl') return setting;
  return rtlLanguages.has(baseLanguage(language)) ? 'rtl' : 'ltr';
}
