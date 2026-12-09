import { expect, test } from '@playwright/test';
import { journeyHost, moveTo, runResult, WS } from './journey-fixtures';

const design = `/workspaces/${WS}/agent/design`;

test('Adaptive Live Artifact Canvas: starts pure single-column when quiet, unfolds 45/55 when built, tests side-by-side without stacked chat boxes, and folds cleanly on mobile', async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 900 });
  const state = await journeyHost(page, 'quiet');
  await page.goto(design);
  await expect(page.locator('html')).toHaveAttribute('data-theme', 'light');
  await expect(page.getByText('Help my customers with return questions from my shop website.')).toBeVisible();

  // 1. Quiet arrival: pure single column, no empty right sheet, quiet "Code & MCP" button available on demand.
  await expect(page.locator('#origami-sheet')).toHaveCount(0);
  const inspectorBtn = page.getByRole('button', { name: 'Code & MCP', exact: true });
  await expect(inspectorBtn).toBeVisible();
  await inspectorBtn.click();
  await expect(page.locator('#origami-sheet')).toBeVisible();
  await page.getByRole('button', { name: 'Fold sheet', exact: true }).click();
  await expect(page.locator('#origami-sheet')).toHaveCount(0);

  // 2. Built agent with 18/20 self-test report: Right Origami Sheet unfolds automatically (45% chat left, 55% sheet right).
  moveTo(state, 'built');
  await page.goto(design);
  const chatPane = page.locator('#designer-chat-pane');
  const sheet = page.locator('#origami-sheet');
  await expect(sheet).toBeVisible();
  const chatBox = await chatPane.boundingBox();
  const sheetBox = await sheet.boundingBox();
  expect(chatBox!.x).toBeLessThan(sheetBox!.x);

  // Left chat has ONLY the Designer's composer (never two stacked chat boxes inside #designer-chat-pane).
  await expect(chatPane.locator('textarea')).toHaveCount(1);
  await expect(chatPane.getByRole('textbox', { name: 'Message your designer' })).toBeVisible();

  // 3. Test report on the right sheet offers 1-click "Ask designer to fix", drafting into the left Designer box without sending.
  const report = sheet.getByRole('region', { name: 'Test report' });
  await expect(report).toContainText('18');
  await report.getByRole('button', { name: 'Ask designer to fix' }).click();
  await expect(chatPane.getByRole('textbox', { name: 'Message your designer' })).toHaveValue(
    'Please review the missed self-test questions and update the agent to handle them.'
  );
  expect(state.posts).toEqual([]);

  // 4. Side-by-side Live Preview (Try it): test multi-turn conversation on the right while Designer chat stays open on the left.
  await sheet.getByRole('tab', { name: /Live preview/ }).click();
  const tryRegion = sheet.getByRole('region', { name: 'Try it' });
  const agentBox = tryRegion.getByRole('textbox', { name: 'Message your agent' });
  await agentBox.fill('Can I return worn shoes?');
  await agentBox.press('Enter');
  await expect(tryRegion).toContainText('You can return shoes within 30 days.');

  // Multi-turn retention + 1-click Reset chat
  await expect(tryRegion.getByRole('button', { name: 'Reset chat' })).toBeVisible();
  await tryRegion.getByRole('button', { name: 'Reset chat' }).click();
  await expect(tryRegion.locator('[aria-label="Starter questions"]')).toBeVisible();

  // 5. StatusStrip jump ("Approve and go live") automatically switches the Origami Sheet back to Overview and focuses the hash-bound button.
  await sheet.getByRole('tab', { name: 'Code & MCP' }).click();
  await page.getByRole('region', { name: 'Where things stand' }).getByRole('link', { name: 'Approve and go live' }).click();
  await expect(sheet.getByRole('region', { name: 'Go live' }).getByRole('button', { name: 'Approve and go live' })).toBeFocused();

  // 6. Phone 390x844: folds cleanly into a single column with zero sideways scroll.
  await page.setViewportSize({ width: 390, height: 844 });
  await expect(page.locator('#origami-sheet')).toHaveCount(0);
  await expect(page.getByRole('region', { name: 'Go live' })).toBeVisible();
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth + 1)).toBe(true);
});

