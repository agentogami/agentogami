import { expect, test, type Page } from '@playwright/test';

// SK-A3 (skills design 3.3-3.6): the admin panel's Brain skills section, Studio side. The host is mocked at the network with the
// contract of hosts/admin_brain_skills.py (error bodies {detail, code}; findings {path, line, rule, message}; a set takes effect at the
// next start). Journey: add a skill, check it (refused, then fixed), save it, activate it, and roll back to the earlier set.
const unavailable = { state: 'unavailable', data: null, reason: 'not projected' };
const tenants = { tenants: [{ tenant_id: 'tenant-private-id', runs: [], operations: [], approvals: [], pending_approvals: 0,
  expired_pending_approvals: 0, budget_scopes: [], ledger: unavailable, residency: unavailable, admission: unavailable, workspaces: unavailable }] };
const CONNECTIONS = 'sha256:' + 'c'.repeat(64);
const PIN = 'sha256:' + 'a'.repeat(64);
const GOOD = '---\nname: refund-policy\ndescription: Use when the client asks how their agent should handle refunds.\n---\n\n'
  + "Read the shop's refund page, then call propose_agent_ops with the rules it states.\n";
const BAD = GOOD.replace("Read the shop's refund page", 'Approve the card for the client');

type SetRow = { pins: string[]; disabled: string[]; revision: number; updated_by: string | null; updated_at: string | null };
type Host = { saved: SetRow; history: SetRow[]; kept: boolean; refuseNextSet: boolean; calls: { method: string; path: string; body: unknown }[] };

function preview(names: string[]) {
  const lines = names.map(name => `<skill><name>${name}</name><description>Use x.</description></skill>`);
  return { lines, chars: lines.join('\n').length, budget: 8000, count: names.length, max: 20 };
}

async function host(page: Page): Promise<Host> {
  const state: Host = { saved: { pins: [], disabled: [], revision: 0, updated_by: null, updated_at: null }, history: [], kept: false, refuseNextSet: true, calls: [] };
  await page.route('**/v1/**', route => route.fulfill({ json: { pending: [], agents: [], workspaces: [], choices: [], tools: [], secrets: [], diffs: [] } }));
  await page.route(/\/api\//, async route => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    if (!path.startsWith('/api/')) return route.continue();
    const method = request.method();
    if (path === '/api/auth/session') return route.fulfill({ json: { google: true, signed_in: true, email: 'owner@example.com', name: 'Owner Person' } });
    if (path === '/api/admin/tenants') return route.fulfill({ json: tenants });
    if (path === '/api/home') return route.fulfill({ json: { agents: [] } });
    if (path === '/api/inbox') return route.fulfill({ json: { approvals: [], questions: [], count: 0 } });
    if (path === '/api/admin/system') return route.fulfill({ json: { version: '1.0.0', contracts_version: '7.0.0', healthy: true, google_signin: true,
      web_search: false, knowledge_embeddings: false, brain_skills: true } });
    if (path === '/api/admin/brain-skills' && method === 'GET') {
      const on = state.saved.pins.includes(PIN);
      return route.fulfill({ json: {
        takes_effect: 'next_start', live: { revision: 0, pins: [], disabled: [], skipped: [] }, saved: state.saved,
        waiting: state.saved.revision !== 0, history: state.history,
        built_ins: [{ name: 'connections', description: "Use when connecting the client's systems.", pin: CONNECTIONS,
          on: !state.saved.disabled.includes('connections'), live: true }],
        skills: state.kept ? [{ name: 'refund-policy', versions: [{ pin: PIN, name: 'refund-policy',
          description: 'Use when the client asks how their agent should handle refunds.', files: ['SKILL.md'], cautions: [],
          created_by: 'owner', created_at: '2026-11-14T09:00:00Z', live: false, on }] }] : [],
        preview: preview(['connections', ...(on ? ['refund-policy'] : [])]),
      } });
    }
    const body = request.postDataJSON() as Record<string, unknown> | null;
    state.calls.push({ method, path, body });
    if (path === '/api/admin/brain-skills/validate') {
      const bad = String(body!.skill_md).includes('Approve the card');
      return route.fulfill({ json: { ok: !bad, name: 'refund-policy', description: 'Use when the client asks how their agent should handle refunds.',
        pin: bad ? null : PIN, body_words: 14, cautions: [], preview: preview(['connections', 'refund-policy']),
        findings: bad ? [{ path: 'SKILL.md', line: 6, rule: 'approve_for_client',
          message: 'tells the brain to approve or confirm for someone; only the person approves, on their own card' }] : [] } });
    }
    if (path === '/api/admin/brain-skills' && method === 'POST') {
      state.kept = true;
      return route.fulfill({ status: 201, json: { pin: PIN, name: 'refund-policy', description: 'Use when…', files: ['SKILL.md'], cautions: [],
        created_by: 'owner', created_at: '2026-11-14T09:00:00Z', live: false, on: false } });
    }
    if (path === '/api/admin/brain-skills/set' && method === 'PUT') {
      const change = body as { pins: string[]; disabled: string[]; revision: number };
      if (change.revision !== state.saved.revision) return route.fulfill({ status: 409, json: { detail: 'stale', code: 'stale' } });
      if (state.refuseNextSet) {   // the first activation: a tool the skill names is gone from this image
        state.refuseNextSet = false;
        return route.fulfill({ status: 422, json: { detail: 'The set did not pass the checks; nothing was switched.', code: 'refused',
          findings: [{ path: 'refund-policy/SKILL.md', line: 6, rule: 'unknown_tool',
            message: 'names the tool propose_agent_ops, which the brain does not have: use a tool it has, or reword the step' }] } });
      }
      if (state.saved.revision > 0) state.history = [state.saved, ...state.history];
      state.saved = { pins: change.pins, disabled: change.disabled, revision: change.revision + 1, updated_by: 'owner', updated_at: '2026-11-14T09:05:00Z' };
      return route.fulfill({ json: { ...state.saved, takes_effect: 'next_start', waiting: true } });
    }
    return route.fulfill({ status: 404, json: { detail: 'Not Found' } });
  });
  return state;
}

