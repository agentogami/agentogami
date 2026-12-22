// The languages Studio and the delivered chat page are built for, in the order the picker lists them: one list for both bundles
// (languages.json, also read by the i18n tests). A language is offered only once its message files exist (i18n/messages and
// chat/messages), so adding one is adding those files; this list only names it, in its own words, and says which way it reads.
import list from './languages.json';

export type SupportedLanguage = { code: string; name: string; dir: 'ltr' | 'rtl' };
export const supportedLanguages: readonly SupportedLanguage[] = list as SupportedLanguage[];

/** Right-to-left scripts. Wider than the supported list: an agent's page may be set to a language Studio has no words for. */
export const rtlLanguages: ReadonlySet<string> = new Set(['fa', 'ar', 'he', 'ur', 'ps', 'ckb', 'ku', 'sd', 'yi', 'dv', 'ug']);

export function baseLanguage(tag: string): string { return tag.toLowerCase().split('-')[0] ?? 'en'; }

/** The offered language a browser or agent language tag means, or undefined. `fr-CA` gives `fr`; every Chinese tag (`zh`, `zh-Hans`,
 * `zh-TW`) gives `zh-CN`, the one Chinese Studio has; `zh-CN` is matched whole before its base. */
export function matchLanguage(tag: string, offered: readonly string[]): string | undefined {
  const lower = tag.toLowerCase();
  const find = (wanted: string) => offered.find(code => code.toLowerCase() === wanted);
  return find(lower) ?? find(baseLanguage(lower)) ?? (baseLanguage(lower) === 'zh' ? find('zh-cn') : undefined);
}

/** The supported languages that have message files, in the list's order. `codes` are the languages found on disk. */
export function offeredLanguages(codes: Iterable<string>): string[] {
  const have = new Set(codes);
  return supportedLanguages.map(language => language.code).filter(code => have.has(code));
}

export function languageName(code: string): string { return supportedLanguages.find(language => language.code === code)?.name ?? code; }