test('Pre-auth typed Home draft survives full-page Google OAuth redirect via sessionStorage, and Persian preserves English "Reads..." agent names', async ({ page }) => {
  let signedIn = false;
  await page.route('**/v1/**', route => route.fulfill({ json: { pending: [], agents: [], workspaces: [] } }));
  await page.route('**/api/auth/session', route => route.fulfill({
    json: signedIn
      ? { google: true, signed_in: true, email: 'alex@example.com', name: 'Alex' }
      : { google: true, signed_in: false, email: null, name: null },
  }));
  await page.route('**/api/auth/google/start*', route =>
    route.fulfill({ contentType: 'text/html', body: '<!doctype html><title>Google OAuth</title><p>OAuth screen</p>' })
  );
  await page.route('**/api/home', route =>
    signedIn
      ? route.fulfill({ json: { agents: [{ workspace_id: WS, name: 'Reads order invoices', status: 'live', version: 1, spend: null }] } })
      : route.fulfill({ status: 401, json: { error: 'unauthorized' } })
  );
  await page.route('**/api/home/transcript', route =>
    signedIn
      ? route.fulfill({ json: { session_id: 'home:1', latest_run_id: null, messages: [] } })
      : route.fulfill({ status: 401, json: { error: 'unauthorized' } })
  );
  await page.route('**/api/home/digest*', route => route.fulfill({ json: { period: 'this_week', agents: [], left_out: 0 } }));
  await page.route(url => url.pathname === '/api/inbox', route =>
    signedIn ? route.fulfill({ json: { count: 0, approvals: [], questions: [] } }) : route.fulfill({ status: 401, json: { error: 'unauthorized' } })
  );
  await page.route('**/api/workspaces/**', route => route.fulfill({ json: { open_cards: [] } }));

  await page.goto('/');
  const box = page.getByRole('textbox', { name: 'Talk to your designer' });
  await box.fill('Build me an order refund assistant with human approval');
  await page.getByRole('region', { name: 'Sign in', exact: true }).getByRole('button', { name: 'Continue with Google', exact: true }).click();
  await expect(page.getByText('OAuth screen')).toBeVisible();

  // Full-page return from Google OAuth to `/` (without ?brief= in URL): draft is restored from sessionStorage!
  signedIn = true;
  await page.goto('/');
  await expect(box).toHaveValue('Build me an order refund assistant with human approval');

  // Left Rail Recent agents section lists the agent on non-list pages and Persian does not mangle an English name starting with "Reads..."
  await page.goto('/inbox');
  await expect(page.getByRole('region', { name: 'Recent agents' })).toContainText('Reads order invoices');

  await page.evaluate(() => localStorage.setItem('agentogami_studio_language', 'fa'));
  await page.goto(`/workspaces/${WS}/agent/design`);
  await expect(page.getByRole('heading', { level: 1 })).toHaveText('Reads order invoices');
});

test('Inbox inline 3rd-pane approval renders formatted custom write-tool approval.args and commits hash-bound decision without a modal', async ({ page }) => {
  const decisions: unknown[] = [];
  await page.addInitScript(() => localStorage.setItem('agentogami_token', 'tok-1'));
  await page.route('**/v1/**', route => route.fulfill({ json: { pending: [], agents: [], workspaces: [] } }));
  await page.route('**/api/admin/tenants', route => route.fulfill({ status: 403, json: { detail: 'no' } }));
  await page.route('**/api/home', route => route.fulfill({ json: { agents: [] } }));
  await page.route('**/api/inbox/live', route => route.fulfill({ json: { staff: true, agents: [], left_out: 0 } }));
  await page.route(url => url.pathname === '/api/inbox', route => route.fulfill({
    json: {
      count: 1,
      questions: [],
      approvals: [{
        agent_name: 'Order Refund Desk',
        workspace_id: WS,
        approval: {
          approval_id: 'appr-refund-1',
          op_id: 'op-1',
          digest: 'a'.repeat(64),
          tool_version: '1',
          requested_by: 'agent',
          reviewers: { roles: ['client'], count: 1 },
          decided_by: null,
          policy_revision: 1,
          expires_at: '2099-01-01T00:00:00Z',
          revision: 3,
          status: 'pending',
          run_id: 'run-refund-1',
          tool: 'issue_order_refund',
          description: 'Issue refund for damaged parcel',
          args: { order_id: 'ORD-4417', amount_usd: 48.5, reason: 'Damaged item' },
          resource_key: null,
          allow_for_session: false,
        },
      }],
    },
  }));
  await page.route('**/api/approvals/appr-refund-1', route => {
    decisions.push(route.request().postDataJSON());
    return route.fulfill({ json: { approval_id: 'appr-refund-1', revision: 4, status: 'approved' } });
  });

  await page.goto('/inbox');
  const detail = page.getByRole('region', { name: 'Request details' });
  await expect(page.getByRole('dialog')).toHaveCount(0);
  // Simple view (default) hides untyped raw approval.args for privacy; opting into Advanced view displays formatted custom parameters.
  await expect(detail.getByLabel('Action parameters')).toHaveCount(0);
  await page.getByRole('button', { name: 'User menu', exact: true }).click();
  await page.getByRole('combobox', { name: 'View', exact: true }).selectOption({ label: 'Advanced' });
  await page.keyboard.press('Escape');
  const argsList = detail.getByLabel('Action parameters');
  await expect(argsList).toContainText('order_id');
  await expect(argsList).toContainText('ORD-4417');
  await expect(argsList).toContainText('amount_usd');
  await expect(argsList).toContainText('48.5');
  await expect(argsList).toContainText('Damaged item');

  await detail.getByRole('button', { name: 'Allow once', exact: true }).click();
  await expect.poll(() => decisions).toEqual([{ decision: 'approve', revision: 3 }]);
});

