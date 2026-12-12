import type { Page } from '@playwright/test';

/** Studio redesign slice 5: the row holds Talk, Conversations and Settings; everything technical is an Advanced section, reached
 * from the one Advanced link at the bottom of Settings. This opens a destination by its visible name, as a person would get there. The
 * older names still work and open where their content went: Agent and Try & runs are Talk; Where it works, Knowledge & connections and
 * Versions are Settings; Quality is Advanced › Tests; Tools, Files, Checks and Activity are Advanced sections. */
const MOVED: Record<string, { tab: string; section?: string }> = {
  Agent: { tab: 'Talk to Brain' }, 'Try & runs': { tab: 'Talk to Brain' }, Talk: { tab: 'Talk to Brain' },
  Conversations: { tab: 'User Chats' }, 'گفتگوها': { tab: 'گفتگوهای کاربران' },
  'Where it works': { tab: 'Settings' }, 'Knowledge & connections': { tab: 'Settings' },
  'دانش و اتصال‌ها': { tab: 'تنظیمات' }, Versions: { tab: 'Settings' }, Quality: { tab: 'Settings', section: 'Tests' },
  Tools: { tab: 'Settings', section: 'Tools' }, Files: { tab: 'Settings', section: 'Files' }, Checks: { tab: 'Settings', section: 'Checks' },
  Activity: { tab: 'Settings', section: 'Activity' },
};

export async function openAgentTab(page: Page, label: string): Promise<void> {
  const nav = page.getByRole('navigation', { name: 'Agent tabs', exact: true });
  const direct = nav.getByRole('link', { name: label, exact: true });
  if (await direct.count()) { await direct.click(); return; }
  const moved = MOVED[label];
  if (!moved) throw new Error(`no destination named ${label}`);
  const advanced = page.getByRole('navigation', { name: 'Advanced sections' });
  if (moved.section && await advanced.count()) { await advanced.getByRole('link', { name: moved.section, exact: true }).click(); return; }
  await nav.getByRole('link', { name: moved.tab, exact: true }).click();
  if (!moved.section) return;
  await page.getByRole('link', { name: /^(Advanced|پیشرفته)$/ }).click();
  await advanced.getByRole('link', { name: moved.section, exact: true }).click();
}
