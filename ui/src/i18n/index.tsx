// 05.57: Studio's own words, one message file per language (messages/<language>.json). Only Studio's chrome is
// translated: the client's and the agent's words (a question, a summary, a page name) are shown as they were written and
// are never machine-translated. A key a language does not have falls back to English. Advanced surfaces do not call
// `useText` and stay English (wrap them in <AdvancedScope> inside a right-to-left page). The delivered chat page has its
// own files (chat/messages) because it ships as a separate bundle; the language rules are shared from there.
import { createContext, useCallback, useContext, useEffect, useMemo, useState, type ReactNode } from 'react';
import { loadChatLanguage } from '../chat/i18n';
import { baseLanguage, languageName, matchLanguage, offeredLanguages, rtlLanguages } from './languages';
import enBase from './messages/en.json';
import enShell from './messages/shell.en.json';
import enAgent from './messages/agent.en.json';
import enRun from './messages/run.en.json';
import enHome from './messages/home.en.json';
import enConsole from './messages/console.en.json';
import enAdmin from './messages/admin.en.json';
import enConnect from './messages/connect.en.json';
import enBilling from './messages/billing.en.json';
import enWebhooks from './messages/webhooks.en.json';
import enRedesign from './messages/redesign.en.json';
import enTeam from './messages/team.en.json';
import enModels from './messages/models.en.json';
import enOperator from './messages/operator.en.json';
import enTrace from './messages/trace.en.json';
import enUse from './messages/use.en.json';
import { extensionMessages } from '../extensions/messages';

// English is written in part files by area (base, shell and Home, the Agent page, runs, the appliance's owner console, the admin
// panel, Connect, billing, webhooks, ...) so that the areas can be edited side by side; no key is in two parts. It is imported by name so
// that `MessageKey` is typed from it. Every other language is found by file name: `messages/<code>.json` is its base part and
// `messages/<area>.<code>.json` its areas. Adding a language is adding those files (and its line in languages.json), nothing here.
// The i18n tests (scripts/i18n.test.mjs) read the files and check every shipped language against English.
const en = { ...enBase, ...enShell, ...enAgent, ...enRun, ...enHome, ...enConsole, ...enAdmin, ...enConnect, ...enBilling, ...enWebhooks, ...enRedesign, ...enTeam, ...enModels, ...enOperator, ...enTrace, ...enUse };
type Words = Partial<Record<string, string>>;

/** The message files of every language but English, as loaders: a language is its own chunk (vite.config.ts), fetched only when it is
 * chosen. `base` is the language's `<code>.json`, the file that makes it offered. */
const loaders: Record<string, { base: boolean; load: Array<() => Promise<Words>> }> = {};
for (const [path, load] of Object.entries(import.meta.glob<Words>('./messages/*.json', { import: 'default' }))) {
  const name = path.slice(path.lastIndexOf('/') + 1, -'.json'.length).split('.'); // shell.es.json and es.json are both `es`
  const code = name[name.length - 1]!;
  if (code === 'en') continue;
  const entry = loaders[code] ??= { base: false, load: [] };
  entry.base ||= name.length === 1;
  entry.load.push(load);
}
export type MessageKey = keyof typeof en;
/** The words of each language loaded so far. English is always here (it is part of the main bundle); another language arrives through
 * `loadLanguage`. A registered Studio extension's words (src/extensions) come first, so they never replace one of Studio's own. */
export const messageSets: Record<string, Words> & { en: typeof en } = { en };
const files: Record<string, Partial<Record<MessageKey, string>>> = { en: { ...(typeof extensionMessages.en === 'function' ? {} : extensionMessages.en), ...en } };
/** An extension's words for a language: an object, or a loader that fetches them (types.ts). Nothing for a language it has none for. */
async function extensionWords(language: string): Promise<Words> {
  const words = extensionMessages[language];
  return typeof words === 'function' ? words() : words ?? {};
}
/** True when `key` has a message in English (a key written in code but not in the file shows as itself). */
export function hasMessage(key: string): key is MessageKey { return key in files.en; }
/** Languages Studio has message files for (a supported language with no files yet is not offered), in the picker's order. `auto` follows the browser. */
export const studioLanguages = offeredLanguages(['en', ...Object.keys(loaders).filter(code => loaders[code]!.base)]);
export type LanguageSetting = 'auto' | string;
export const languageStorageKey = 'agentogami_studio_language';

/** True when the language's words are in memory (English always is). */
export function isLoaded(language: string): boolean { return language in files; }

/** Fetches a language's words (once). `translate` stays synchronous: the caller loads the language first. Resolves false, and the page
 * stays in English, when the files cannot be fetched (offline, or a deploy replaced the chunk). */
const loading: Record<string, Promise<boolean>> = {};
export function loadLanguage(language: string): Promise<boolean> {
  const entry = loaders[language];
  if (isLoaded(language) || !entry) return Promise.resolve(isLoaded(language));
  return loading[language] ??= Promise.all([...entry.load.map(load => load()), loadChatLanguage(language), extensionWords(language)]).then(parts => {
    const words: Words = {};
    for (const part of parts.slice(0, entry.load.length) as Words[]) Object.assign(words, part);
    messageSets[language] = words;
    files[language] = { ...(parts[parts.length - 1] as Words), ...words } as Partial<Record<MessageKey, string>>;
    return true;
  }, () => { delete loading[language]; return false; });
}
/** The language the page starts in: the saved choice or the browser's, loaded. Nothing in it needs to wait for anything else. */
export function resolveLanguage(setting: LanguageSetting, browser: string): string {
  return matchLanguage(setting === 'auto' ? browser || 'en' : setting, studioLanguages) ?? 'en';
}
export function directionOf(language: string): 'ltr' | 'rtl' { return rtlLanguages.has(baseLanguage(language)) ? 'rtl' : 'ltr'; }

