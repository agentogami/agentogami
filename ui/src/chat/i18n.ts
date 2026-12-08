// 05.57: one message file per language (messages/<language>.json). Client content is never translated here: these are
// the page's own words only. A language without a file uses English.
import en from './messages/en.json';
import fa from './messages/fa.json';
import type { Direction } from './api';

export type Messages = typeof en;
const files: Record<string, Messages> = { en, fa };
const rtl = new Set(['fa', 'ar', 'he', 'ur', 'ps', 'ckb', 'ku', 'sd', 'yi', 'dv', 'ug']);

export function baseLanguage(tag: string): string { return tag.toLowerCase().split('-')[0] ?? 'en'; }

/** The page's language: the agent's setting, else the visitor's browser language. */
export function pageLanguage(setting: string, browser: string): string {
  const wanted = setting === 'auto' ? browser : setting;
  return baseLanguage(wanted || 'en');
}

export function messagesFor(language: string): Messages { return files[baseLanguage(language)] ?? en; }

/** The layout direction. An explicit setting wins; `auto` follows the page's language (a Persian visitor gets a
 * right-to-left page), and each message still sets its own direction from its text (`unicode-bidi: plaintext`). */
export function layoutDirection(setting: Direction, language: string): 'ltr' | 'rtl' {
  if (setting === 'ltr' || setting === 'rtl') return setting;
  return rtl.has(baseLanguage(language)) ? 'rtl' : 'ltr';
}