test('Home at scale (144 agents + 15 quiet/unmeasured live digest rows): chat box stays top-of-page, digest collapses below it, filter searches 144 agents, and sending keeps chat at the top', async ({ page }, info) => {
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.addInitScript(() => localStorage.setItem('agentogami_token', 'tok-scale'));
  const many = Array.from({ length: 144 }, (_, i) => ({
    workspace_id: `ws_${String(i + 1).padStart(12, '0')}`,
    name: i === 0 ? 'Tallowmere Staff Assistant' : i === 42 ? 'Nan-e Khoneh Bakery' : `Workspace Agent ${i + 1}`,
    status: 'ready',
    version: 1,
    spend: null,
  }));
  const digestAgents = Array.from({ length: 15 }, (_, i) => ({
    workspace_id: `ws_live_${String(i + 1).padStart(8, '0')}`,
    name: `Live Agent ${i + 1}`,
    state: i === 3 ? 'measured' : 'not_measured',
    live: { state: 'ok', reason: null, message: null },
    numbers: i === 3 ? {
      first_day: '2026-12-07', last_day: '2026-12-09', feedback: true, signals: true,
      conversations: 0, answered: 0, handed_off: 0, not_picked_up: 0, failed: 0, unfinished: 0,
      asked: 0, resolved: 0, said_no: 0, unconfirmed: 0, thumbs_up: 0, thumbs_down: 0, unsure: 0,
      people: 0, solved: 0, unhappy: 0, negative: 0, replies: 0, reply_p50_ms: null, cost_micro: null,
      currency: 'USD', first_word_calls: 0, first_word_p50_ms: null,
    } : null,
    credits: null,
    solved_percent: null,
  }));
  let started = false;
  await page.route('**/v1/**', route => route.fulfill({ json: { pending: [], agents: [], workspaces: [] } }));
  await page.route('**/api/auth/session', route => route.fulfill({ json: { google: false, signed_in: false, email: null, name: null } }));
  await page.route('**/api/admin/tenants', route => route.fulfill({ status: 403, json: { detail: 'no' } }));
  await page.route(url => url.pathname === '/api/inbox', route => route.fulfill({ json: { count: 169, approvals: [], questions: [] } }));
  await page.route('**/api/home', route => route.fulfill({ json: { agents: many } }));
  await page.route('**/api/home/digest*', route => route.fulfill({
    json: { period: 'this_week', first_day: '2026-12-07', last_day: '2026-12-09', pays_in: 'currency', left_out: 34, agents: digestAgents },
  }));
  await page.route('**/api/home/transcript*', route => route.fulfill({
    json: started
      ? { session_id: 'home:scale', latest_run_id: 'run-scale-1', messages: [
        { role: 'user', parts: [{ kind: 'text', id: 'run-scale-1:u', text: 'hi' }] },
        { role: 'assistant', parts: [{ kind: 'text', id: 'run-scale-1:a', text: 'Hello! How can I help with your agents today?' }] },
      ] }
      : { session_id: 'home:scale', latest_run_id: null, messages: [] },
  }));
  await page.route('**/api/home/runs', route => { started = true; return route.fulfill({ status: 202, json: { run_id: 'run-scale-1' } }); });
  await page.route('**/api/runs/run-scale-1*', route => route.fulfill({
    json: { run_id: 'run-scale-1', status: 'completed', output: 'Hello! How can I help with your agents today?', partial: false, limit_reason: null, unresolved_operations: [] },
  }));
  await page.route('**/api/workspaces/**', route => route.fulfill({ json: { open_cards: ['golive'] } }));

  await page.goto('/');
  const box = page.getByRole('textbox', { name: 'Talk to your designer' });
  const digest = page.getByRole('region', { name: 'This week across your live agents' });
  await expect(box).toBeVisible();
  await expect(digest).toBeVisible();

  // 1. Chat box sits at the top of the first screen, ABOVE the digest, and the 15-row quiet digest collapses to one calm header line.
  const boxRect = (await box.boundingBox())!;
  const digestRect = (await digest.boundingBox())!;
  expect(boxRect.y).toBeLessThan(300);
  expect(digestRect.y).toBeGreaterThan(boxRect.y + boxRect.height);
  expect(digestRect.height).toBeLessThan(100);
  await expect(digest.getByRole('listitem')).toHaveCount(0);

  // 2. Right sidebar filters 144 agents instantaneously without dumping 144 cards.
  const filter = page.getByRole('searchbox', { name: 'Filter agents…' });
  await expect(filter).toBeVisible();
  await expect(page.locator('.home-agent-card')).toHaveCount(8);
  await filter.fill('Nan-e Khoneh');
  await expect(page.locator('.home-agent-card')).toHaveCount(1);
  await expect(page.locator('.home-agent-card').first()).toContainText('Nan-e Khoneh Bakery');
  await filter.fill('');
  await expect(page.locator('.home-agent-card')).toHaveCount(8);
  await page.screenshot({ path: info.outputPath('home-144-landing.png') });

  // 3. Sending "hi" keeps the conversation right at the top of the first screen (no scrolling down) and hides the digest.
  await box.fill('hi');
  await page.getByRole('button', { name: 'Ask the brain', exact: true }).click();
  const youMsg = page.getByLabel('Your message').filter({ hasText: 'hi' });
  await expect(youMsg).toBeVisible();
  await expect.poll(async () => (await youMsg.boundingBox())?.y ?? 999).toBeLessThan(320);
  await expect(digest).toHaveCount(0);
  await page.screenshot({ path: info.outputPath('home-144-chatting.png') });
});