/** Numbers use the language's own digits (Persian digits for Persian); words from the client stay as they are. */
function number(language: string, value: string | number): string {
  return typeof value === 'number' ? new Intl.NumberFormat(language).format(value) : value;
}

/** The count a message is about: `n`, else `count`. One in any of the language's digits (a caller may pass the number already formatted). */
const isOne = (vars: Record<string, string | number>): boolean => {
  const value = vars.n ?? vars.count;
  return value === 1 || value === '1' || value === '۱' || value === '١';
};

export function translate(language: string, key: MessageKey, vars: Record<string, string | number> = {}): string {
  // A count of one reads in the singular: a message may have a `<key>.one` sibling in the same language ("1 conversation this week"). A
  // language without one keeps the plain message (Persian does not inflect), never another language's words.
  const one = isOne(vars) ? files[language]?.[`${key}.one` as MessageKey] : undefined;
  const template = one ?? files[language]?.[key] ?? files.en[key];
  if (template === undefined) return key; // a key nobody wrote: show it rather than fail
  return template.replace(/\{(\w+)\}/g, (whole, name: string) => name in vars ? number(language, vars[name]) : whole);
}

type Language = {
  /** False outside a provider: the English words and no `lang`/`dir` attributes, so the component behaves as before. */
  scoped: boolean; setting: LanguageSetting; language: string; dir: 'ltr' | 'rtl';
  setSetting: (value: LanguageSetting) => void;
};
const standalone: Language = { scoped: false, setting: 'en', language: 'en', dir: 'ltr', setSetting: () => undefined };
const Context = createContext<Language>(standalone);

function stored(): LanguageSetting {
  try { const value = localStorage.getItem(languageStorageKey); return value && (value === 'auto' || studioLanguages.includes(value)) ? value : 'auto'; }
  catch { return 'auto'; }
}

/** Holds the person's language choice (this browser only; it is a display preference, not agent data). */
export function LanguageProvider({ children, initial }: { children: ReactNode; initial?: LanguageSetting }) {
  const browser = typeof navigator === 'undefined' ? 'en' : navigator.language;
  const [setting, set] = useState<LanguageSetting>(() => initial ?? stored());
  // The first render waits for the language's words (a few KB from the host, once), so the page never shows English first and then
  // changes. English is already here, so it never waits; a language that cannot be fetched leaves the page in English.
  const [ready, setReady] = useState(() => isLoaded(resolveLanguage(setting, browser)));
  useEffect(() => {
    if (ready) return;
    let live = true;
    void loadLanguage(resolveLanguage(setting, browser)).then(() => { if (live) setReady(true); });
    return () => { live = false; };
  }, [ready, setting, browser]);
  // A switch loads the new language first and changes the setting after, so the page goes from one language straight to the other.
  const setSetting = useCallback((value: LanguageSetting) => {
    void loadLanguage(resolveLanguage(value, browser)).then(loaded => {
      if (!loaded) return; // the choice stays as it was
      set(value);
      try { localStorage.setItem(languageStorageKey, value); } catch { /* the choice just lasts until reload */ }
    });
  }, [browser]);
  const value = useMemo<Language>(() => {
    const wanted = resolveLanguage(setting, browser);
    const language = isLoaded(wanted) ? wanted : 'en';
    return { scoped: true, setting, language, dir: directionOf(language), setSetting };
  }, [setting, setSetting, browser, ready]);
  // N4: the document itself follows the page language (`<html lang="fa" dir="rtl">`): it was `lang="en"` on a Persian page, which a
  // screen reader, the browser's spell checker and its translation offer all read.
  useEffect(() => {
    document.documentElement.lang = value.language;
    document.documentElement.dir = value.dir;
  }, [value.language, value.dir]);
  return ready ? <Context.Provider value={value}>{children}</Context.Provider> : null;
}

export function useLanguage(): Language { return useContext(Context); }

/** `t(key, vars)`: the message in the person's language. */
export function useText() {
  const { language } = useContext(Context);
  return useCallback((key: MessageKey, vars?: Record<string, string | number>) => translate(language, key, vars), [language]);
}

/** The `lang` and `dir` a Simple-view root carries: none outside a provider, so a parent's direction still applies. */
export function useScopeAttributes(): { lang?: string; dir?: 'ltr' | 'rtl' } {
  const { scoped, language, dir } = useContext(Context);
  return scoped ? { lang: language, dir } : {};
}

/** Advanced stays English and left to right, even inside a right-to-left page. */
export function AdvancedScope({ children, className }: { children: ReactNode; className?: string }) {
  return <div lang="en" dir="ltr" className={className}>{children}</div>;
}

/** The language setting: where the person picks Studio's language, each in its own name so a person can find theirs. */
export function LanguageSetting() {
  const { language, setSetting } = useLanguage();
  const t = useText();
  return <label className="ui-field"><span>{t('language.label')}</span>
    <select aria-label="Language" value={language} onChange={event => setSetting(event.target.value)}>
      {studioLanguages.map(code => <option key={code} value={code}>{languageName(code)}</option>)}
    </select></label>;
}
