import type { Page } from '@playwright/test';
import { viewStorageKey } from '../src/store/viewKey';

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

/** Switch between Simple and Advanced (Developer Inspector Mode) live inside an already-loaded page. */
export async function switchView(page: Page, mode: 'simple' | 'advanced') {
  const token = await page.evaluate(() => {
    try { return localStorage.getItem('agentogami_token'); } catch { return null; }
  });
  const key = viewStorageKey(token);
  await page.evaluate(([k, v]) => {
    try { localStorage.setItem(k, v); } catch { /* blocked storage */ }
    window.dispatchEvent(new StorageEvent('storage', { key: k, newValue: v }));
  }, [key, mode] as const);
}
