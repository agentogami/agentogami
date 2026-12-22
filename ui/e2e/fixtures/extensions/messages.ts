// The sample registry's words (e2e/fixtures/extensions/index.tsx).
import type { ExtensionMessages } from '../../../src/extensions/types';

export const extensionMessages: ExtensionMessages = {
  en: { 'sample.tab': 'Sample tab', 'sample.panel': 'The sample panel', 'sample.menu': 'Sample page', 'sample.page': 'The sample page',
    'sample.hidden': 'Never shown', 'usage.title': 'An extension cannot rename this', 'sample.pricing': 'The sample pricing page',
    'sample.shell': 'The sample shell part heard its event', 'sample.chip': 'Sample chip', 'sample.admin': 'Sample section',
    'sample.admin.sub': 'A section a build adds', 'sample.admin.panel': 'The sample admin panel', 'sample.crumb': 'Sample prices' },
  // Another language is a loader, as a build's own languages are: its words are fetched only when the language is chosen. The flag lets
  // the journey see that they were not fetched while the page was in English.
  fa: async () => {
    (globalThis as { sampleFaLoaded?: boolean }).sampleFaLoaded = true;
    return { 'sample.tab': 'زبانهٔ نمونه', 'sample.panel': 'صفحهٔ نمونه', 'sample.menu': 'برگهٔ نمونه', 'sample.page': 'برگهٔ نمونه',
        'sample.hidden': 'هرگز دیده نمی‌شود', 'sample.pricing': 'برگهٔ قیمت نمونه', 'sample.shell': 'بخش نمونه رویداد را شنید',
        'sample.chip': 'نشان نمونه', 'sample.admin': 'بخش نمونه', 'sample.admin.sub': 'بخشی که یک ساخت می‌افزاید',
        'sample.admin.panel': 'صفحهٔ مدیریت نمونه', 'sample.crumb': 'قیمت‌های نمونه' };
  },
};