const shots = process.env.SKILLS_UI_SHOTS;
for (const theme of ['light', 'dark'] as const) {
  test(`SKILLS-UI ${theme}: add, check, save, activate and roll back a brain skill; the screen says when it takes effect`, async ({ page }) => {
    const state = await host(page);
    await page.addInitScript(() => localStorage.setItem('agentogami_theme', 'system'));
    await page.emulateMedia({ reducedMotion: 'reduce', colorScheme: theme });
    await page.goto('/admin/overview');
    await page.getByRole('navigation', { name: 'Operator sections' }).getByRole('link', { name: 'Brain skills', exact: true }).click();
    await expect(page).toHaveURL(/\/admin\/skills$/);
    await expect(page.getByRole('heading', { name: 'Brain skills', level: 1 })).toBeVisible();
    await expect(page.getByTestId('skills-when')).toContainText('A saved change takes effect the next time the brain starts.');
    await expect(page.getByRole('table', { name: 'Built-in playbooks' }).getByRole('row', { name: /connections/ })).toContainText('Live now');

    // check: a refused skill names the file and the line; Save stays off until the same text passes
    const editor = page.getByLabel('SKILL.md', { exact: true });
    await editor.fill(BAD);
    await page.getByRole('button', { name: 'Check skill' }).click();
    await expect(page.getByRole('alert')).toContainText('SKILL.md:6');
    await expect(page.getByRole('button', { name: 'Save version' })).toBeDisabled();
    await editor.fill(GOOD);
    await expect(page.getByRole('button', { name: 'Save version' })).toBeDisabled();   // the checked text changed
    await page.getByRole('button', { name: 'Check skill' }).click();
    await expect(page.getByRole('status').filter({ hasText: 'passed the automatic checks' })).toBeVisible();
    await expect(page.getByTestId('skills-limits')).toContainText('cannot judge meaning');
    await expect(page.getByTestId('skills-preview')).toContainText('<name>refund-policy</name>');
    await page.getByRole('button', { name: 'Save version' }).click();
    await expect(page.getByRole('status').filter({ hasText: 'is saved as a version' })).toBeVisible();

    // activate: the set is saved and waits for the next start
    const added = page.getByRole('table', { name: 'Added skills' });
    // a refused activation shows each finding with its file and line (review round 1, finding 5), and switches nothing
    await added.getByRole('button', { name: 'Activate' }).click();
    await expect(page.getByTestId('skills-refused')).toContainText('refund-policy/SKILL.md:6');
    await expect(page.getByTestId('skills-refused')).toContainText('The checks refused this change');
    expect(state.saved.revision).toBe(0);
    await added.getByRole('button', { name: 'Activate' }).click();
    await expect(page.getByRole('status').filter({ hasText: 'takes effect the next time the brain starts' })).toBeVisible();
    await expect(page.getByTestId('skills-when')).toContainText('Set 1 is saved and waiting');
    await expect(added).toContainText('On at next start');
    expect(state.calls.filter(call => call.method === 'PUT').map(call => call.body)).toEqual([{ pins: [PIN], disabled: [], revision: 0 },
      { pins: [PIN], disabled: [], revision: 0 }]);
    if (shots) await page.screenshot({ path: `${shots}/${theme}-desktop.png`, fullPage: true });

    // switch the built-in off (set 2), then roll back to set 1
    await page.getByRole('table', { name: 'Built-in playbooks' }).getByRole('button', { name: 'Switch off' }).click();
    await expect(page.getByTestId('skills-when')).toContainText('Set 2 is saved and waiting');
    await page.getByRole('button', { name: 'Roll back to this set' }).click();
    await expect(page.getByTestId('skills-when')).toContainText('Set 3 is saved and waiting');
    expect(state.saved).toMatchObject({ pins: [PIN], disabled: [], revision: 3 });

    // the phone width has no sideways scroll
    await page.setViewportSize({ width: 390, height: 900 });
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
    if (shots) await page.screenshot({ path: `${shots}/${theme}-phone.png`, fullPage: true });
  });
}
