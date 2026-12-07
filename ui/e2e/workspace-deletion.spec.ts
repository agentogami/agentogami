import { expect, test, type Page, type Route } from '@playwright/test';
import { visibleTextProblems } from '../src/components/ui/plain-words.mjs';

//  S10: the owner's confirmation before a workspace is erased. The host is mocked at the network edge; what the spec
// pins is what a person reads and what the component sends: what will be erased, the kept shared items, the legacy residue
//, the refusal reasons with the busy ids, the notice word for word, and that "deleted" never shows before the host
// says `erased`.
const WORKSPACE = 'ws_0123456789ab';
const NOTICE = 'erased from agentogami; copies already exported or sent, and backups, are not. Usage records (amounts only, no content) are kept for billing.';
const BUSY_RUN = 'run_aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa';
const BUDGET_ATTEMPT = 'attempt_bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb';

const clean = {
  workspace_id: WORKSPACE, state: 'active', can_delete: true, resumable: false, notice: NOTICE, refusals: [],
  erase: { runtime: { members: 3 }, dispatch: { members: 2 }, vault: { members: 1 }, budget: { members: 0 }, credentials: { members: 1, sealed: 1, invites: 0 } },
  kept: {}, residue: {},
};
const withKept = { ...clean, kept: { credentials: ['shared-credential-ref'] }, residue: { runtime: ['run_legacy000000000000000000000001'] } };
const busy = {
  ...clean, can_delete: false,
  refusals: [
    { custodian: 'runtime', reason: 'workspace runs cannot be erased completely', busy: [BUSY_RUN], residue: [], shared: [] },
    { custodian: 'budget', reason: 'workspace budget rows cannot be erased completely', busy: [BUDGET_ATTEMPT], residue: [], shared: [] },
  ],
};
const erased = { workspace_id: WORKSPACE, state: 'erased', complete: true, kept: {}, kept_counts: {}, notice: NOTICE };

type Call = { method: string; path: string };
type Answers = { preview?: [number, unknown]; deletes?: Array<[number, unknown]>; hold?: Promise<void> };
async function host(page: Page, answers: Answers) {
  const calls: Call[] = [];
  const deletes = [...(answers.deletes ?? [[200, erased]])];
  await page.route('**/api/workspaces/**', async (route: Route) => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    calls.push({ method: request.method(), path });
    if (request.method() === 'GET') { const [status, json] = answers.preview ?? [200, clean]; return route.fulfill({ status, json }); }
    if (answers.hold) await answers.hold;
    const [status, json] = deletes.length > 1 ? deletes.shift()! : deletes[0];
    return route.fulfill({ status, json });
  });
  return calls;
}
const open = async (page: Page, query = '') => {
  await page.goto(`/e2e/workspace-deletion.html${query}`);
  await page.getByRole('button', { name: 'Delete this agent' }).click();
  return page.getByRole('dialog');
};

