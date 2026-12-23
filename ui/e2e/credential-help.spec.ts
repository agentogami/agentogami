import { expect, test, type Page } from '@playwright/test';

// T05.56 (browser): the card's plain steps and the "send to my developer" link. The host is mocked at the network edge; the
// real card, steps, link maker and list run. Phone width, both themes. The link is shown once, in memory only, and no secret
// value ever travels with a link request.
const token = 'cit1.eyJjIjoiYyIsImV4cCI6MSwiaSI6ImEiLCJrIjoidjEiLCJ0IjoidCIsInYiOjF9.c2lnbmF0dXJl';
const inviteId = 'a'.repeat(32);
const steps = {
  guide: 'mysql', title: 'Create a read-only MySQL user', egress_ip: '203.0.113.7', steps: [
    { text: 'Do this in your database tool.' },
    { text: 'Create a user that can only read:', statement: "CREATE USER 'agentogami_ro'@'203.0.113.7' IDENTIFIED BY 'x';\nGRANT SELECT ON `shop`.* TO 'agentogami_ro'@'203.0.113.7';" },
    { text: '<img src=x onerror="window.stepXss=1"> Allow 203.0.113.7.' },
  ],
};
const stored = { ref: 'shop-db', kind: 'mysql', revision: 0, key_id: 'v1', verified_read_only_at: null, last_test: null, last_tested_at: null, destination: null };

type Seen = { method: string; path: string; body: string }[];
//  / a database card whose login is already stored types its address on the card; the developer link carries the address
// in those fields. The link journeys below are the card before anything was stored (`fresh`).
async function host(page: Page, options: { invites?: unknown[]; make?: number; steps?: number; fresh?: boolean } = {}) {
  const seen: Seen = [];
  let invites: any[] = [...(options.invites ?? [])];
  await page.route(/\/api\/credential-steps/, route => {
    seen.push({ method: 'GET', path: new URL(route.request().url()).pathname + new URL(route.request().url()).search, body: '' });
    return options.steps ? route.fulfill({ status: options.steps, body: 'no' }) : route.fulfill({ json: steps });
  });
  await page.route(/\/api\/credentials(?:\/|$)/, route => {
    const request = route.request(); const url = new URL(request.url());
    seen.push({ method: request.method(), path: url.pathname, body: request.postData() ?? '' });
    if (url.pathname === '/api/credentials') return route.fulfill({ json: { credentials: options.fresh ? [] : [{ ...stored, destination }] } });
    if (request.method() === 'POST' && url.pathname.endsWith('/invite')) {
      if (options.make) return route.fulfill({ status: options.make, json: { detail: 'no' } });
      invites = [{ invite_id: inviteId, label: JSON.parse(request.postData()!).label ?? null, language: JSON.parse(request.postData()!).language,
        state: 'live', created_at: '2026-10-17T10:00:00+00:00', expires_at: '2026-10-18T10:00:00+00:00', used_at: null }, ...invites];
      return route.fulfill({ status: 201, json: { invite_id: inviteId, path: `/c/${token}`, expires_at: '2026-10-18T10:00:00+00:00' } });
    }
    if (request.method() === 'GET' && url.pathname.endsWith('/invites')) return route.fulfill({ json: { invites } });
    if (request.method() === 'DELETE') {
      invites = invites.map(row => row.invite_id === url.pathname.split('/').pop() ? { ...row, state: 'revoked' } : row);
      return route.fulfill({ status: 204 });
    }
    return route.fulfill({ status: 404, json: {} });
  });
  return seen;
}
const destination = { host: 'db.example.com', port: 3306, database: 'shop', schema: 'shop', driver: 'mysql' };
const themes = ['light', 'dark'] as const;

