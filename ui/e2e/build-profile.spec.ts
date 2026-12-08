import { test, expect } from '@playwright/test';

test('T05.18 a person explicitly chooses the next build profile; refusal and reload keep server truth', async ({ page }) => {
  let profile = 'assist';
  let revision = 0;
  let refuse = true;
  const writes: unknown[] = [];
  await page.route('**/v1/**', route => route.fulfill({ json: { brain_agent_id: 'test-brain', pending: [], workspaces: [] } }));
  await page.route('**/api/workspaces/*/events', route => route.fulfill({ contentType: 'text/event-stream', body: '' }));
  await page.route('**/api/workspaces/*/composition/profile', route => {
    const body = route.request().postDataJSON();
    writes.push(body);
    if (refuse) return route.fulfill({ status: 403, json: { detail: 'server ceiling refuses' } });
    expect(body).toEqual({ expected_revision: revision, profile: 'act' });
    profile = body.profile;
    revision += 1;
    return route.fulfill({ json: { profile, revision, actor: { client_id: 'c', tenant_id: 't', subject_id: 'p' }, content_hash: 'chosen' } });
  });
  await page.route('**/api/workspaces/*/composition', route => route.fulfill({ json: {
    source_hash: 'proposal', spec_hash: 'spec', spec_ref: null, registered: false,
    build_profile: { profile, revision, actor: null, content_hash: revision ? 'chosen' : 'default' },
    report: { ok: profile === 'act', refusals: profile === 'assist'
      ? [{ rule: 'approval-under-assist', where: 'policy', message: 'The saved design needs approvals.' }] : [],
      validation: null, composition: null },
  } }));
  await page.goto('/e2e/markdown.html?path=/workspaces/profile-test/composition');
  await expect(page.getByText('Selected for the next build: Read and suggest', { exact: true })).toBeVisible();
  expect(writes).toEqual([]);
  await page.getByRole('button', { name: 'Choose Act with approvals' }).click();
  await expect(page.getByText('Could not change the build profile. Reload the check and try again.', { exact: true })).toBeVisible();
  await expect(page.getByText('Selected for the next build: Read and suggest', { exact: true })).toBeVisible();
  expect(writes).toEqual([{ expected_revision: 0, profile: 'act' }]);
  refuse = false;
  await page.getByRole('button', { name: 'Choose Act with approvals' }).click();
  await expect(page.getByText('Selected for the next build: Act with approvals', { exact: true })).toBeVisible();
  await page.reload();
  await expect(page.getByText('Selected for the next build: Act with approvals', { exact: true })).toBeVisible();
  expect(writes).toEqual([{ expected_revision: 0, profile: 'act' }, { expected_revision: 0, profile: 'act' }]);
  await expect(page.getByText('Checked only · not built', { exact: true })).toBeVisible();
});

test(' a person chooses who the agent is for; the choice is theirs and survives a reload', async ({ page }) => {
  let audience = 'customer';
  let revision = 0;
  const writes: unknown[] = [];
  await page.route('**/v1/**', route => route.fulfill({ json: { brain_agent_id: 'test-brain', pending: [], workspaces: [] } }));
  await page.route('**/api/workspaces/*/events', route => route.fulfill({ contentType: 'text/event-stream', body: '' }));
  await page.route('**/api/workspaces/*/composition/audience', route => {
    const body = route.request().postDataJSON();
    writes.push(body);
    audience = body.audience;
    revision += 1;
    return route.fulfill({ json: { audience, revision, actor: { client_id: 'c', tenant_id: 't', subject_id: 'p' }, content_hash: 'chosen' } });
  });
  await page.route('**/api/workspaces/*/composition', route => route.fulfill({ json: {
    source_hash: 'proposal', spec_hash: 'spec', spec_ref: null, registered: false,
    build_audience: { audience, revision, actor: null, content_hash: revision ? 'chosen' : 'default' },
    report: { ok: true, refusals: [], validation: null, composition: null },
  } }));
  await page.goto('/e2e/markdown.html?path=/workspaces/audience-test/composition');
  await expect(page.getByText('Selected for the next build: Your customers', { exact: true })).toBeVisible();
  expect(writes).toEqual([]);
  await page.getByRole('button', { name: 'Choose internal team' }).click();
  await expect(page.getByText('Selected for the next build: Your own team (internal)', { exact: true })).toBeVisible();
  expect(writes).toEqual([{ audience: 'internal', expected_revision: 0 }]);
  await page.reload();
  await expect(page.getByText('Selected for the next build: Your own team (internal)', { exact: true })).toBeVisible();
  await expect(page.getByRole('button', { name: 'Choose internal team' })).toBeDisabled();
});
