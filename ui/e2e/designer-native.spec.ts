import { expect, test } from '@playwright/test';
import { viewAs } from './view-as';

/** 05.37 on the real host: the owner's review card reads engine records, and nothing the page does can approve, build or
 * go live with an agent that does not exist. there is no separate purpose card; the client's one confirmation is the
 * build card, so the page asks for nothing before the designer asks to build. */
test('T05.37 the review card follows the real phases and offers no approval or delivery before a build', async ({ page, request }, info) => {
  const workspace = process.env.DESIGNER_NATIVE_WORKSPACE!;
  const base = process.env.DESIGNER_NATIVE_BASE!;
  const token = process.env.DESIGNER_NATIVE_TOKEN!;
  await page.addInitScript(value => localStorage.setItem('agentogami_token', value), token);
  await viewAs(page, 'advanced');   // Studio redesign slice 3: the review card, with the raw phases, is Advanced's
  await page.route('**/v1/**', route => route.fulfill({ json: { pending: [], agents: [], workspaces: [], choices: [], tools: [], secrets: [], diffs: [] } }));
  const writes: string[] = [];
  page.on('request', value => { if (value.method() === 'POST') writes.push(new URL(value.url()).pathname); });
  await page.goto(`/workspaces/${workspace}/agent/design`);
  const card = page.getByRole('region', { name: 'Review your agent' });
  await expect(card).toBeVisible();
  // the phases are the raw record, open in Advanced view
  const phases = card.getByRole('list', { name: 'Design phases' });
  await expect(phases.getByRole('listitem').nth(0)).toContainText('Done');                     // Understand: a purpose is written
  // no purpose confirmation before the design; with no sources Learn passes and Design is the open step.
  await expect(phases.getByRole('listitem').nth(1)).toContainText('Learn');
  await expect(phases.getByRole('listitem').nth(1)).toContainText('Done');
  await expect(phases.getByRole('listitem').nth(2)).toContainText('Design');
  await expect(phases.getByRole('listitem').nth(2)).toContainText('Ask the designer for a design');
  await expect(phases.getByRole('listitem').nth(2)).toHaveAttribute('aria-current', 'step');
  await expect(phases).not.toContainText('Confirm the purpose');
  await expect(card.getByRole('button', { name: 'Approve this version' })).toHaveCount(0);   // nothing is built
  await expect(card.getByRole('button', { name: 'Go live', exact: true })).toHaveCount(0);
  await expect(page.getByRole('region', { name: 'Go live', exact: true })).toHaveCount(0);   // nor a Go live card in the conversation
  await expect(card.getByRole('button', { name: 'Deliver', exact: true })).toHaveCount(0);
  // no purpose card, no Composition step, no profile or audience buttons in the flow
  await expect(page.getByRole('region', { name: 'Understanding your agent' })).toHaveCount(0);
  await expect(page.getByRole('heading', { name: 'Composition check' })).toHaveCount(0);
  await expect(page.getByRole('button', { name: /^Choose (customers|internal team|Read and suggest|Act with approvals)$/ })).toHaveCount(0);
  // the owner-only routes answer a stranger nothing, and a Go live click with no build is refused by the host
  const review = await request.get(`${base}/api/workspaces/${workspace}/designer/review`, { headers: { Authorization: `Bearer ${token}` } });
  expect(review.ok()).toBe(true);
  const refused = await request.post(`${base}/api/workspaces/${workspace}/designer/deliver`,
    { headers: { Authorization: `Bearer ${token}` }, data: { spec_hash: 'f'.repeat(64), request_id: 'browser-1' } });
  expect(refused.status()).toBe(409);
  expect(writes).toEqual([]);                                                                   // the page itself asks for and records nothing
  await page.screenshot({ path: info.outputPath('designer-review-phases.png'), fullPage: true });
});