for (const theme of themes) {
  test(`T05.56 the card shows plain steps and a copyable statement, as text (${theme})`, async ({ page }, info) => {
    const errors: string[] = [];
    page.on('pageerror', error => errors.push(error.message));
    await page.setViewportSize({ width: 390, height: 844 });
    await page.addInitScript(value => localStorage.setItem('agentogami_theme', value), theme);
    await page.emulateMedia({ colorScheme: theme });
    await page.context().grantPermissions(['clipboard-read', 'clipboard-write']);
    const seen = await host(page);
    await page.goto('/e2e/credential-help.html');
    await expect(page.getByLabel('Password')).toBeEnabled();
    expect(seen.filter(item => item.path.startsWith('/api/credential-steps')), 'nothing is fetched until the steps are opened').toHaveLength(0);
    await page.getByText('How to get this key').click();
    await expect(page.getByRole('heading', { name: 'Create a read-only MySQL user' })).toBeVisible();
    const request = seen.find(item => item.path.startsWith('/api/credential-steps'))!;
    expect(request.path).toContain('kind=mysql'); expect(request.path).toContain('database=shop'); expect(request.path).toContain('port=3306');
    await expect(page.getByText('This agent connects from the fixed address 203.0.113.7.')).toBeVisible();
    await expect(page.getByLabel('Statement')).toContainText("GRANT SELECT ON `shop`.*");
    // A step is text, never markup.
    await expect(page.getByText('<img src=x onerror="window.stepXss=1"> Allow 203.0.113.7.')).toBeVisible();
    expect(await page.evaluate(() => (window as unknown as { stepXss?: number }).stepXss)).toBeUndefined();
    await expect(page.locator('.credential-guide img')).toHaveCount(0);
    await page.getByRole('button', { name: 'Copy' }).click();
    await expect(page.getByRole('button', { name: 'Copied' })).toBeVisible();
    expect(await page.evaluate(() => navigator.clipboard.readText())).toContain("CREATE USER 'agentogami_ro'@'203.0.113.7'");
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), 'sideways scroll').toBe(true);
    await page.screenshot({ path: info.outputPath(`steps-${theme}.png`), fullPage: true });
    expect(errors).toEqual([]);
  });

  test(`T05.56 the client makes a link, sees it once, and can withdraw it (${theme})`, async ({ page }, info) => {
    const errors: string[] = [];
    page.on('pageerror', error => errors.push(error.message));
    await page.setViewportSize({ width: 390, height: 844 });
    await page.addInitScript(value => localStorage.setItem('agentogami_theme', value), theme);
    await page.emulateMedia({ colorScheme: theme });
    await page.context().grantPermissions(['clipboard-read', 'clipboard-write']);
    const seen = await host(page, { fresh: true });
    await page.goto('/e2e/credential-help.html');
    await expect(page.getByLabel('Password')).toBeEnabled();
    expect(seen.some(item => item.path.endsWith('/invites')), 'the list is read only once the disclosure is opened').toBe(false);
    await page.getByText('Send to my developer').click();
    await expect(page.getByText('No links yet.')).toBeVisible();
    await page.getByLabel('Who is it for? (optional)').fill('Sam, our web developer');
    await page.getByRole('button', { name: 'Make a link' }).click();
    const link = page.getByLabel('Link for your developer');
    await expect(link).toHaveValue(new RegExp(`/c/${token.replace('.', '\\.')}$`));
    await expect(page.getByText('This link is shown only now.')).toBeVisible();
    expect(await link.inputValue(), 'a whole address a developer can open').toMatch(/^https?:\/\/[^/]+\/c\/cit1\./);
    const post = seen.find(item => item.method === 'POST' && item.path.endsWith('/invite'))!;
    expect(post.path).toBe('/api/credentials/shop-db/invite');
    expect(JSON.parse(post.body)).toEqual({ kind: 'mysql', service: 'Shop database', language: 'en', label: 'Sam, our web developer', destination });
    expect(post.body, 'no secret value goes with a link request').not.toContain('value');
    await page.getByRole('button', { name: 'Copy link' }).click();
    expect(await page.evaluate(() => navigator.clipboard.readText())).toBe(await link.inputValue());
    const row = page.locator('.credential-invite li');
    await expect(row).toHaveCount(1);
    await expect(row.first()).toContainText('Sam, our web developer');
    await expect(row.first()).toContainText('Open');
    expect(await page.evaluate(() => JSON.stringify([localStorage, sessionStorage]))).not.toContain('cit1.');
    await page.getByRole('button', { name: 'Withdraw link 1' }).click();
    await expect(row.first()).toContainText('Withdrawn');
    await expect(page.getByLabel('Link for your developer')).toHaveCount(0);
    await expect(page.getByRole('button', { name: /Withdraw link/ })).toHaveCount(0);
    expect(seen.some(item => item.method === 'DELETE' && item.path === `/api/credentials/invites/${inviteId}`)).toBe(true);
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), 'sideways scroll').toBe(true);
    await page.screenshot({ path: info.outputPath(`invite-${theme}.png`), fullPage: true });
    expect(errors).toEqual([]);
  });
}

