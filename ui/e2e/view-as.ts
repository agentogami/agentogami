import type { Page } from '@playwright/test';

/** Start a page in Simple or Advanced view: the viewer's own stored choice, whoever the viewer is (the storage key carries a
 * fingerprint of the sign-in token, which a test may set or change), until the page stores a choice of its own. Agent page track
 * (brief 2026-10-23): the Chat | Work switch and the raw build record are Advanced-view surfaces, so a test of them starts in Advanced. */
export const viewAs = (page: Page, mode: 'simple' | 'advanced') => page.addInitScript(value => {
  const read = Storage.prototype.getItem;
  Storage.prototype.getItem = function (key: string) {
    const stored = read.call(this, key);
    return stored === null && typeof key === 'string' && key.startsWith('agentogami:view:') ? value : stored;
  };
}, mode);
