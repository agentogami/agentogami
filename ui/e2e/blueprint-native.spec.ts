import { expect, test } from '@playwright/test';
import { viewAs } from './view-as';

// Quick win 4 (UI review 2026-11-29): the Chat | Work switch is an Advanced-view control, so these journeys start in Advanced.
test.beforeEach(async ({ page }) => { await viewAs(page, 'advanced'); });

test('T05.26a-c native blueprint uses evidence, explicit Review, reload, fresh build, phone and reduced motion', async ({ page, request }) => {
  test.setTimeout(90_000);
  const workspace = process.env.BLUEPRINT_WORKSPACE!;
  const base = process.env.BLUEPRINT_NATIVE_BASE!;
  const token = process.env.BLUEPRINT_TOKEN!;
  const headers = { Authorization: `Bearer ${token}` };
  const url = `${base}/api/workspaces/${workspace}/blueprint`;
  await page.addInitScript(value => localStorage.setItem('agentogami_token', value), token);
  await page.route('**/v1/**', route => {
    expect(route.request().method()).toBe('GET');
    return route.fulfill({ json: { pending: [], agents: [], workspaces: [], choices: [] } });
  });
  await page.goto(`/workspaces/${workspace}/agent/design`);
  const blueprint = page.getByRole('region', { name: 'Live blueprint', exact: true });
  await expect(blueprint).toBeVisible();
  const connections = blueprint.getByRole('region', { name: 'Connections tile', exact: true });
  await expect(connections).toHaveAttribute('data-state', 'not_started');
  const box = page.getByRole('textbox', { name: 'Message your designer' });
  await box.fill('Tell me whether the connection works');
  await page.getByRole('button', { name: 'Send', exact: true }).click();
  await expect(page.getByText('The connection works perfectly.', { exact: true })).toBeVisible();
  await expect(connections).not.toHaveAttribute('data-state', 'verified');
  await page.getByRole('button', { name: 'Work', exact: true }).click();
  await expect(page.getByRole('button', { name: 'Work', exact: true })).toHaveAttribute('aria-pressed', 'true');
  await box.fill('Save the order helper design');
  await page.getByRole('button', { name: 'Send', exact: true }).click();
  await expect(page.getByText('Your design is saved.', { exact: true })).toBeVisible({ timeout: 25_000 });
  await expect(connections).toHaveAttribute('data-state', 'needs_you');
  // the profile is the client's recorded choice; the build card offers it, and this journey records it through the same route.
  const chosen = await request.put(`${base}/api/workspaces/${workspace}/composition/profile`, { headers, data: { profile: 'act', expected_revision: 0 } });
  expect(chosen.ok()).toBe(true);
  await page.evaluate(() => dispatchEvent(new Event('agentogami:blueprint-refresh')));   // what the card does after a saved choice
  await expect(blueprint.getByText('Ready to build: 3 of 6', { exact: true })).toBeVisible();
  await expect(blueprint.getByText('A current passing agent test report is not available.', { exact: true })).toBeVisible();
  const credential = page.getByRole('region', { name: 'Write-only credential card' });
  await credential.getByLabel('Your key').fill('synthetic-credential-0486-not-a-live-secret');
  await credential.getByRole('button', { name: 'Save the key', exact: true }).click();
  await expect(credential.getByRole('button', { name: 'Check it works', exact: true })).toBeEnabled();
  await credential.getByRole('button', { name: 'Check it works', exact: true }).click();
  await expect(connections).toHaveAttribute('data-state', 'verified');
  // Canonical mutations may refresh the blueprint; they cannot open details,
  // scroll its pane, erase the draft, or move focus from the composer.
  await box.fill('Keep this unsent draft');
  await box.focus();
  const beforeScroll = await blueprint.evaluate(node => node.parentElement!.scrollTop);
  const refreshed = page.waitForResponse(response => response.url().endsWith(`/api/workspaces/${workspace}/blueprint`) && response.ok());
  await page.evaluate(() => dispatchEvent(new Event('agentogami:blueprint-refresh')));
  await refreshed;
  const current = await (await request.get(url, { headers })).json();
  await expect(page.getByRole('button', { name: 'Review changes', exact: true })).toBeVisible();
  await expect(box).toBeFocused();
  expect(await blueprint.evaluate(node => node.parentElement!.scrollTop)).toBe(beforeScroll);
  const review = page.getByRole('button', { name: 'Review changes', exact: true });
  // A mouse review leaves the typing focus and unsent draft intact.
  await review.click();
  await expect(box).toBeFocused();
  await expect(box).toHaveValue('Keep this unsent draft');
  await expect(blueprint.locator('details[open]')).toHaveCount(0);
  await blueprint.getByText('Connections', { exact: true }).click();
  await expect(blueprint.locator('details[open]')).toHaveCount(1);
  await page.reload();
  await expect(connections).toHaveAttribute('data-state', 'verified');
  expect((await (await request.get(url, { headers })).json()).fingerprint).toBe(current.fingerprint);
  await box.fill('Build the reviewed design');
  await page.getByRole('button', { name: 'Send', exact: true }).click();
  await page.getByRole('button', { name: 'Approve and build', exact: true }).click();
  await expect(page.getByText('Your approved build is saved.', { exact: true })).toBeVisible({ timeout: 25_000 });
  await expect(blueprint.getByText('Current approved build.', { exact: true })).toBeVisible();
  await expect(blueprint.getByText('Changed since the last build.', { exact: true })).toHaveCount(0);
  expect((await (await request.get(url, { headers })).json()).changed_since_build).toBe(false);
  await page.setViewportSize({ width: 390, height: 844 });
  await page.emulateMedia({ reducedMotion: 'reduce' });
  await expect(page.getByRole('tab', { name: 'Chat', exact: true })).toBeVisible();
  await page.getByRole('tab', { name: 'Your agent', exact: true }).click();
  await expect(blueprint).toBeVisible();
  await expect(box).toBeHidden();
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  expect(await connections.evaluate(node => getComputedStyle(node).animationName)).toBe('none');
  await page.getByRole('tab', { name: 'Chat', exact: true }).click();
  await expect(box).toBeVisible();
  // Real custody commits a rotation, then only its acknowledgement is lost.
  // A failed browser action must still trigger a new canonical evidence read.
  await page.route('**/api/credentials/http-key', async route => {
    expect(route.request().method()).toBe('PUT');
    const response = await route.fetch();
    expect(response.status()).toBe(204);
    await route.abort('failed');
  });
  await credential.getByLabel('Your key').fill('synthetic-rotated-after-lost-ack');
  await credential.getByRole('button', { name: 'Save the key', exact: true }).click();
  await expect(page.getByText('Saving was not confirmed. Reload and try again.', { exact: true })).toBeVisible();
  await page.getByRole('tab', { name: 'Your agent', exact: true }).click();
  await expect(connections).toHaveAttribute('data-state', 'needs_you');
  await page.unrouteAll({ behavior: 'ignoreErrors' });
});