test('T05.56 a failure is said in words and never breaks the card', async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await host(page, { steps: 500, make: 429, fresh: true });
  await page.goto('/e2e/credential-help.html');
  await expect(page.getByLabel('Password')).toBeEnabled();
  await page.getByText('How to get this key').click();
  await expect(page.getByRole('alert')).toContainText('The steps could not be loaded');
  await page.getByText('Send to my developer').click();
  await page.getByRole('button', { name: 'Make a link' }).click();
  await expect(page.getByRole('alert').filter({ hasText: 'already have 10 open links' })).toBeVisible();
  await expect(page.getByLabel('Link for your developer')).toHaveCount(0);
  await expect(page.getByRole('button', { name: 'Save the key' })).toBeEnabled();
});

test('T05.56 in Persian the card words are Persian and right to left, the steps stay as the host wrote them', async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await page.addInitScript(() => localStorage.setItem('agentogami_studio_language', 'fa'));
  const seen = await host(page, { fresh: true });
  await page.goto('/e2e/credential-help.html');
  await expect(page.getByLabel('گذرواژه')).toBeEnabled();   // re-score item 5: the key card's own words are Persian too
  await expect(page.getByLabel('نام کاربری')).toBeEnabled();
  const guide = page.locator('.credential-guide');
  await expect(guide).toHaveAttribute('dir', 'rtl');
  await page.getByText('چگونه این کلید را بگیرید').click();
  await expect(guide.getByText('این دستیار از نشانی ثابت 203.0.113.7 متصل می‌شود.')).toBeVisible();
  await expect(guide.locator('ol')).toHaveAttribute('dir', 'ltr');
  await expect(guide.getByText('Do this in your database tool.')).toBeVisible();
  await expect(guide.locator('pre')).toHaveCSS('direction', 'ltr');
  await page.getByText('ارسال برای توسعه‌دهندهٔ من').click();
  await page.getByRole('button', { name: 'ساخت پیوند' }).click();
  await expect(page.getByLabel('پیوند برای توسعه‌دهندهٔ شما')).toBeVisible();
  expect(JSON.parse(seen.find(item => item.method === 'POST' && item.path.endsWith('/invite'))!.body).language, 'the helper page follows the language').toBe('fa');
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), 'sideways scroll').toBe(true);
});

test('a database card whose login is stored offers the developer link, carrying the stored address the client sees in the fields', async ({ page }) => {
  // the link carries what the client's own fields hold (the stored address), never an address a request names
  await page.setViewportSize({ width: 390, height: 844 });
  const seen = await host(page);
  await page.goto('/e2e/credential-help.html');
  await expect(page.getByLabel('Password')).toBeEnabled();
  await expect(page.getByLabel('Host')).toHaveValue('db.example.com');            // the stored address, on the card
  await page.getByText('Send to my developer').click();
  await page.getByRole('button', { name: 'Make a link' }).click();
  await expect(page.getByLabel('Link for your developer')).toBeVisible();
  expect(JSON.parse(seen.find(item => item.method === 'POST' && item.path.endsWith('/invite'))!.body).destination)
    .toEqual({ host: 'db.example.com', port: 3306, database: 'shop', schema: 'shop', driver: 'mysql' });
});
