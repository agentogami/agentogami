# Adding a language to Studio and the chat page

Studio (this folder) and the delivered chat page (`src/chat/messages`) both find a language by its file names. Adding one is adding files; no code changes.

1. Check the code is in `languages.json` (`en`, `fa`, `es`, `ko`, `ja`, `zh-CN`, `fr`, `ar`). The list sets the picker's order and each language's own name. A language that has no message files yet is not offered in the picker.
2. Studio: for every English file in `messages/` (`en.json` and `<area>.en.json`), add a file with the same area and your code: `<code>.json` and `<area>.<code>.json`. For example `fr.json`, `shell.fr.json`, `agent.fr.json`. Keep the English key order, and write every key. A key may be left out only if it ends in `.one` and the language has no singular form.
   - Counted messages: a message with a `.one` sibling is counted. The plain key is the form for the language's `other` category; `<key>.one` is used for exactly 1. A language whose plural rules (`Intl.PluralRules(code)`) have more categories may add `<key>.zero`, `<key>.two`, `<key>.few` and `<key>.many`: Arabic has all of them, and Studio reads `<key>.<category>` first, then `<key>.one` for 1, then the plain key. A category the language does not have is refused by the parity test. A form may leave out the count (`محادثتان`), never another placeholder. The plain key must then read right for the `other` category (in Arabic: 100, 101 and the rest).
3. Chat page: add `src/chat/messages/<code>.json` with the same keys as `en.json`.
4. Read `GLOSSARY.md`, use its words, and add your language's column for the terms you choose.
5. Record the language in `status.json` (status "draft, needs a native reader", and the dev commit your translation was made from): run `node scripts/i18n-stale.mjs --mark <code>` from a branch cut from dev, and it writes the entry.
6. From `ui/`: `npm run check:design-system` runs `scripts/i18n.test.mjs` (same keys as English, none empty, same `{placeholders}`, valid JSON, status and glossary present). `npm run build` must pass, and `npm run test:i18n-bundle` (after the build) checks that the new language is its own chunk and is not in the main bundle. Then switch to the language in Studio and look at Home.

Every language but English is its own chunk, fetched only when it is chosen; nothing to configure.

Right-to-left languages (`fa`, `ar`) need nothing more: the page direction follows the language. Studio and the chat page fall back to English for a key the language lacks.

To see which translations have fallen behind English: `npm run i18n:stale` lists, per language, the keys whose English text changed since the recorded source and the keys that are missing. When a translator has caught up, `node scripts/i18n-stale.mjs --mark <code>` records the new source.

A build that adds Studio screens through `src/extensions` brings its own words per language (`ExtensionMessages` in `src/extensions/types.ts`). English is an object; every other language can be a loader, `fr: () => import('./messages.fr.json').then(m => m.default)`, so it is its own chunk too and is fetched together with Studio's words for that language.