test('T05.26 stale authenticated blueprint response is discarded', async ({ page }) => {
  const workspace = process.env.BLUEPRINT_WORKSPACE!;
  await page.addInitScript(value => localStorage.setItem('agentogami_token', value), process.env.BLUEPRINT_TOKEN!);
  let release!: () => void;
  let captured!: () => void;
  const gate = new Promise<void>(resolve => { release = resolve; });
  const ready = new Promise<void>(resolve => { captured = resolve; });
  await page.route('**/api/workspaces/*/blueprint', async route => {
    const response = await route.fetch();
    if (route.request().headers()['authorization']?.endsWith(process.env.BLUEPRINT_TOKEN!)) {
      captured(); await gate;
    }
    await route.fulfill({ response }).catch(() => {});
  });
  try {
    await page.goto(`/workspaces/${workspace}/agent/design`);
    await ready;
    await page.evaluate(value => {
      const oldValue = localStorage.getItem('agentogami_token');
      localStorage.setItem('agentogami_token', value);
      dispatchEvent(new StorageEvent('storage', { key: 'agentogami_token', oldValue, newValue: value }));
    }, process.env.BLUEPRINT_OTHER_TOKEN!);
    release();
    await expect(page.getByRole('heading', { name: 'Blueprint unavailable', exact: true })).toBeVisible();
    await expect(page.getByText('Ready to build:', { exact: false })).toHaveCount(0);
    await expect(page.getByRole('region', { name: 'Connections tile' })).toHaveCount(0);
  } finally { release(); await page.unrouteAll({ behavior: 'ignoreErrors' }); }
});

test('T05.26 a delayed previous workspace cannot replace the current blueprint', async ({ page, request }) => {
  const previous = process.env.BLUEPRINT_WORKSPACE!;
  const token = process.env.BLUEPRINT_TOKEN!;
  const created = await request.post(`${process.env.BLUEPRINT_NATIVE_BASE}/api/workspaces`,
    { headers: { Authorization: `Bearer ${token}` }, data: {} });
  expect(created.ok()).toBe(true);
  const workspace = (await created.json()).workspace_id;
  await page.addInitScript(value => localStorage.setItem('agentogami_token', value), token);
  let release!: () => void;
  let captured!: () => void;
  const gate = new Promise<void>(resolve => { release = resolve; });
  const ready = new Promise<void>(resolve => { captured = resolve; });
  await page.route(`**/api/workspaces/${previous}/blueprint`, async route => {
    const response = await route.fetch();
    captured(); await gate;
    await route.fulfill({ response }).catch(() => {});
  });
  try {
    await page.goto(`/workspaces/${previous}/agent/design`);
    await ready;
    await page.evaluate(path => {
      history.pushState({}, '', path); dispatchEvent(new PopStateEvent('popstate'));
    }, `/workspaces/${workspace}/agent/design`);
    const blueprint = page.getByRole('region', { name: 'Live blueprint', exact: true });
    await expect(blueprint.getByText('Ready to build: 0 of 6', { exact: true })).toBeVisible();
    release();
    await expect(blueprint.getByRole('region', { name: 'Connections tile' })).toHaveAttribute('data-state', 'not_started');
    await expect(blueprint.getByText('Current approved build.', { exact: true })).toHaveCount(0);
  } finally { release(); await page.unrouteAll({ behavior: 'ignoreErrors' }); }
});
