// The languages of the documentation site, and the few sentences the site itself writes in each of them.
// English is the root language (its URLs have no prefix). A translator adds Markdown files under docs/i18n/<code>/;
// nothing here changes for a new page. To add a language, add one entry below and its sentences (see CONTRIBUTING.md,
// "Translating the docs").
//
// code      the folder name under docs/i18n/ and under the site's URL (lower case, Starlight's locale key)
// label     the name shown in the language picker, in the language itself
// lang      the BCP-47 tag Starlight uses for the page language and its built-in interface texts
// dir       writing direction
// audience  the label of the "Who this is for: ..." line under a page title, so that line keeps its look
// notice    the sentences of the "translated from English" box on every translated page
//           draft(en)    shown while the status is "draft, needs a native reader"; `en` is a link to the English page
//           checked(en, name)  shown when the status is "checked by <name>"
//           stale        added when the English page has changed since the translation was made
export const LOCALES = {
  ko: {
    label: '한국어',
    lang: 'ko',
    dir: 'ltr',
    audience: '대상:',
    notice: {
      draft: (en) => `이 문서는 ${en} 원문을 번역한 것이며, 원어민이 아직 검토하지 않았습니다.`,
      checked: (en, name) => `이 문서는 ${en} 원문을 번역한 것이며, ${name}님이 검토했습니다.`,
      stale: '이후 영어 원문이 바뀌었으므로 영어 문서가 더 최신일 수 있습니다.',
      english: '영어',
    },
  },
  ja: {
    label: '日本語',
    lang: 'ja',
    dir: 'ltr',
    audience: '対象読者:',
    notice: {
      draft: (en) => `このページは${en}の原文から翻訳したもので、ネイティブスピーカーによる確認はまだ済んでいません。`,
      checked: (en, name) => `このページは${en}の原文から翻訳したもので、${name} さんが確認しました。`,
      stale: 'その後、英語の原文が更新されたため、英語版のほうが新しい可能性があります。',
      english: '英語',
    },
  },
  'zh-cn': {
    label: '简体中文',
    lang: 'zh-CN',
    dir: 'ltr',
    audience: '适合谁：',
    notice: {
      draft: (en) => `本页译自${en}原文，尚未经母语者审校。`,
      checked: (en, name) => `本页译自${en}原文，已由 ${name} 审校。`,
      stale: '此后英文原文已有更新，英文版可能更新。',
      english: '英文',
    },
  },
  fr: {
    label: 'Français',
    lang: 'fr',
    dir: 'ltr',
    audience: 'Pour qui :',
    notice: {
      draft: (en) => `Traduit de l’${en} ; un locuteur natif ne l’a pas encore vérifié.`,
      checked: (en, name) => `Traduit de l’${en} ; vérifié par ${name}.`,
      stale: 'La page anglaise a changé depuis ; elle peut être plus à jour.',
      english: 'anglais',
    },
  },
  es: {
    label: 'Español',
    lang: 'es',
    dir: 'ltr',
    audience: 'Para quién:',
    notice: {
      draft: (en) => `Traducido del ${en}; un hablante nativo todavía no lo ha revisado.`,
      checked: (en, name) => `Traducido del ${en}; revisado por ${name}.`,
      stale: 'La página en inglés ha cambiado desde entonces; puede estar más actualizada.',
      english: 'inglés',
    },
  },
  ar: {
    label: 'العربية',
    lang: 'ar',
    dir: 'rtl',
    audience: 'لمن هذه الصفحة:',
    notice: {
      draft: (en) => `تُرجمت هذه الصفحة عن ${en}، ولم يراجعها بعدُ متحدث أصلي للغة.`,
      checked: (en, name) => `تُرجمت هذه الصفحة عن ${en}، وراجعها ${name}.`,
      stale: 'تغيّرت الصفحة الإنجليزية منذ ذلك الحين، وقد تكون أحدث من هذه.',
      english: 'الإنجليزية',
    },
  },
  fa: {
    label: 'فارسی',
    lang: 'fa',
    dir: 'rtl',
    audience: 'این صفحه برای چه کسی است:',
    notice: {
      draft: (en) => `این صفحه از ${en} ترجمه شده و هنوز یک گویشور بومی آن را بررسی نکرده است.`,
      checked: (en, name) => `این صفحه از ${en} ترجمه شده و ${name} آن را بررسی کرده است.`,
      stale: 'صفحهٔ انگلیسی از آن زمان تغییر کرده و ممکن است به‌روزتر باشد.',
      english: 'انگلیسی',
    },
  },
};

// The two values a page's `translation.status` may take: the first until a native speaker has read the page, the
// second (with the reader's name) after.
export const STATUS_DRAFT = 'draft, needs a native reader';
export const STATUS_CHECKED = /^checked by (.+)$/;

// Pages that are never translated: the language versions link to the English page. (CHANGELOG.md and the other root
// files are not in docs/, so they are not translated either.)
export const NOT_TRANSLATED = {
  'REFERENCE-PARAMETERS.md': 'about 65,000 words of parameter tables that change with every default; it stays in English',
  'README.md': 'the site home page is docs-site/src/content/docs/index.mdx, and docs/README.md only feeds the sidebar',
};