test('Left Navigation Rail, /agents directory status filters, ⌘K Quick Switcher, + New agent 1-click workspace creation, and auto-collapsed rail on Talk to Brain', async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 900 });
  await journeyHost(page, 'live');
  const createdId = 'ws_998877665544';
  const fleet = [
    { workspace_id: WS, name: 'Returns helper', status: 'live', version: 1, spend: null },
    { workspace_id: 'ws_222222222222', name: 'Billing Triage Bot', status: 'needs_you', version: 1, spend: null },
    { workspace_id: 'ws_333333333333', name: 'Draft Onboarding Helper', status: 'draft', version: null, spend: null },
  ];
  await page.route('**/api/home', route => route.fulfill({ json: { agents: fleet } }));
  await page.route('**/api/workspaces', async route => {
    if (route.request().method() !== 'POST') return route.fallback();
    fleet.unshift({ workspace_id: createdId, name: 'New agent', status: 'draft', version: null, spend: null });
    return route.fulfill({ status: 201, json: { workspace_id: createdId } });
  });

  await page.goto('/');
  const rail = page.locator('aside.shell-rail');
  await expect(rail).toHaveAttribute('data-collapsed', 'false');
  const nav = rail.getByRole('navigation', { name: 'Main navigation' });
  await expect(nav.getByRole('button', { name: 'New agent', exact: true })).toBeVisible();
  await expect(nav.getByRole('link', { name: 'Ask Brain', exact: true })).toHaveAttribute('aria-current', 'page');
  await expect(nav.getByRole('link', { name: 'Agents', exact: true })).toBeVisible();

  // Open full-width /agents directory and filter by status + search
  await nav.getByRole('link', { name: 'Agents', exact: true }).click();
  await expect(page).toHaveURL('/agents');
  await expect(page.getByRole('heading', { name: 'Your agents', level: 1 })).toBeVisible();
  await expect(page.locator('.agents-dir-grid .home-agent-card')).toHaveCount(3);
  await page.getByRole('group', { name: 'Filter agents by status' }).getByRole('button', { name: 'Needs you' }).click();
  await expect(page.locator('.agents-dir-grid .home-agent-card')).toHaveCount(1);
  await expect(page.locator('.agents-dir-grid')).toContainText('Billing Triage Bot');
  await page.getByRole('group', { name: 'Filter agents by status' }).getByRole('button', { name: 'All' }).click();

  // Ctrl+K Quick Switcher opens, closes on single Escape even with non-empty query, and filters agents
  await page.keyboard.press('Control+k');
  const dialog = page.getByRole('dialog', { name: 'Quick jump' });
  await expect(dialog).toBeVisible();
  await dialog.getByRole('searchbox').fill('Returns helper');
  await page.keyboard.press('Escape');
  await expect(dialog).toBeHidden();
  await page.keyboard.press('Control+k');
  await expect(dialog).toBeVisible();
  await dialog.getByRole('searchbox').fill('Returns helper');
  await dialog.getByRole('button', { name: 'Returns helper' }).click();
  await expect(page).toHaveURL(`/workspaces/${WS}/agent/design`);

  // Inside an agent workspace, Left Rail auto-collapses and tabs read Talk to Brain | User Chats | Settings
  await expect(rail).toHaveAttribute('data-collapsed', 'true');
  await expect(page.getByRole('navigation', { name: 'Agent tabs', exact: true }).getByRole('link')).toHaveText([
    'Talk to Brain',
    'User Chats',
    'Settings',
  ]);

  // 1-click + New agent creates a fresh workspace and opens its Talk to Brain page
  await nav.getByRole('button', { name: 'New agent', exact: true }).click();
  await expect(page).toHaveURL(`/workspaces/${createdId}/agent/design`);
});