test.describe('the deletion confirmation', () => {
  test('says what will be erased, in plain words, and sends nothing until the owner confirms', async ({ page }) => {
    const calls = await host(page, {});
    const dialog = await open(page);
    await expect(dialog.getByRole('heading', { name: 'Delete this agent?' })).toBeVisible();
    const erase = dialog.getByRole('region', { name: 'What will be erased' });
    await expect(erase.getByText('Conversations and runs: 3')).toBeVisible();
    await expect(erase.getByText('Approvals, permissions and uploaded files: 2')).toBeVisible();
    await expect(erase.getByText('Secrets in the vault: 1')).toBeVisible();
    await expect(erase.getByText('Usage limits')).toHaveCount(0);
    expect(calls).toEqual([{ method: 'GET', path: `/api/workspaces/${WORKSPACE}/deletion` }]);
    expect(visibleTextProblems(await page.locator('body').innerText(), [WORKSPACE])).toEqual([]);
  });

  test('shows the  notice word for word', async ({ page }) => {
    await host(page, {});
    const dialog = await open(page);
    const notice = dialog.getByRole('region', { name: 'What deleting does not reach' });
    await expect(notice.getByText(NOTICE, { exact: true })).toBeVisible();
  });

  test('lists what is kept because something else uses it, and the older records that cannot be proved', async ({ page }) => {
    await host(page, { preview: [200, withKept] });
    const dialog = await open(page);
    const kept = dialog.getByRole('region', { name: 'Kept, because something else uses it' });
    await expect(kept.getByText('Saved credentials and invite links: 1')).toBeVisible();
    await kept.getByText('Show which items (1)').click();
    await expect(kept.getByText('shared-credential-ref')).toBeVisible();
    const residue = dialog.getByRole('region', { name: 'Older records that cannot be proved yours' });
    await expect(residue.getByText('Conversations and runs: 1')).toBeVisible();
  });

  test('names every reason it cannot start, with the busy ids, and the delete button stays off', async ({ page }) => {
    const calls = await host(page, { preview: [200, busy] });
    const dialog = await open(page);
    const why = dialog.getByRole('alert', { name: 'Why it cannot be deleted now' });
    await expect(why.getByText('workspace runs cannot be erased completely')).toBeVisible();
    await expect(why.getByText('workspace budget rows cannot be erased completely')).toBeVisible();
    await why.getByText('Show which busy items (1)').first().click();
    await expect(why.getByText(BUSY_RUN)).toBeVisible();
    await why.getByText('Show which busy items (1)').last().click();
    await expect(why.getByText(BUDGET_ATTEMPT)).toBeVisible();
    await expect(dialog.getByRole('button', { name: 'Delete permanently' })).toBeDisabled();
    expect(calls.filter(call => call.method === 'DELETE')).toEqual([]);
  });

  test('never says deleted before the host does, then says it and tells the page', async ({ page }) => {
    let release!: () => void;
    const hold = new Promise<void>(resolve => { release = resolve; });
    const calls = await host(page, { hold });
    const dialog = await open(page);
    await dialog.getByRole('button', { name: 'Delete permanently' }).click();
    await expect(dialog.getByRole('button', { name: 'Deleting' })).toBeDisabled();
    await expect(dialog.getByText('The agent is deleted.')).toHaveCount(0);
    await expect(dialog.getByRole('heading', { name: 'Agent deleted' })).toHaveCount(0);
    expect(calls.filter(call => call.method === 'DELETE')).toHaveLength(1);
    release();
    await expect(dialog.getByRole('status')).toHaveText('The agent is deleted.');
    await expect(dialog.getByRole('heading', { name: 'Agent deleted' })).toBeVisible();
    await expect(dialog.getByText(NOTICE, { exact: true })).toBeVisible();
    await expect(page.locator('body')).not.toHaveAttribute('data-deleted', 'yes');
    await dialog.getByRole('button', { name: 'Close' }).click();
    await expect(page.locator('body')).toHaveAttribute('data-deleted', 'yes');
  });

  test('a deletion the host refused at the last moment shows the reasons and is not a success', async ({ page }) => {
    await host(page, { deletes: [[409, { error: 'deletion_refused', state: 'active', refusals: busy.refusals, notice: NOTICE }]] });
    const dialog = await open(page);
    await dialog.getByRole('button', { name: 'Delete permanently' }).click();
    await expect(dialog.getByRole('alert', { name: 'Why it cannot be deleted now' })).toBeVisible();
    await expect(dialog.getByRole('button', { name: 'Delete permanently' })).toBeDisabled();
    await expect(dialog.getByText('The agent is deleted.')).toHaveCount(0);
    await expect(page.locator('body')).not.toHaveAttribute('data-deleted', 'yes');
  });

  test('a deletion that stopped half way says so and finishes on the next press', async ({ page }) => {
    const calls = await host(page, { deletes: [
      [503, { error: 'deletion_incomplete', state: 'retiring', step: 'physical', message: 'the deletion was decided and is not finished: repeat the request', notice: NOTICE }],
      [200, erased]] });
    const dialog = await open(page);
    await dialog.getByRole('button', { name: 'Delete permanently' }).click();
    await expect(dialog.getByRole('alert')).toContainText('started and is not finished');
    await expect(dialog.getByText('The agent is deleted.')).toHaveCount(0);
    await expect(dialog.getByRole('heading', { name: 'Finish deleting this agent' })).toBeVisible();
    await dialog.getByRole('button', { name: 'Finish deleting' }).click();
    await expect(dialog.getByRole('status')).toHaveText('The agent is deleted.');
    expect(calls.filter(call => call.method === 'DELETE')).toHaveLength(2);
  });

  test('a 200 that is not "erased" is not taken as a success', async ({ page }) => {
    await host(page, { deletes: [[200, { ...erased, state: 'retiring' }]] });
    const dialog = await open(page);
    await dialog.getByRole('button', { name: 'Delete permanently' }).click();
    await expect(dialog.getByRole('alert')).toContainText('could not be confirmed');
    await expect(dialog.getByText('The agent is deleted.')).toHaveCount(0);
    await expect(page.locator('body')).not.toHaveAttribute('data-deleted', 'yes');
  });

  test('when something was kept it says not everything could be erased and lists it under a neutral heading', async ({ page }) => {
    await host(page, { deletes: [[200, { ...erased, complete: false, kept: { credentials: ['shared-credential-ref'], runtime: ['run_legacy000000000000000000000001'] },
      kept_counts: { credentials: 1, runtime: 1 } }]] });
    const dialog = await open(page);
    await dialog.getByRole('button', { name: 'Delete permanently' }).click();
    await expect(dialog.getByRole('status')).toHaveText('Not everything could be erased. What was kept is listed below.');
    const kept = dialog.getByRole('region', { name: 'Kept and listed' });
    await expect(kept.getByText('Saved credentials and invite links: 1')).toBeVisible();
    await expect(kept.getByText('Conversations and runs: 1')).toBeVisible();
    await expect(dialog.getByRole('region', { name: 'Kept, because something else uses it' })).toHaveCount(0);
  });

  test('says the usage records are kept, beside the  wording', async ({ page }) => {
    await host(page, {});
    const dialog = await open(page);
    await expect(dialog.getByText('Usage records (amounts only, no content) are kept for billing.')).toBeVisible();
  });

  test('a second press while another call is deleting says so and decides nothing', async ({ page }) => {
    await host(page, { deletes: [[409, { error: 'deletion_running', message: 'x', notice: NOTICE }]] });
    const dialog = await open(page);
    await dialog.getByRole('button', { name: 'Delete permanently' }).click();
    await expect(dialog.getByRole('alert')).toContainText('already running');
    await expect(dialog.getByText('The agent is deleted.')).toHaveCount(0);
    await expect(dialog.getByRole('button', { name: 'Delete permanently' })).toBeEnabled();
  });

  test('shows Persian words from the catalogue, right to left, and the notice in Persian', async ({ page }) => {
    await host(page, { preview: [200, withKept] });
    await page.goto('/e2e/workspace-deletion.html?lang=fa');
    await expect(page.getByRole('heading', { name: 'حذف این دستیار', exact: true })).toBeVisible();
    await expect(page.getByText('هرچه این دستیار دارد پاک می‌شود و بازگردانی نمی‌شود.')).toBeVisible();
    await page.getByRole('button', { name: 'حذف این دستیار' }).click();
    const dialog = page.getByRole('dialog');
    await expect(dialog.getByRole('heading', { name: 'این دستیار حذف شود؟' })).toBeVisible();
    await expect(dialog.getByText('گفتگوها و اجراها: ۳')).toBeVisible();
    await expect(dialog.getByRole('region', { name: 'آنچه حذف به آن نمی‌رسد' })).toContainText('سابقهٔ مصرف');
    await expect(dialog.getByRole('button', { name: 'حذف همیشگی' })).toBeEnabled();
    await expect(page.locator('.workspace-deletion')).toHaveAttribute('dir', 'rtl');
    await expect(dialog.getByText('Delete permanently')).toHaveCount(0);
  });

  test('an already started deletion is offered to finish, and an erased agent says it is gone', async ({ page }) => {
    await host(page, { preview: [200, { ...clean, state: 'retiring', resumable: true, can_delete: true, erase: {} }] });
    const dialog = await open(page);
    await expect(dialog.getByText('A deletion of this agent was started and is not finished.')).toBeVisible();
    await expect(dialog.getByRole('button', { name: 'Finish deleting' })).toBeEnabled();
    await page.unroute('**/api/workspaces/**');
    await host(page, { preview: [200, { ...erased, can_delete: false, resumable: false, erase: {}, residue: {}, refusals: [] }] });
    await dialog.getByRole('button', { name: 'Cancel' }).click();
    await page.getByRole('button', { name: 'Delete this agent' }).click();
    await expect(page.getByRole('dialog').getByRole('status')).toHaveText('The agent is deleted.');
  });

  test('a deployment that cannot delete says so and changes nothing', async ({ page }) => {
    const calls = await host(page, { preview: [503, { error: 'deletion_unavailable', state: 'active', notice: NOTICE }] });
    const dialog = await open(page);
    await expect(dialog.getByRole('alert')).toContainText('cannot delete an agent');
    await expect(dialog.getByRole('button', { name: 'Delete permanently' })).toHaveCount(0);
    expect(calls.filter(call => call.method === 'DELETE')).toEqual([]);
  });

  test('a preview that cannot be read offers a retry and no delete', async ({ page }) => {
    await host(page, { preview: [500, { detail: 'x' }] });
    const dialog = await open(page);
    await expect(dialog.getByRole('alert')).toContainText('could not be read');
    await expect(dialog.getByRole('button', { name: 'Try again' })).toBeVisible();
    await expect(dialog.getByRole('button', { name: 'Delete permanently' })).toHaveCount(0);
  });

  test('Escape cancels, sends nothing and returns focus to the button that opened it', async ({ page }) => {
    const calls = await host(page, {});
    await open(page);
    await page.keyboard.press('Escape');
    await expect(page.getByRole('dialog')).toHaveCount(0);
    await expect(page.getByRole('button', { name: 'Delete this agent' })).toBeFocused();
    expect(calls.filter(call => call.method === 'DELETE')).toEqual([]);
  });

  test('fits a phone, in both themes and right to left, with no sideways scroll', async ({ page }) => {
    await page.setViewportSize({ width: 360, height: 700 });
    await host(page, { preview: [200, withKept] });
    for (const scheme of ['light', 'dark'] as const) {
      await page.emulateMedia({ colorScheme: scheme });
      await page.goto('/e2e/workspace-deletion.html?dir=rtl');
      await page.getByRole('button', { name: 'Delete this agent' }).click();
      const dialog = page.getByRole('dialog');
      await expect(dialog.getByText(NOTICE, { exact: true })).toBeVisible();
      const overflow = await page.evaluate(() => ({ page: document.documentElement.scrollWidth - innerWidth,
        dialog: (document.querySelector('dialog') as HTMLElement).scrollWidth - (document.querySelector('dialog') as HTMLElement).clientWidth }));
      expect(overflow.page).toBeLessThanOrEqual(0);
      expect(overflow.dialog).toBeLessThanOrEqual(0);
      await page.keyboard.press('Escape');
    }
  });
});
