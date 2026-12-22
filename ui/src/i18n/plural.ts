// Which words of a counted message to use: one message may have a sibling for each plural category of its language, written
// `<key>.<category>` (`quality.dayLimitNote.one`; Arabic also has `.zero`, `.two` and `.few`). The plain `<key>` is the category `other`
// (and `many`, where a language has no separate message for it). The categories come from the browser's own `Intl.PluralRules`, so a
// language needs no table here. Kept apart from index.tsx so a plain unit test can read it (scripts/plural.test.mjs).

const rules: Record<string, Intl.PluralRules> = {};
/** The plural rules of a language, made once: `translate` runs for every message on the page. */
function rulesOf(language: string): Intl.PluralRules {
  try { return rules[language] ??= new Intl.PluralRules(language); } catch { return rules.en ??= new Intl.PluralRules('en'); }   // a tag the browser does not know
}

/** The categories a language has (`en`: one, other; `ar`: zero, one, two, few, many, other). The i18n tests allow a `<key>.<category>` message
 * only for these. */
export function pluralCategories(language: string): readonly string[] { return rulesOf(language).resolvedOptions().pluralCategories; }

/** Digits of another script (Arabic-Indic, Persian) and the group and decimal marks a formatted number may carry. */
const digits = (text: string): string => text.replace(/[٠-٩]/g, c => String(c.charCodeAt(0) - 0x660))
  .replace(/[۰-۹]/g, c => String(c.charCodeAt(0) - 0x6f0)).replace(/٫/g, '.').replace(/[,٬\s  ']/g, '');

/** The count a message is about: `n`, else `count`. A caller may pass it already formatted in the page language ("۱", "١٢", "1,234"). */
export function countOf(vars: Record<string, string | number>): number | undefined {
  const value = vars.n ?? vars.count;
  if (value === undefined) return undefined;
  const number = typeof value === 'number' ? value : Number(digits(String(value)));
  return Number.isFinite(number) ? number : undefined;
}

/** The keys to try for `key` and `count`, best first. `<key>.<category>` (not for `other`, which is the plain message), then `<key>.one`
 * for a count of exactly one. A language the CLDR rules give `one` to more than 1 (French and Persian: 0) keeps the plain message for the
 * others, because a `.one` message may spell the number out ("1 conversation"). A message written as an explicit pair (`<key>.other`,
 * `<key>.count`, picked by the caller for anything but one) is looked up under its base key. */
export function pluralKeys(language: string, key: string, count: number): string[] {
  const base = key.replace(/\.(?:other|count)$/, '');
  const category = rulesOf(language).select(count);
  const keys: string[] = [];
  if (category !== 'other' && (category !== 'one' || count === 1)) keys.push(`${base}.${category}`);
  if (count === 1) keys.push(`${base}.one`);
  return [...new Set(keys)];
}

/** The message of `key` for `count` in a language's words, or undefined when the language has none for it (the caller then uses the plain one). */
export function pluralTemplate(words: Partial<Record<string, string>> | undefined, language: string, key: string, count: number | undefined): string | undefined {
  if (!words || count === undefined) return undefined;
  for (const candidate of pluralKeys(language, key, count)) if (words[candidate] !== undefined) return words[candidate];
  return undefined;
}