test('Unified Upload-to-Brain: uploading from Right Artifact Sheet stages into Left Talk to Brain composer and queues cleanly even while Brain is busy', async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 900 });
  const state = await journeyHost(page, 'built');
  // Keep Version 1 built (so Right Origami Sheet unfolds) while putting the Brain into an active running turn
  state.runId = 'run-1';
  state.run = runResult({ status: 'running', output: null });
  state.transcript = {
    session_id: `brain:${WS}`,
    latest_run_id: 'run-1',
    messages: [
      { role: 'user', parts: [{ kind: 'text', id: 'run-1:0:0', text: 'Update my shipping timeframes.' }] },
    ],
  };

  await page.route('**/api/attachments/limits', route => route.fulfill({ json: { max_files: 8 } }));
  await page.route('**/api/sessions/*/attachments', route =>
    route.fulfill({
      status: 201,
      json: [{ artifact_ref: 'a'.repeat(32), name: 'return-policy.md', tokens: 32 }],
    }),
  );
  await page.route('**/api/workspaces/*/designer/knowledge', route =>
    route.fulfill({
      json: { workspace_id: WS, available: true, index: 'client-knowledge', sources: [], jobs: [] },
    }),
  );

  await page.goto(design);
  const sheet = page.locator('#origami-sheet');
  const chatPane = page.locator('#designer-chat-pane');
  await expect(sheet).toBeVisible();
  await expect(chatPane.getByRole('button', { name: 'Stop', exact: true })).toBeVisible();

  // Switch Right Artifact Sheet to Code & MCP (KnowledgeCard) and upload while Brain is actively working
  await sheet.getByRole('tab', { name: 'Code & MCP' }).click();
  const docsCard = sheet.getByRole('region', { name: 'Documents for your agent' });
  await expect(docsCard).toBeVisible();
  await docsCard.locator('input[type="file"]').setInputFiles({
    name: 'return-policy.md',
    mimeType: 'text/markdown',
    buffer: Buffer.from('# Return Policy\nReturns accepted within 30 days.'),
  });

  // Never fails with "The designer is busy": stages directly into Left Talk to Brain attachment tray!
  await expect(docsCard.locator('[role="alert"]')).toHaveCount(0);
  await expect(docsCard).toContainText('File staged in Talk to Brain');
  await expect(chatPane.getByRole('list', { name: 'Attached files' })).toContainText('return-policy.md');
  await expect(chatPane.getByRole('textbox', { name: 'Message your designer' })).toHaveValue(
    'Please read the attached file and update my agent.',
  );

  // Sending while Brain is still working queues the file + prompt into Queued messages cleanly
  await chatPane.getByRole('button', { name: 'Send', exact: true }).click();
  await expect(chatPane.getByRole('list', { name: 'Queued messages' })).toContainText(
    'Please read the attached file and update my agent.',
  );
});
